import json
import sqlite3
from contextlib import closing
from dataclasses import asdict

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from cielink.crm import OperationStore
from cielink.review import ReviewStore, router


URL = '/api/sessions/statistics/summary'


@pytest.fixture
def journal(tmp_path, monkeypatch):
    path = tmp_path / 'review.sqlite3'
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(path))
    monkeypatch.setenv('CIELINK_MODE', 'training')
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS', '0')
    app = FastAPI()
    app.include_router(router)
    return path, TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234))


def test_missing_journal_is_empty_without_creating_files_and_is_local(journal):
    path, client = journal
    response = client.get(URL)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    stats = response.json()
    assert stats['calls']['total'] == 0 and stats['example'] is None
    assert stats['latency'] == dict(p50_ms=None, p95_ms=None, measured_turns=0, measured_calls=0)
    assert not path.exists()
    remote = TestClient(client.app, base_url='http://localhost', client=('192.0.2.1', 1234))
    assert remote.get(URL).status_code == 403


def test_stats_require_bound_receipts_timed_turns_and_persisted_audits(journal, tmp_path, monkeypatch):
    path, client = journal
    store = ReviewStore(path)
    crm = OperationStore(f'sqlite:///{tmp_path / "crm.sqlite3"}')
    marker = 'private-customer-phone-and-secret'
    kinds = dict(first='order', trial='demo_application', coverage='coverage_request', operator='handoff',
                 noop='no_action', lost='disconnected', failed='engine_failure', missing='order',
                 foreign='coverage_request', unknown='old_outcome')
    for sid in (*kinds, 'ongoing'):
        store.start_session(sid, phone=marker)

    def price(sid, offset, spoken, actual):
        offer = {'periods': [{'monthly_price': actual}]} if actual is not None else None
        store.append_event(sid, 'offer_verified', offset, json.dumps(offer))
        store.append_event(sid, 'playback_ended', offset, f'Ежемесячно {spoken} рублей.')

    price('first', 10, 800, 800)
    price('first', 20, 700, 800)
    price('coverage', 10, 900, 900)
    price('coverage', 20, 500, None)
    store.append_event('first', 'final', 25, marker)
    for sid, values in {'first': ('0', '100', '120001', '-1', '1.5', '0000000', 'bad'),
                        'coverage': ('400', '120000'), 'ongoing': ('6',)}.items():
        for offset, raw in enumerate(values, 30):
            store.append_event(sid, 'turn_latency', offset, raw)
    store.append_event('first', 'reply_generated', 42, marker, decision_ms=119999)

    receipts = {}
    for sid, kind in kinds.items():
        receipt = None
        if sid in ('first', 'trial', 'coverage', 'operator'):
            operation = 'order' if kind == 'demo_application' else kind
            receipt = asdict(crm.record_operation(session_id=sid, operation_key=f'key-{sid}', operation_type=operation,
                                                  confirmed_terms={'phone': marker}))
            receipts[sid] = receipt
        elif sid == 'foreign':
            receipt = receipts['coverage']
        store.finish_session(sid, kind, receipt=receipt)
    while store.analyze_next() is not None:
        pass
    with store._connect() as conn:
        for sid, state, verdicts in [('first', 'checked', ('match', 'match')), ('trial', 'review', ('mismatch', 'unverified'))]:
            fields = [dict(field=field, status=status, heard=marker) for field, status in zip(('address', 'phone'), verdicts)]
            conn.execute('UPDATE sessions SET application_review=? WHERE id=?',
                         (json.dumps(dict(status=state, fields=fields)), sid))
        conn.execute("UPDATE sessions SET application_review=NULL WHERE id='missing'")
        conn.execute("UPDATE sessions SET analysis_status='pending', findings=? WHERE id='noop'",
                     (json.dumps([dict(code='price_match', message=marker)]),))
        conn.execute("UPDATE sessions SET analysis_status='complete', findings='invalid json' WHERE id='lost'")

    def forbidden(*args, **kwargs):
        pytest.fail('Statistics must not migrate, replay, dispatch analysis, or load a detail card')

    for method in ('__init__', 'detail', '_journal', 'analyze_next'):
        monkeypatch.setattr(ReviewStore, method, forbidden)
    monkeypatch.setattr('cielink.review.verify_application', forbidden)
    monkeypatch.setattr('cielink.review._review', forbidden)
    monkeypatch.setattr('cielink.call_analysis.recover', forbidden)
    response = client.get(URL)
    assert response.status_code == 200
    stats = response.json()
    assert marker not in response.text and 'confirmed_terms' not in response.text
    assert stats['calls'] == dict(total=11, active=1, finished=10, unknown_status=0)
    assert stats['outcomes'] == dict(order=2, coverage_request=1, handoff=1, no_action=1, disconnected=1,
                                     engine_failure=1, unverified=2, other=1)
    assert stats['latency'] == dict(measured_turns=4, measured_calls=2, p50_ms=250, p95_ms=120000)
    assert stats['prices'] == dict(match=2, mismatch=1, unverified=1, measured_calls=2)
    assert stats['applications'] == dict(eligible_calls=3, reviewed_calls=2, checked_calls=1, needs_review_calls=1,
                                         missing_calls=1, fields=dict(match=2, mismatch=1, unverified=1, missing=2))
    assert stats['example'] == dict(id='trial', number=2, started_at=stats['example']['started_at'], outcome='order')
    assert stats['example']['started_at'] is not None


