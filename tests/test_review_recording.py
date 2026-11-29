import io
import wave
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from cielink import api, gemini_trial
from cielink import review_recording as recording

OPT_IN = {'X-Cielink-Record-Review': '1'}
WS = 'ws://localhost/ws/voice'


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('CIELINK_CRM_URL', raising=False)  # use the temp working directory
    monkeypatch.setenv('CIELINK_ALLOW_RAW_RECORDINGS', '1')
    monkeypatch.setenv('CIELINK_MODE', 'training')
    monkeypatch.setenv('CIELINK_RECORDINGS_DIR', str(tmp_path / 'wav'))
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(tmp_path / 'review.db'))


def local(app, peer='127.0.0.1'):
    return TestClient(app, base_url='http://localhost', client=(peer, 23000))


@pytest.mark.parametrize('app', [api.app, gemini_trial.app])
def test_capture_active_only(app):
    pcm = b'\x01\x80\xff\x7f' * 256
    with local(app) as client, client.websocket_connect(WS, headers=OPT_IN) as other:
        another = other.receive_json()
        with client.websocket_connect(WS, headers=OPT_IN) as ws:
            ready = ws.receive_json()
            sid, token = ready['session_id'], ready['review_recording_token']
            assert token != another['review_recording_token']
            headers = {'Authorization': 'Bearer ' + token, 'X-Start-Ms': '321', 'X-Sample-Rate': '16000'}
            url = '/api/review-recording/' + sid
            assert client.post(url.replace(sid, another['session_id']) + '/user', headers=headers, content=pcm).status_code == 403
            for role in ('user', 'assistant'):
                assert client.post(url + '/' + role, headers=headers, content=pcm).status_code == 204
                assert client.post(url + '/' + role, headers=headers, content=pcm).status_code == 409
            tracks = client.get('/api/sessions/' + sid).json()['tracks']
            assert [(t['role'], t['start_ms']) for t in tracks] == [('user', 321), ('assistant', 321)]
            with wave.open(io.BytesIO(client.get(tracks[0]['url']).content)) as wav:
                assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
                assert wav.readframes(wav.getnframes()) == pcm
        assert client.post(url + '/user', headers=headers, content=pcm).status_code == 403


@pytest.mark.parametrize('app', [api.app, gemini_trial.app])
@pytest.mark.parametrize('engine', ['silero', 'eleven-flash-v2.5'])
def test_long_recording_pair_is_registered_atomically(app, tmp_path, engine):
    with local(app) as client, client.websocket_connect(
        WS, headers={**OPT_IN, 'X-Cielink-TTS': engine}
    ) as ws:
        ready = ws.receive_json()
        sid = ready['session_id']
        url = '/api/review-recording/' + sid
        frames = 8_000 * 121
        caller = b'\x01\x80' * frames
        agent = b'\xff\x7f' * frames
        headers = {
            'Authorization': 'Bearer ' + ready['review_recording_token'],
            'X-Sample-Rate': '8000', 'X-Sample-Count': str(frames),
            'X-User-Start-Ms': '7', 'X-Assistant-Start-Ms': '25',
            'X-Recording-Status': 'complete',
        }
        assert client.post(url, headers=headers, content=caller).status_code == 400
        assert client.get('/api/sessions/' + sid).json()['tracks'] == []
        assert not list((tmp_path / 'wav').iterdir())
        assert client.post(url, headers=headers, content=caller + agent).status_code == 204
        assert client.post(url, headers=headers, content=caller + agent).status_code == 409
        detail = client.get('/api/sessions/' + sid).json()
        assert detail['recording_status'] == 'complete'
        assert detail['tts_engine'] == engine
        assert detail['duration_ms'] == 121025
        assert [t['start_ms'] for t in detail['tracks']] == [7, 25]
        for track, expected in zip(detail['tracks'], (caller, agent), strict=True):
            with wave.open(io.BytesIO(client.get(track['url']).content)) as wav:
                assert wav.getnframes() == frames
                assert wav.readframes(frames) == expected


