import json
import multiprocessing
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

import pytest

from cielink import call_analysis as ca
from cielink.review import ReviewStore, router


def response(offset=20):
    content = {'summary': 'Понятное объяснение.', 'findings': [
        {'offset_ms': offset, 'severity': 'neutral', 'label': 'Уточнение', 'detail': 'Задан вопрос.'}]}
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content)}}]}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS', '1')
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS_SESSION_IDS', 'training-1')
    monkeypatch.setenv('CIELINK_MODE', 'training')
    monkeypatch.setenv('POLZA_API_KEY', 'mock-token')
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS_MODEL', 'google/test-model')
    def offline(*_, **__):
        pytest.fail('unexpected provider request')
    monkeypatch.setattr(ca.gemini, '_post', offline)
    return ReviewStore(tmp_path / 'review.db')


def terminal(store, sid='training-1'):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        data = store.detail(sid)['analysis']
        if data['status'] not in ('queued', 'running'):
            return data
        time.sleep(.01)
    pytest.fail('analysis did not settle')


def test_finish_async_private_and_durable(store, monkeypatch):
    called, release = threading.Event(), threading.Event()
    requests = []
    def post(key, body, **_):
        requests.append(body)
        called.set()
        assert release.wait(3)
        return response()
    monkeypatch.setattr(ca.gemini, '_post', post)
    sid = store.start_session('training-1')
    assert store.detail(sid)['analysis']['status'] == 'active'
    store.append_event(sid, 'partial', 1, 'partial-not-for-export')
    store.append_event(sid, 'offer_verified', 2, 'official-not-for-export')
    store.append_event(sid, 'reply_generated', 3, 'not-heard')
    for i, text in enumerate(('Ленина', 'Example@localhost', '+7 (900) 111-22-33', 'Иванов', 'Номер 3456', 'mock-token')):
        store.append_event(sid, 'final', i + 4, text)
    store.append_event(sid, 'text_displayed', 20, 'Какой вариант удобнее?')
    store.finish_session(sid, 'no_action', address='улица Ленина',
                         receipt={'spoken_reference': 3456, 'confirmed_terms': {'name': 'Иван Иванов'}})
    try:
        assert called.wait(2)
        assert ReviewStore(store.db).detail(sid)['analysis']['status'] == 'running'
        with pytest.raises(ValueError):
            store.finish_session(sid, 'no_action')
        store.start_session('other')  # remote processing does not lock the DB
    finally:
        release.set()
    analysis = terminal(store)
    assert analysis == dict(status='complete', error=None, summary='Понятное объяснение.', findings=[
        {'offset_ms': 20, 'severity': 'neutral', 'label': 'Уточнение', 'detail': 'Задан вопрос.'}])
    assert ReviewStore(store.db).detail(sid)['analysis'] == analysis
    assert len(requests) == 1 and requests[0]['model'] == 'google/test-model'
    events = json.loads(requests[0]['messages'][1]['content'])
    assert [e['text'] for e in events] == ['[redacted]'] * 6 + ['Какой вариант удобнее?']
    assert all(set(e) == {'type', 'offset_ms', 'text'} for e in events)


@pytest.mark.parametrize(('setting', 'value'), [('CIELINK_CALL_ANALYSIS', '0'),
    ('CIELINK_CALL_ANALYSIS_SESSION_IDS', '*'), ('CIELINK_MODE', 'production')])
def test_never_enroll_history(store, monkeypatch, setting, value):
    with monkeypatch.context() as patch:
        patch.setenv(setting, value)
        sid = store.start_session('training-1')
        store.append_event(sid, 'final', 20, 'hello')
        store.finish_session(sid, 'test')
    assert ReviewStore(store.db).detail(sid)['analysis']['status'] == 'not_requested'


def queue_without_dispatch(store, monkeypatch):
    sid = store.start_session('training-1')
    store.append_event(sid, 'final', 20, 'Нужен интернет.')
    with monkeypatch.context() as patch:
        patch.setattr(ca, 'recover', lambda *_: None)
        store.finish_session(sid, 'test')
    assert store.detail(sid)['analysis']['status'] == 'queued'
    return sid


