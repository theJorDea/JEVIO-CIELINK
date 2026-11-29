import numpy as np
import pytest
from types import SimpleNamespace

from cielink_asr import echo
from cielink_asr.echo import _InterruptiblePlayback, _resolve_voice_url, _spoken_numbers, _turn_pause_ms


def test_tts_receives_russian_words_for_amounts_and_speeds():
    assert _spoken_numbers('До 500 мегабит. 1700 рублей. Номер 13.') == (
        'До пятисот мегабит. одна тысяча семьсот рублей. Номер тринадцать.'
    )
    assert _spoken_numbers('Нужно внести 1700 рублей.') == 'Нужно внести одну тысячу семьсот рублей.'


def test_pause_depends_on_transcript_and_speaker_pace():
    assert _turn_pause_ms('Да, оформляйте.', 1200, 0) == 800
    assert _turn_pause_ms('Да, оформляйте.', 1200, 0, speech_ms=1800) == 1200
    assert _turn_pause_ms('Здравствуйте!', 1200, 0) == 1200
    assert _turn_pause_ms('Здравствуйте, хотел бы подключить.', 1200, 0) == 1800
    assert _turn_pause_ms('Алло, как мне интернет подключить?', 1200, 0) == 1200
    assert _turn_pause_ms('Мой бюджет не больше…', 1200, 0) == 1800
    assert _turn_pause_ms('Дом 18, корпус', 1200, 0) == 1800
    assert _turn_pause_ms('Хочу подключить интернет.', 1200, 1050) == 1350
    assert _turn_pause_ms('Да, оформляйте.', 1200, 1050) == 1350


def test_live_voice_backend_defaults_to_local_training_api():
    assert _resolve_voice_url(None, standalone=False, env={}) == (
        "ws://127.0.0.1:8000/ws/voice"
    )


def test_voice_backend_can_be_overridden_or_disabled():
    assert _resolve_voice_url(
        None, standalone=False, env={"CIELINK_VOICE_URL": "ws://stand.test/voice"}
    ) == "ws://stand.test/voice"
    assert _resolve_voice_url(
        "ws://explicit.test/voice", standalone=False, env={}
    ) == "ws://explicit.test/voice"
    assert _resolve_voice_url(None, standalone=True, env={}) is None


def test_playback_interrupt_discards_remaining_speech():
    playback = _InterruptiblePlayback(np)
    playback.play(np.ones(12, dtype="float32"), frame_samples=4)
    output = np.empty((4, 1), dtype="float32")

    playback.render(output, 4)
    assert output[:, 0].tolist() == [1.0] * 4
    assert playback.events.get_nowait() == ("started", None)

    playback.interrupt()
    playback.render(output, 4)

    assert output[:, 0].tolist() == [0.0] * 4
    assert not playback.speaking.is_set()
    assert playback.events.get_nowait() == ("interrupted", None)


def test_playback_reports_natural_completion():
    playback = _InterruptiblePlayback(np)
    playback.play(np.ones(4, dtype="float32"), frame_samples=4)
    output = np.empty((4, 1), dtype="float32")

    playback.render(output, 4)
    playback.render(output, 4)

    assert playback.events.get_nowait() == ("started", None)
    assert playback.events.get_nowait() == ("ended", None)
    assert not playback.speaking.is_set()


def test_playback_waits_for_the_second_fragment_before_reporting_complete():
    playback = _InterruptiblePlayback(np)
    frame = np.ones(4, dtype='float32')
    output = np.empty((4, 1), dtype='float32')
    playback.play(frame, 4, more=True)
    playback.render(output, 4)
    playback.render(output, 4)
    assert playback.events.get_nowait() == ('started', None)
    assert playback.events.empty() and playback.speaking.is_set()
    playback.append_last(frame, 4)
    playback.render(output, 4)
    playback.render(output, 4)
    assert playback.events.get_nowait() == ('ended', None)
    assert playback.events.empty()


def _mock_audio_input(monkeypatch, frames):
    import sys

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(echo, 'time', SimpleNamespace(monotonic=lambda: clock.now))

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
            if self.maxsize and self.empty():
                value = next(frames)
                clock.now += 0.020
                frame = np.full((320, 1), value, dtype='float32')
                stream.callback(frame, np.empty_like(frame), 320, None, None)
            return super().get(*args, **kwargs)

    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(Stream=open_stream))
    monkeypatch.setattr(echo.queue, 'Queue', FrameQueue)
    return clock