@pytest.mark.parametrize('peer,host,headers,enabled', [
    ('127.0.0.1', 'localhost', {}, '1'),
    ('127.0.0.1', 'localhost', OPT_IN, 'true'),
    ('192.0.2.1', 'localhost', OPT_IN, '1'),
    ('127.0.0.1', 'example.org', OPT_IN, '1'),
    ('127.0.0.1', 'localhost', {**OPT_IN, 'Origin': 'http://localhost'}, '1'),
    ('127.0.0.1', 'localhost', {**OPT_IN, 'Forwarded': ''}, '1'),
    ('127.0.0.1', 'localhost', {**OPT_IN, 'X-Forwarded-Host': 'localhost'}, '1'),
])
def test_no_token(peer, host, headers, enabled, monkeypatch):
    monkeypatch.setenv('CIELINK_ALLOW_RAW_RECORDINGS', enabled)
    with local(gemini_trial.app, peer).websocket_connect(f'ws://{host}/ws/voice', headers=headers) as ws:
        assert 'review_recording_token' not in ws.receive_json()


def test_reject_before_persisting(tmp_path, monkeypatch):
    with local(gemini_trial.app) as client, client.websocket_connect(WS, headers=OPT_IN) as ws:
        ready = ws.receive_json()
        url = '/api/review-recording/' + ready['session_id'] + '/user'
        headers = {'Authorization': 'Bearer ' + ready['review_recording_token'], 'X-Start-Ms': '0', 'X-Sample-Rate': '16000'}

        def post(extra=None, body=b'\x00\x00', target=url):
            return client.post(target, headers={**headers, **(extra or {})}, content=body).status_code

        for extra in ({'Origin': ''}, {'Sec-Fetch-Site': 'none'}, {'X-Forwarded-For': '127.0.0.1'},
                      {'Via': 'proxy'}, {'Host': '127.0.0.1@example.org'}, {'Authorization': 'Bearer wrong'}):
            assert post(extra) == 403
        with local(gemini_trial.app, '192.0.2.7') as remote:
            assert remote.post(url, headers=headers, content=b'00').status_code == 403
        assert post({'Host': 'localhost:8099'}) == 403
        assert post(target='http://localhost:8099' + url) == 403
        for extra in ({'X-Sample-Rate': '7999'}, {'X-Sample-Rate': '96001'}, {'X-Start-Ms': '-1'},
                      {'X-Start-Ms': '86400001'}, {'X-Sample-Rate': '1.5'}):
            assert post(extra) == 400
        assert post(body=b'') == post(body=b'1') == 400
        assert post(target=url[:-4] + 'bad') == 400
        assert post({'X-Sample-Rate': '8000'}, b'00' * (8000 * 120 + 1)) == 413
        assert post({'X-Sample-Rate': '96000'}, b'0' * (recording.MAX_BYTES + 2)) == 413
        monkeypatch.setenv('CIELINK_ALLOW_RAW_RECORDINGS', '0')
        assert post() == 403
        assert not (tmp_path / 'wav').exists()


def test_retry_after_invalid_body_and_nondefault_port():
    with local(gemini_trial.app) as client, client.websocket_connect('ws://localhost:8099/ws/voice', headers=OPT_IN) as ws:
        ready = ws.receive_json()
        url = f"http://localhost:8099/api/review-recording/{ready['session_id']}"
        headers = {'Authorization': 'Bearer ' + ready['review_recording_token'], 'X-Start-Ms': '86400000'}
        for role, rate in [('user', '8000'), ('assistant', '96000')]:
            headers['X-Sample-Rate'] = rate
            assert client.post(url + '/' + role, headers=headers, content=b'1').status_code == 400
            assert client.post(url + '/' + role, headers=headers, content=b'00').status_code == 204


def test_disconnect_during_wav_write_revokes_upload(tmp_path, monkeypatch):
    writing, release = Event(), Event()
    write = recording._write_wav

    def delayed(*args):
        write(*args)
        writing.set()
        assert release.wait(5)

    monkeypatch.setattr(recording, '_write_wav', delayed)
    with local(gemini_trial.app) as client, ThreadPoolExecutor(1) as pool:
        try:
            with client.websocket_connect(WS, headers=OPT_IN) as ws:
                ready = ws.receive_json()
                sid = ready['session_id']
                url = f'/api/review-recording/{sid}/user'
                headers = {'Authorization': 'Bearer ' + ready['review_recording_token'], 'X-Start-Ms': '0', 'X-Sample-Rate': '16000'}
                upload = pool.submit(client.post, url, content=b'00', headers=headers)
                assert writing.wait(5)
                assert client.post(url, headers=headers, content=b'00').status_code == 409
        finally:
            release.set()
        assert upload.result(timeout=5).status_code == 403
        assert client.get('/api/sessions/' + sid).json()['tracks'] == []
        assert not list((tmp_path / 'wav').iterdir())
