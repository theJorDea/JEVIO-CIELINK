import json
from email.message import Message
from io import BytesIO

from cielink_asr import bench_tts, tts


def test_benchmark_measures_first_pcm_before_stream_completion(monkeypatch):
    monkeypatch.setenv('ELEVENLABS_API_KEY', 'fixture')
    data = b'\x01\x00' * 2400
    headers = Message()
    headers['Content-Type'] = 'audio/pcm'

    class Response(BytesIO):
        def read1(self, _n):
            return self.read(1701)

    def open_stream(request, timeout):
        assert request.full_url.endswith('/voice-id/stream?output_format=pcm_24000')
        assert json.loads(request.data) == {
            'text': 'Проверьте второй корпус.', 'model_id': 'eleven_v4_turbo', 'language_code': 'ru',
        }
        response = Response(data)
        response.headers = headers
        return response

    monkeypatch.setattr(tts, 'urlopen', open_stream)
    ticks = iter([1., 1.15, 1.45])
    monkeypatch.setattr(bench_tts, 'perf_counter', lambda: next(ticks))
    result = bench_tts.measure(tts.ElevenTurboTTS(speaker='voice-id'), 'Проверьте второй корпус.')
    assert result == {'first_pcm_ms': 150., 'total_ms': 450., 'audio_ms': 100.}