def test_live_ignores_noise_and_waits_for_an_unfinished_address(monkeypatch):
    frames = iter([1, 0, 1, 1, 1, 0] + [1] * 16 + [0] * 10 + [1] * 16 + [0] * 31
                  + [1] * 5 + [0] + [1] * 6 + [0])
    _mock_audio_input(monkeypatch, frames)
    transcripts = iter(['.', 'Дом 18, корпус первый.', 'Стоп, корпус второй.'])
    sent = []

    class Backend:
        greeting = None

        def final(self, text):
            sent.append(('final', text))
            return text, 'Ответ'

        def send(self, event, **_):
            sent.append((event, None))

        def close(self):
            pass

    monkeypatch.setattr(echo, '_VoiceBackend', lambda _: Backend())
    def new_session():
        text = next(transcripts)
        voiced_frames = 0

        def feed(audio):
            nonlocal voiced_frames
            voiced_frames += int((audio > 0).sum()) // 320
            partial = 'Дом 18, корпус' if text.startswith('Дом 18') and voiced_frames < 24 else text
            return SimpleNamespace(e2e_delta='', e2e_text=partial)

        def finish():
            if text.startswith('Дом 18'):
                assert voiced_frames == 32
            return SimpleNamespace(e2e_delta='', e2e_text=text)

        return SimpleNamespace(feed=feed, finish=finish)

    engine = SimpleNamespace(new_session=new_session)
    synth = SimpleNamespace(sample_rate=16000, synthesize=lambda _: np.zeros(16000, dtype='float32'))
    with pytest.raises(StopIteration):
        echo._run_live_conversation(sample_rate=16000, engine=engine, synthesizer=synth,
                                    llm=None, system_prompt='', silence_ms=20, threshold=0.5,
                                    voice_url='ws://test')

    assert sent == [('final', 'Дом 18, корпус первый.'), ('playback_started', None),
                    ('playback_interrupted', None), ('final', 'Стоп, корпус второй.')]


def test_cough_with_empty_asr_keeps_the_pending_receipt(monkeypatch):
    from queue import Queue
    from threading import Event
    from cielink_asr.wait_cue import WaitCue

    incoming = Queue()
    reply_enqueued = Event()
    finals, playback, spoken = [], [], []
    receipt = 'Заявка оформлена. Номер заявки семь.'
    first_read = True

    def receive_reply(on_progress):
        nonlocal first_read
        if not first_read:
            reply_enqueued.set()  # The reader has already queued the previous reply.
        first_read = False
        reply = incoming.get(timeout=3)
        if reply is None:
            raise EOFError
        return 1, reply

    def send_final(text):
        finals.append(text)
        return 1

    backend = SimpleNamespace(greeting=None, send_final=send_final, receive_reply=receive_reply,
                              send=lambda event, **data: playback.append((event, data['reply_id'])),
                              close=lambda: incoming.put(None))
    monkeypatch.setattr(echo, '_VoiceBackend', lambda *a, **kw: backend)
    monkeypatch.setattr(WaitCue, 'load', lambda *_: WaitCue(np.ones(320)))

    def frames():
        yield from [1] * 5 + [0] * 5  # Valid final, still awaiting its reply.
        yield from [1] * 5  # Cough opens VAD before the reply arrives.
        incoming.put(('receipt-id', receipt, 'continue'))
        assert reply_enqueued.wait(3)
        yield from [0] * 15

    _mock_audio_input(monkeypatch, frames())
    transcripts = iter(['Да, номер верный.', ''])
    finished = []

    def new_session():
        result = SimpleNamespace(e2e_delta='', e2e_text=next(transcripts))
        def finish():
            finished.append(result.e2e_text)
            return result
        return SimpleNamespace(feed=lambda _: result, finish=finish)

    def synthesize(text):
        spoken.append(text)
        return np.ones(320, dtype='float32')

    with pytest.raises(StopIteration):
        echo._run_live_conversation(sample_rate=16000, engine=SimpleNamespace(new_session=new_session),
                                    synthesizer=SimpleNamespace(sample_rate=16000, synthesize=synthesize),
                                    llm=None, system_prompt='', silence_ms=80, threshold=.5, voice_url='ws://test')
    assert finished == ['Да, номер верный.', ''] and finals == ['Да, номер верный.']
    assert spoken == [receipt]
    assert playback == [('playback_started', 'receipt-id'), ('playback_ended', 'receipt-id')]