def test_example_falls_back_to_a_receipted_handoff_and_honors_priority(journal):
    path, client = journal
    store = ReviewStore(path)
    for sid in ('unsigned', 'bad-order', 'handoff', 'coverage', 'new-handoff'):
        store.start_session(sid)
    store.finish_session('unsigned', 'handoff')
    store.finish_session('bad-order', 'order', receipt=dict(receipt_id='r', operation_type='handoff', session_id='bad-order'))
    assert client.get(URL).json()['example'] is None
    for sid, kind, expected in [('handoff', 'handoff', 'handoff'), ('coverage', 'coverage_request', 'coverage'),
                                ('new-handoff', 'handoff', 'coverage')]:
        store.finish_session(sid, kind, receipt=dict(receipt_id=f'r-{sid}', operation_type=kind, session_id=sid))
        example = client.get(URL).json()['example']
        assert example['id'] == expected and example['outcome'] == ('handoff' if expected == 'handoff' else 'coverage_request')


def test_old_schema_is_read_without_migration_or_fabricated_checks(journal):
    path, client = journal
    with closing(sqlite3.connect(path)) as c, c:
        c.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, status TEXT, outcome TEXT, receipt TEXT, findings TEXT, analysis_status TEXT)')
        verified = dict(receipt_id='ref', operation_type='coverage_request', session_id='checked')
        c.execute("INSERT INTO sessions VALUES ('checked','finished','coverage_request',?,'[]','missing')", (json.dumps(verified),))
        c.execute("INSERT INTO sessions VALUES ('unknown','finished','order','bad json','[]','pending')")
        c.execute("INSERT INTO sessions VALUES ('wrong-type','finished','order',?,'[]','complete')",
                  (json.dumps(dict(verified, session_id='wrong-type')),))
        c.execute("INSERT INTO sessions VALUES ('incomplete',NULL,NULL,NULL,NULL,NULL)")
    original = path.read_bytes()
    stats = client.get(URL).json()
    assert path.read_bytes() == original
    assert stats['calls'] == dict(total=4, finished=3, active=0, unknown_status=1)
    assert stats['outcomes']['coverage_request'] == 1 and stats['outcomes']['unverified'] == 2
    assert stats['example'] == dict(id='checked', number=None, started_at=None, outcome='coverage_request')
    assert stats['applications']['missing_calls'] == 2 and stats['applications']['fields']['missing'] == 4
    assert stats['prices']['measured_calls'] == 0 and stats['latency']['p50_ms'] is None


@pytest.mark.parametrize('invalid', [{'session_id': 'different'}, {'operation_type': 'handoff'},
                                     {'receipt_id': ''}, {'session_id': None}])
def test_invalid_receipt_agrees_across_list_detail_and_statistics(journal, invalid):
    path, client = journal
    store = ReviewStore(path)
    sid = store.start_session('here')
    store.append_event(sid, 'text_displayed', 10, 'Заявка на подключение оформлена.')
    receipt = dict(receipt_id='r', session_id=sid, operation_type='order', confirmed_terms={'phone': '79001111111'})
    receipt.update(invalid)
    store.finish_session(sid, 'order', receipt=receipt)
    fields = [dict(field='address', label='Адрес', status='match', offset_ms=0),
              dict(field='phone', label='Телефон', status='mismatch', offset_ms=10, heard='•• 3333')]
    check = dict(status='review', fields=fields)
    findings = [{'code': 'operation_match', 'start_ms': 10, 'end_ms': 10, 'message': 'old verdict'},
                {'code': 'price_match', 'start_ms': 10, 'end_ms': 10, 'message': 'price checked'}]
    with store._connect() as c:
        c.execute("UPDATE sessions SET application_review=?,findings=?,analysis_status='complete' WHERE id=?",
                  (json.dumps(check), json.dumps(findings), sid))
    row, = client.get('/api/sessions').json()
    detail = client.get('/api/sessions/' + sid).json()
    stats = client.get(URL).json()
    assert row['receipt_linked'] is detail['receipt_linked'] is False
    assert row['quality_counts'] == detail['quality_counts'] == dict(positive=1, warning=3, critical=0)
    assert [f['code'] for f in detail['findings']] == ['operation_unverified', 'price_match']
    assert all(f['status'] == 'unverified' and f['heard'] is None for f in detail['application_review']['fields'])
    assert detail['display_phone'] is None and 'phone' not in detail['receipt']['confirmed_terms']
    assert stats['applications']['fields'] == dict(match=0, mismatch=0, unverified=2, missing=0)
    with store._connect() as c:
        saved = c.execute('SELECT application_review,findings FROM sessions WHERE id=?', (sid,)).fetchone()
    assert json.loads(saved[0]) == check and json.loads(saved[1]) == findings