def _restart(db, barrier, counter):
    def post(*_, **__):
        with counter.get_lock():
            counter.value += 1
        return response()
    ca.gemini._post = post  # child processes never contact a provider
    barrier.wait(timeout=12)
    assert terminal(ReviewStore(db))['status'] == 'complete'


def test_restart_and_concurrent_sqlite_claim(store, monkeypatch):
    queue_without_dispatch(store, monkeypatch)
    ctx = multiprocessing.get_context('spawn')
    barrier, counter = ctx.Barrier(2), ctx.Value('i', 0)
    processes = [ctx.Process(target=_restart, args=(store.db, barrier, counter)) for _ in range(2)]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
                process.join()
    assert counter.value == 1


def test_api_startup_recovers_before_first_request(store, monkeypatch):
    queue_without_dispatch(store, monkeypatch)
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(store.db))
    monkeypatch.setattr(ca.gemini, '_post', lambda *_, **__: response())
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 2345)) as client:
        expected = terminal(store)
        assert expected['status'] == 'complete'
        assert client.get('/api/sessions/training-1').json()['analysis'] == expected


def test_restart_permission_rechecked_and_provider_failure_visible(store, monkeypatch):
    sid = queue_without_dispatch(store, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setenv('CIELINK_CALL_ANALYSIS_SESSION_IDS', 'different')
        assert ReviewStore(store.db).detail(sid)['analysis']['status'] == 'queued'
    def fail(*_, **__):
        raise TimeoutError('provider body with sensitive data')
    monkeypatch.setattr(ca.gemini, '_post', fail)
    assert terminal(ReviewStore(store.db))['error'] == 'provider_or_worker_failure'


def test_interrupted_dispatch_not_reuploaded(store, monkeypatch):
    sid = queue_without_dispatch(store, monkeypatch)
    with store._connect() as c:
        c.execute("UPDATE call_analysis SET status='running',deadline=0 WHERE session_id=?", (sid,))
    assert ReviewStore(store.db).detail(sid)['analysis']['error'] == 'dispatch_timeout_or_interruption'


@pytest.mark.parametrize(('key', 'offset', 'error'), [('', 20, 'configuration_error'),
    ('mock', 21, 'invalid_analysis_or_input'), ('mock', True, 'invalid_analysis_or_input')])
def test_invalid_output_and_missing_key(store, monkeypatch, key, offset, error):
    monkeypatch.setenv('POLZA_API_KEY', key)
    monkeypatch.setattr(ca.gemini, '_post', lambda *_, **__: response(offset))
    sid = queue_without_dispatch(store, monkeypatch)
    assert terminal(ReviewStore(store.db), sid)['error'] == error


def test_enabled_after_start_does_not_enroll_in_flight_or_history(store, monkeypatch):
    monkeypatch.delenv('CIELINK_CALL_ANALYSIS_SESSION_IDS')
    with monkeypatch.context() as patch:
        patch.setenv('CIELINK_CALL_ANALYSIS', '0')
        prior = store.start_session()
        active = store.start_session()
        store.finish_session(prior, 'test')
    restarted = ReviewStore(store.db)
    restarted.finish_session(active, 'test')
    for sid in (prior, active):
        assert restarted.detail(sid)['analysis']['status'] == 'not_requested'
    sid = restarted.start_session()
    restarted.append_event(sid, 'final', 20, 'Нужен интернет.')
    monkeypatch.setattr(ca.gemini, '_post', lambda *_, **__: response())
    ReviewStore(store.db).finish_session(sid, 'test')
    assert terminal(restarted, sid)['status'] == 'complete'


def test_ws_generated_id_enrolled_without_allowlist(store, monkeypatch):
    from unittest.mock import AsyncMock
    from cielink import gemini_trial
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(store.db))
    monkeypatch.delenv('CIELINK_CALL_ANALYSIS_SESSION_IDS')
    monkeypatch.setattr(gemini_trial, 'generate', AsyncMock(return_value='Хорошо.'))
    monkeypatch.setattr(ca.gemini, '_post', lambda *_, **__: response())
    with TestClient(gemini_trial.app).websocket_connect('/ws/voice') as ws:
        sid = ws.receive_json()['session_id']
        ws.send_json({'type': 'final', 'offset_ms': 20, 'text': 'Нужен интернет.'})
        assert ws.receive_json()['type'] == 'reply'
    assert terminal(store, sid)['status'] == 'complete'


