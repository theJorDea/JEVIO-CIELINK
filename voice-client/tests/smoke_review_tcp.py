r"""Opt-in two-repo review smoke. From PR18 (sibling jevio-backend-review):

    .\.venv\Scripts\python.exe tests/smoke_review_tcp.py

No installed servers, model turns, devices, credentials, or permanent recordings.
"""
import asyncio
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection
from types import SimpleNamespace
import wave


async def serve(app):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, log_level='warning'))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if task.done():
                await task
                raise RuntimeError('Server failed to start')
            await asyncio.sleep(.02)
        Path('port.tmp').write_text(str(sock.getsockname()[1]))
        Path('port.tmp').rename('port')
        # EOF even if the parent exits unexpectedly. Shut down only our own server.
        await asyncio.to_thread(sys.stdin.buffer.read, 1)
        server.should_exit = True
        await task


def get(port, path):
    conn = HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('GET', path)
        response = conn.getresponse()
        assert response.status == 200, (path, response.status)
        return response.read()
    finally:
        conn.close()


def exercise(port):
    import numpy as np
    from cielink_asr.echo import _VoiceBackend

    backend = _VoiceBackend(f'ws://127.0.0.1:{port}/ws/voice', review_rate=16000, tts_engine='silero')
    try:
        sid = backend.capture.sid
        clock = SimpleNamespace(currentTime=1., inputBufferAdcTime=.995, outputBufferDacTime=1.010)
        user = np.full(1600, .5, dtype='float32')
        assistant = np.full(1600, -.25, dtype='float32')
        backend.capture.append(user, assistant, clock, 20, False)
        backend.capture.upload()
    finally:
        backend.close()

    deadline = time.monotonic() + 5
    while True:
        detail = json.loads(get(port, '/api/sessions/' + sid))
        if detail['status'] == 'finished':
            break
        if time.monotonic() > deadline:
            raise TimeoutError('Session did not finish on WebSocket close')
        time.sleep(.05)
    assert detail['has_audio'] and detail['id'] == sid
    assert detail['recording_status'] == 'complete' and detail['tts_engine'] == 'silero'
    assert sorted(t['role'] for t in detail['tracks']) == ['assistant', 'user']
    for track in detail['tracks']:
        start, value = (15, 16384) if track['role'] == 'user' else (30, -8192)
        assert (track['visible'], track['start_ms'], track['duration_ms']) == (True, start, 100), track
        with wave.open(io.BytesIO(get(port, track['url']))) as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 16000, 1600)
            assert wav.readframes(1600) == value.to_bytes(2, 'little', signed=True) * 1600


def run(app, root):
    backend = Path(__file__).resolve().parents[2]
    python = os.environ.get('CIELINK_TEST_BACKEND_PYTHON', sys.executable)
    env = {k: os.environ[k] for k in ('SystemRoot', 'PATH', 'TEMP', 'TMP') if k in os.environ}
    env.update(PYTHONPATH=str(backend), PYTHONDONTWRITEBYTECODE='1', CIELINK_MODE='training',
               CIELINK_ALLOW_RAW_RECORDINGS='1', CIELINK_REVIEW_DB=str(root / 'review.db'),
               CIELINK_RECORDINGS_DIR=str(root / 'recordings'))
    with subprocess.Popen([python, Path(__file__).resolve(), '--serve', app], cwd=root,
                          env=env, stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 30
            while not (root / 'port').exists():
                if child.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f'{app} did not start (exit {child.poll()})')
                time.sleep(.05)
            port = int((root / 'port').read_text())
            exercise(port)
            assert (root / 'review.db').is_file() and len(list((root / 'recordings').glob('*.wav'))) == 2
        finally:
            child.stdin.close()
            child.wait(timeout=20)
        assert child.returncode == 0, child.returncode
    print(f'PASS {app} on 127.0.0.1:{port}: finished session, two verified WAV tracks')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--serve']:
        asyncio.run(serve(sys.argv[2]))
    else:
        if not __debug__:
            sys.exit('Run without -O to enable smoke assertions')
        for app in ('cielink.gemini_trial:app', 'cielink.api:app'):
            with tempfile.TemporaryDirectory(prefix='cielink-smoke-') as tmp:
                run(app, Path(tmp))
