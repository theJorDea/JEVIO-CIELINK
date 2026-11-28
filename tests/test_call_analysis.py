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
        {'offset_ms': offset, 'label': 'Уточнение', 'detail': 'Задан вопрос.'}]}
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content)}}]}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS', '1')
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS_SESSION_IDS', 'training-1')
    monkeypatch.setenv('CIELINK_MODE', 'training')
    monkeypatch.setenv('POLZA_API_KEY', 'mock-token')
    monkeypatch.setenv('CIELINK_CALL_ANALYSIS_MODEL', 'google/test-model')
    def offline(*_):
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
    def post(key, body):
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
        {'offset_ms': 20, 'label': 'Уточнение', 'detail': 'Задан вопрос.'}])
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
    def post(*_):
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
    monkeypatch.setattr(ca.gemini, '_post', lambda *_: response())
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
    def fail(*_):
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
    monkeypatch.setattr(ca.gemini, '_post', lambda *_: response(offset))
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
    monkeypatch.setattr(ca.gemini, '_post', lambda *_: response())
    ReviewStore(store.db).finish_session(sid, 'test')
    assert terminal(restarted, sid)['status'] == 'complete'


def test_ws_generated_id_enrolled_without_allowlist(store, monkeypatch):
    from unittest.mock import AsyncMock
    from cielink import gemini_trial
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(store.db))
    monkeypatch.delenv('CIELINK_CALL_ANALYSIS_SESSION_IDS')
    monkeypatch.setattr(gemini_trial, 'generate', AsyncMock(return_value='Хорошо.'))
    monkeypatch.setattr(ca.gemini, '_post', lambda *_: response())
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