def test_no_final_or_delivered_text(store):
    sid = store.start_session('training-1')
    store.append_event(sid, 'reply_generated', 20, 'not delivered')
    store.finish_session(sid, 'test')
    assert terminal(store)['status'] == 'missing'


def test_manual_analysis_is_scoped_to_the_selected_call_and_playback_start(store, monkeypatch):
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(store.db))
    monkeypatch.delenv('CIELINK_CALL_ANALYSIS_MODEL')
    with monkeypatch.context() as patch:
        patch.setenv('CIELINK_CALL_ANALYSIS_AUTO', '0')
        sid = store.start_session('training-1')
        store.append_event(sid, 'final', 5, 'Хочу узнать условия.')
        store.append_event(sid, 'reply_generated', 10, 'Уточню ваш вопрос.')
        store.append_event(sid, 'playback_started', 20)
        store.append_event(sid, 'playback_ended', 80, 'Уточню ваш вопрос.')
        store.finish_session(sid, 'test')
    assert store.detail(sid)['analysis']['status'] == 'not_requested'

    calls = []

    def post(_, body, *, timeout, on_content):
        calls.append(body)
        assert timeout > 2.5
        assert body['stream'] is True and callable(on_content)
        assert body['model'] == 'google/gemini-2.5-pro'
        assert [e['offset_ms'] for e in json.loads(body['messages'][1]['content'])] == [5, 20]
        return response()

    monkeypatch.setattr(ca.gemini, '_post', post)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url='http://127.0.0.1:8032', client=('127.0.0.1', 2345)) as client:
        path = f'/api/sessions/{sid}/analysis'
        assert client.post(path, json={}, headers={'origin': 'http://example.test'}).status_code == 403
        assert client.post(path).status_code == 415
        assert not calls
        assert client.post(path, json={}, headers={'origin': 'http://127.0.0.1:5183'}).status_code == 202
        assert terminal(store)['status'] == 'complete'
        assert client.post(path, json={}).json() == {'status': 'complete'}
    assert len(calls) == 1


def test_address_correction_and_assistant_result_survive_redaction(store, monkeypatch):
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS_API_KEY', 'analysis-only-key')
    assert ca._key() == 'analysis-only-key'
    sid = store.start_session('training-1')
    store.append_event(sid, 'final', 10, 'Лесной проспект, дом 13. Ой, точнее, дом 15.')
    store.append_event(sid, 'playback_started', 20)
    store.append_event(sid, 'playback_ended', 30, 'Проспект Запишите Лесной, дом 15: пока не можем подключить этот дом. Заявку не создаю.')
    with store._connect() as connection:
        events = ca._evidence(connection, sid)
    assert [event['offset_ms'] for event in events] == [10, 20]
    assert 'клиент исправляет' in events[0]['text']
    assert all(cue in events[1]['text'] for cue in ('слово команды', 'подключение недоступно', 'отказался оформлять заявку'))
    assert not any(value in json.dumps(events, ensure_ascii=False) for value in ['Лесной', '13', 'дом 15'])


