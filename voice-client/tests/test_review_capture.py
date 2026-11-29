import time
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from cielink_asr import echo, review_capture as rc

URL = 'ws://127.0.0.1:8011/ws/voice'
READY = dict(type='ready', session_id='abc', review_recording_token='t' * 32)
CLOCK = SimpleNamespace(inputBufferAdcTime=10.99, currentTime=11, outputBufferDacTime=11.02)


@pytest.mark.parametrize('url', ['ws://localhost/ws/voice', 'ws://192.168.1.1/ws/voice',
                                 'ws://127.0.0.1@example.org/ws/voice', URL + '?proxy=x',
                                 'wss://127.0.0.1/ws/voice', 'ws://0.0.0.0/ws/voice'])
def test_capture_is_numeric_loopback_only(url):
    with pytest.raises(ValueError):
        rc.local_target(url)


def test_unnegotiated_recording_never_opens_audio(monkeypatch):
    from contextlib import closing
    import websockets.sync.client

    closed = []
    sentinel = object()
    monkeypatch.setattr('socket.create_connection', lambda target, timeout: sentinel)
    def connect(*args, **options):
        assert options['sock'] is sentinel
        assert options['proxy'] is None and options['additional_headers'] == {'X-Cielink-Record-Review': '1'}
        return closing(SimpleNamespace(recv=lambda **kw: '{"type":"ready","session_id":"abc"}', close=lambda: closed.append(1)))
    monkeypatch.setattr(websockets.sync.client, 'connect', connect)
    with pytest.raises(RuntimeError, match='did not authorize'):
        echo._VoiceBackend(URL, review_rate=16000)
    assert closed


def test_live_callback_records_input_and_render_not_unplayed_greeting_tail(monkeypatch):
    import sys
    monkeypatch.setattr(rc, 'MAX_TRACK_BYTES', 32)
    capture = rc.ReviewCapture(URL, READY, 16000)
    calls = []
    backend = SimpleNamespace(capture=capture, offset_ms=lambda: 300, greeting='Hello', close=lambda: calls.append('close'))
    monkeypatch.setattr(echo, '_VoiceBackend', lambda url, review_rate: backend)
    monkeypatch.setattr(capture, 'upload', lambda: calls.append('upload'))
    class Stream:
        def __init__(self, *, callback, **_):
            self.callback = callback
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
    stream = None
    def open_stream(**kwargs):
        nonlocal stream
        stream = Stream(**kwargs)
        return stream
    class FrameQueue(echo.queue.Queue):
        def get(self, *args, **kwargs):
            if self.maxsize:
                mic = np.array([.2, .3, .4, .5], dtype='float32')[:, None]
                stream.callback(mic, np.empty_like(mic), 4, CLOCK, None)
                mic.fill(0)  # PortAudio can reuse this memory immediately
                raise KeyboardInterrupt
            return super().get(*args, **kwargs)
    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(Stream=open_stream))
    monkeypatch.setattr(echo.queue, 'Queue', FrameQueue)
    tts = SimpleNamespace(sample_rate=16000, synthesize=lambda _: np.linspace(0, 1, 321, dtype='float32'))
    with pytest.raises(KeyboardInterrupt):
        echo._run_live_conversation(sample_rate=16000, engine=None, synthesizer=tts, llm=None,
                                    system_prompt='', silence_ms=1200, threshold=.01, voice_url=URL, record_review=True)
    assert capture.count == 4 and capture.offsets == (290, 320)
    capture.finish()
    try:
        for path, expected in zip(capture.paths, ([.2, .3, .4, .5], tts.synthesize('')[:4]), strict=True):
            with wave.open(str(path)) as wav:
                actual = np.frombuffer(wav.readframes(4), dtype='<i2') / 32767
                np.testing.assert_allclose(actual, expected, atol=1 / 32767)
    finally:
        capture.discard()
    assert calls == ['upload', 'close']


def test_truncates_at_bound_and_stops_on_overrun(monkeypatch):
    monkeypatch.setattr(rc, 'MAX_TRACK_BYTES', 16)
    block = np.ones(6)
    for status, expected in [(True, 6), (False, 8)]:
        cap = rc.ReviewCapture(URL, READY, 16000)
        cap.append(block, block, CLOCK, 0, None)
        cap.append(block, block, CLOCK, 20, status)
        assert cap.stopped and cap.count == expected
        cap.finish()
        cap.discard()


def test_both_wav_headers_can_be_read_before_disconnect():
    cap = rc.ReviewCapture(URL, READY, 8000)
    frame = np.full(160, .2, dtype=np.float32)
    try:
        for i in range(105):
            cap.append(frame, -frame, CLOCK, i * 20, None)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                for path in cap.paths:
                    with wave.open(str(path)) as wav:
                        if wav.getnframes() < 16000 or len(wav.readframes(16000)) < 32000:
                            break
                else:
                    return
            except (FileNotFoundError, EOFError, wave.Error):
                pass
            time.sleep(.01)
        pytest.fail('both WAV headers should expose two seconds while the session is still open')
    finally:
        cap.finish()
        cap.discard()
