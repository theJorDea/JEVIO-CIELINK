import json
from threading import Event

import httpx
import pytest

from cielink_asr import bench_tts, tts


@pytest.mark.parametrize('engine, model', list(tts.ELEVEN_MODELS.items()))
def test_benchmark_measures_first_pcm_before_stream_completion(monkeypatch, engine, model):
    monkeypatch.setenv('ELEVENLABS_API_KEY', 'fixture')
    data = b'\x01\x00' * 2400

    class Audio(httpx.SyncByteStream):
        def __iter__(self):
            yield data[:1701]
            yield data[1701:]

    def open_stream(request):
        assert str(request.url).endswith('/voice-id/stream?output_format=pcm_24000')
        assert json.loads(request.content) == {
            'text': 'Проверьте второй корпус.', 'model_id': model, 'language_code': 'ru',
        }
        return httpx.Response(200, headers={'Content-Type': 'audio/pcm'}, stream=Audio())

    voice = tts.ElevenTurboTTS(speaker='voice-id', model=engine)
    voice.close()
    voice._client = httpx.Client(base_url='https://api.elevenlabs.io', transport=httpx.MockTransport(open_stream))
    try:
        ticks = iter([1., 1.15, 1.45])
        monkeypatch.setattr(bench_tts, 'perf_counter', lambda: next(ticks))
        result = bench_tts.measure(voice, 'Проверьте второй корпус.')
        assert result == {'first_pcm_ms': 150., 'total_ms': 450., 'audio_ms': 100.}
        cancel = Event()
        stream = voice.stream('Проверьте второй корпус.', cancel)
        assert len(next(stream)) == 1920
        cancel.set()
        assert list(stream) == []
    finally:
        voice.close()


@pytest.mark.parametrize('failure,attempts', [('connect', 2), ('busy', 2), ('quota_exceeded', 1)])
def test_retry_only_if_provider_did_not_start_synthesis(monkeypatch, failure, attempts):
    monkeypatch.setenv('ELEVENLABS_API_KEY', 'fixture')
    seen = []
    def transport(request):
        seen.append(request)
        if len(seen) == 1:
            if failure == 'connect':
                raise httpx.ConnectTimeout('TLS handshake timed out', request=request)
            code = 'too_many_concurrent_requests' if failure == 'busy' else failure
            return httpx.Response(429 if failure == 'busy' else 401, json={'detail': {'status': code}})
        return httpx.Response(200, headers={'Content-Type': 'audio/pcm'}, content=b'\x00\x01'*2400)
    voice = tts.ElevenTurboTTS()
    voice.close()
    voice._client = httpx.Client(base_url='https://api.elevenlabs.io', transport=httpx.MockTransport(transport))
    try:
        if attempts == 2:
            assert len(voice.synthesize('Секунду.')) == 2400
        else:
            with pytest.raises(RuntimeError, match='quota_exceeded'):
                voice.synthesize('Секунду.')
        assert len(seen) == attempts
    finally:
        voice.close()