def test_progress_stream_and_final_validated_marks(store, monkeypatch):
    """A subscriber reads the active job and never enqueues its own upload."""
    from io import BytesIO

    monkeypatch.setenv('CIELINK_REVIEW_DB', str(store.db))
    sid = queue_without_dispatch(store, monkeypatch)
    published, subscribed = threading.Event(), threading.Event()
    requests = []

    def provider(_, body, *, timeout, on_content):
        requests.append(body['stream'])
        text = response()['choices'][0]['message']['content']
        text = json.dumps(json.loads(text), ensure_ascii=False)
        before, after = text.split(' объяснение')
        on_content(before)
        published.set()
        assert subscribed.wait(3)
        def sse(obj):
            return b'data: ' + json.dumps(obj).encode() + b'\n\n'
        wire = BytesIO(sse({'choices': [{'index': 0, 'delta': {'reasoning': 'never show this'}}]})
                       + sse({'choices': [{'delta': {'content': ' объяснение' + after}, 'finish_reason': 'stop'}]})
                       + b'data: [DONE]\n\n')
        result = ca.gemini._streamed_completion(wire, on_content)
        result['choices'][0]['message']['content'] = before + result['choices'][0]['message']['content']
        return result

    monkeypatch.setattr(ca.gemini, '_post', provider)
    ca.recover(store)
    assert published.wait(2)
    assert store.list_sessions()[0]['ai_status'] == 'running'
    original = ca.detail
    def capture(*args):
        snapshot = original(*args)
        if snapshot['status'] == 'running' and snapshot['summary'] == 'Понятное':
            subscribed.set()
        return snapshot
    monkeypatch.setattr(ca, 'detail', capture)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, base_url='http://localhost', client=('127.0.0.1', 4444))
    response_stream = client.get(f'/api/sessions/{sid}/analysis/stream')
    assert response_stream.headers['content-type'].startswith('text/event-stream')
    states = [json.loads(line[6:]) for line in response_stream.text.splitlines() if line.startswith('data: ')]
    assert (states[0]['status'], states[0]['summary'], states[0]['findings']) == ('running', 'Понятное', [])
    assert states[-1] == terminal(store) and states[-1]['findings'][0]['offset_ms'] == 20
    assert 'never show this' not in response_stream.text and requests == [True]
    assert client.get('/api/sessions/absent/analysis/stream').status_code == 404


def test_invalid_terminal_clear_partial_summary(store, monkeypatch):
    def provider(*_, on_content, **__):
        on_content('{"summary":"Черновик')
        return response(offset=999)
    monkeypatch.setattr(ca.gemini, '_post', provider)
    queue_without_dispatch(store, monkeypatch)
    ca.recover(store)
    final = terminal(store)
    assert final['status'] == 'error' and final['summary'] is None and final['findings'] == []


def test_list_counts_sources_without_leaking_transcripts(store):
    sid = store.start_session('counts')
    rules = [{'code': code} for code in ('price_match', 'price_unverified', 'receipt_mismatch')]
    rules.append({'message': 'sensitive transcript'})
    fields = {'fields': [{'status': status} for status in ('match', 'unverified')]}
    marks = [{'severity': severity, 'offset_ms': ms, 'label': 'private finding'}
             for ms, severity in enumerate(('warning', 'critical', 'neutral', 'positive'), 1)]
    with store._connect() as c:
        receipt = dict(receipt_id='r', session_id=sid, operation_type='order')
        c.execute("""UPDATE sessions SET status='finished',outcome='order',analysis_status='complete',
                     receipt=?,findings=?,application_review=? WHERE id=?""",
                  (json.dumps(receipt), json.dumps(rules), json.dumps(fields), sid))
        c.execute("INSERT INTO call_analysis(session_id,status,findings) VALUES (?,'complete',?)",
                  (sid, json.dumps(marks)))
    row, = store.list_sessions()
    assert row['ai_status'] == 'complete' and 'sensitive transcript' not in json.dumps(row)
    assert row['timeline_markers'] == [{key: m[key] for key in ('severity', 'offset_ms')} for m in marks]
    assert 'private finding' not in json.dumps(row)
    assert row['quality_counts'] == dict(positive=3, warning=3, critical=2)
    with store._connect() as c:
        c.execute("UPDATE call_analysis SET status='running',deadline=1 WHERE session_id=?", (sid,))
    row, = store.list_sessions()
    assert row['ai_status'] == 'error'
    assert row['timeline_markers'] == []
    assert row['quality_counts'] == dict(positive=2, warning=2, critical=1)
    with store._connect() as c:
        receipt['session_id'] = 'another'
        c.execute("UPDATE sessions SET receipt=? WHERE id=?", (json.dumps(receipt), sid))
    row, = store.list_sessions()
    assert row['receipt_linked'] is False and row['quality_counts'] == dict(positive=1, warning=4, critical=0)