@pytest.mark.parametrize(('partial', 'internal_pause', 'expected_ms'), [
    ('Добрый день!', 0, 1200),
    ('Мой бюджет не больше', 0, 1800),
    ('Здравствуйте, я хочу…', 0, 1800),
    ('Здравствуйте.', 1000, 1300),
])
def test_live_endpoint_and_first_output_callback(monkeypatch, capsys, partial, internal_pause, expected_ms):
    speech = [1] * 16
    if internal_pause:
        speech += [0] * (internal_pause // 20) + [1] * 16
    clock = _mock_audio_input(monkeypatch, iter(speech + [0] * (expected_ms // 20 + 1)))
    finals = []
    def feed(_):
        # Before resumption the transcript does not yet indicate a complete turn.
        text = '' if internal_pause and clock.now < len(speech) * .02 - .01 else partial
        return SimpleNamespace(e2e_delta='', e2e_text=text)

    def final(text):
        finals.append((text, round(clock.now * 1000) - len(speech) * 20))
        clock.now += .250  # backend time, distinct from endpoint silence
        return 'reply-id', 'Ответ'

    backend = SimpleNamespace(greeting=None, final=final, send=lambda *a, **kw: None, close=lambda: None)
    monkeypatch.setattr(echo, '_VoiceBackend', lambda _: backend)
    session = SimpleNamespace(feed=feed, finish=lambda: SimpleNamespace(e2e_delta='', e2e_text=partial))
    with pytest.raises(StopIteration):
        echo._run_live_conversation(sample_rate=16000, engine=SimpleNamespace(new_session=lambda: session),
                                    synthesizer=SimpleNamespace(sample_rate=16000, synthesize=lambda _: np.ones(320)),
                                    llm=None, system_prompt='', silence_ms=1200, threshold=.5, voice_url='ws://test')
    assert finals == [(partial, expected_ms)]
    output = capsys.readouterr().out
    assert f'порог {expected_ms} мс, пауза {expected_ms} мс' in output
    assert f'первый выходной callback с PCM] {expected_ms + 250 + 20} мс' in output


@pytest.mark.parametrize('route_source', ['event', 'reply', None])
def test_backend_reports_only_supplied_route(capsys, route_source):
    event = {'type': 'reply_generated'}
    reply = {'type': 'reply', 'reply_id': 'id', 'text': 'Ответ'}
    if route_source:
        (event if route_source == 'event' else reply)['route'] = 'equipment'
    messages = iter([{'type': 'event', 'event': event}, reply])
    backend = echo._VoiceBackend.__new__(echo._VoiceBackend)
    backend._socket = SimpleNamespace(recv=lambda: echo.json.dumps(next(messages)), send=lambda _: None)
    backend._started_at = echo.time.monotonic()
    assert backend.final('Вопрос') == ('id', 'Ответ', 'continue')
    assert [s for s in capsys.readouterr().out.splitlines() if '[route]' in s] == (
        ['[route] equipment'] if route_source else []
    )

def test_echo_filter_keeps_the_caller_while_removing_delayed_playback():
    rng = np.random.default_rng(31)
    speaker = rng.normal(0, .1, 960).astype("float32")
    silence = np.zeros(320, dtype="float32")
    echo_filter = echo._PlaybackEchoFilter(np)
    echo_filter.remove(silence, speaker[:320], .012)
    echo_filter.remove(silence, speaker[320:640], .012)
    delayed = speaker[171:491] * .5
    clean = echo_filter.remove(delayed, speaker[640:], .012)
    assert np.max(np.abs(clean)) < 1e-6

    caller = rng.normal(0, .03, 320).astype("float32")
    residual = echo_filter.remove(delayed + caller, silence, .012)
    assert np.max(np.abs(residual - caller)) < .015


def test_stream_resampling_keeps_the_clock_across_chunk_boundaries():
    pcm = np.linspace(-.5, .5, 3000, dtype="float32")
    whole = np.concatenate(list(echo._stream_resample([pcm], 24000, 44100)))
    split = np.concatenate(list(echo._stream_resample(np.array_split(pcm, 13), 24000, 44100)))
    np.testing.assert_allclose(whole, split, atol=1e-6)


def test_interrupted_stream_cannot_append_audio_to_a_new_turn():
    playback = _InterruptiblePlayback(np)
    old = playback.start_stream(None)
    playback.interrupt()
    new = playback.start_stream(None)
    out = np.empty((4, 1), dtype="float32")
    playback.append_stream(old, np.ones(4, dtype="float32"), 4)
    playback.finish_stream(old, failed=True)
    playback.render(out, 4)
    assert not out.any() and playback.speaking.is_set()
    playback.append_stream(new, np.full(4, .5, dtype="float32"), 4)
    playback.render(out, 4)
    assert np.all(out == .5)

def test_stream_buffers_after_a_gap_and_does_not_report_truncated_reply_delivered():
    playback = _InterruptiblePlayback(np)
    token = playback.start_stream(None, rebuffer_frames=2)
    output = np.empty((4, 1), dtype="float32")
    playback.append_stream(token, np.ones(4, dtype="float32"), 4)
    playback.render(output, 4)
    assert playback.events.get_nowait()[0] == "started"
    playback.render(output, 4)
    assert playback.events.get_nowait()[0] == "buffering"
    playback.append_stream(token, np.ones(4, dtype="float32"), 4)
    playback.render(output, 4)
    assert not output.any()
    playback.finish_stream(token, failed=True)
    playback.render(output, 4)
    assert output.all()
    playback.render(output, 4)
    assert playback.events.get_nowait()[0] == "interrupted"

def test_greeting_prefix_does_not_submit_before_quiet_followup(monkeypatch):
    frames = iter([.8] * 16 + [0] * 45 + [.4] * 4 + [.8] * 16 + [0] * 70)
    clock = _mock_audio_input(monkeypatch, frames)
    spoken = []

    def feed(_):
        text = 'Здравствуйте!' if clock.now < 1.5 else 'Здравствуйте, хотел бы подключить интернет.'
        return SimpleNamespace(e2e_delta='', e2e_text=text)

    session = SimpleNamespace(feed=feed, finish=lambda: feed(None))
    def final(text):
        spoken.append(text)
        return 'reply', 'По какому адресу?'
    backend = SimpleNamespace(greeting=None, final=final, send=lambda *a, **kw: None, close=lambda: None)
    monkeypatch.setattr(echo, '_VoiceBackend', lambda _: backend)
    with pytest.raises(StopIteration):
        echo._run_live_conversation(
            sample_rate=16000, engine=SimpleNamespace(new_session=lambda: session),
            synthesizer=SimpleNamespace(sample_rate=16000, synthesize=lambda _: np.zeros(320)),
            llm=None, system_prompt='', silence_ms=1200, threshold=.5, voice_url='ws://test',
        )
    assert spoken == ['Здравствуйте, хотел бы подключить интернет.']


@pytest.mark.parametrize(('flags', 'expected'), [([], 'eleven-v4-turbo'), (['--tts-engine', 'eleven-flash-v2.5'], 'eleven-flash-v2.5')])
def test_live_backend_uses_selected_voice_without_starting_a_client_llm(monkeypatch, flags, expected):
    import sys
    from cielink_asr import streaming, tts

    selected = []
    session = SimpleNamespace(feed=lambda chunk: None, finish=lambda: None)
    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(query_devices=lambda **_: {'default_samplerate': 16000}))
    monkeypatch.setattr(streaming, 'GigaAMEngine', lambda **_: SimpleNamespace(new_session=lambda: session))
    monkeypatch.setattr(tts, 'ElevenTurboTTS', lambda **kw: SimpleNamespace(
        speaker='test', model=kw['model'], close=lambda: None))
    monkeypatch.setattr(echo, '_run_live_conversation', lambda **kw: selected.append(
        (kw['tts_engine'], kw['synthesizer'].model, kw['llm'])))
    monkeypatch.setattr(sys, 'argv', ['cielink-echo', '--live', '--no-tts-fallback', *flags])
    monkeypatch.setenv('CIELINK_LLM_PROVIDER', 'polza')
    assert echo.main() == 0
    assert selected == [(expected, expected, None)]
