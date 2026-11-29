"""Microphone test: GigaAM recognition followed by local speech synthesis."""

from __future__ import annotations

import argparse
import json
import queue
import re
import sys
import time
from collections import deque
from urllib.parse import urlsplit
from decimal import Decimal
from threading import Event, Lock, Thread
from typing import Any


_UNFINISHED_TURN = re.compile(
    r'\b(?:и|или|но|если|чтобы|потому что|по адресу|улица|дом|корпус|строение|литера|дробь|'
    r'до|не дороже|не больше|максимум|у меня|я хочу)\s*[,.…!?]*$',
    re.IGNORECASE,
)
_UNFINISHED_CONNECT = re.compile(
    r'\b(?:хотел[аи]? бы|хочу|мне надо|мне нужно|можно ли|подключить|провести)\s*[,.…!?]*$', re.I
)
_SERVICE_WORD = re.compile(r'\b(?:интернет\w*|wi[ -]?fi|вай[ -]?фай)\b', re.I)
_SHORT_COMPLETE_TURN = {
    'спасибо', 'до свидания', 'сколько в месяц',
    'давайте подберем', 'давайте подберём', 'ну давайте подберем', 'ну давайте подберём',
    'да', 'да да', 'да верно', 'да правильно', 'да готов', 'да готова', 'да давайте',
    'да оформляйте', 'да подключайте', 'да проверьте адрес', 'не оформляйте',
}
_COMPLETE_EQUIPMENT_QUESTION = re.compile(r'^(?:а\s+)?(?:сколько стоит роутер|цена роутера|цену роутера)$')
_SPOKEN_NUMBER = re.compile(r'(?<!\w)\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?(?!\w)')


def _configure_console() -> None:
    """Keep Russian diagnostics printable in legacy Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _spoken_numbers(text: str) -> str:
    if not _SPOKEN_NUMBER.search(text):
        return text
    from num2words import num2words

    def words(match):
        value = Decimal(''.join(match[0].split()).replace(',', '.'))
        prefix = text[:match.start()]
        case = 'n'
        if re.search(r'\b(?:до|в течение|около|не больше|не меньше)\s+$', prefix, re.I):
            case = 'g'
        elif re.search(r'\b(?:внести|заплатить|за)\s+$', prefix, re.I):
            case = 'a'
        return num2words(value, lang='ru', case=case)

    return _SPOKEN_NUMBER.sub(words, text)


def _turn_pause_ms(text: str, base_ms: int, previous_pause_ms: int, speech_ms: int = 0) -> int:
    if _UNFINISHED_TURN.search(text) or (_UNFINISHED_CONNECT.search(text) and not _SERVICE_WORD.search(text)):
        return max(base_ms + 600, previous_pause_ms + 300)
    normalized = ' '.join(re.sub(r'[,.!?…–—-]+', ' ', text.casefold()).split())
    if ((normalized in _SHORT_COMPLETE_TURN or _COMPLETE_EQUIPMENT_QUESTION.fullmatch(normalized))
            and previous_pause_ms < base_ms // 2 and speech_ms <= base_ms):
        return min(base_ms, max(650, base_ms * 2 // 3))
    if not previous_pause_ms:
        return base_ms
    # A pause followed by more speech is evidence of this caller's pace.
    return max(base_ms, min(base_ms + 800, previous_pause_ms + 300))


class _InterruptiblePlayback:
    def __init__(self, np: Any) -> None:
        self._np = np
        self._frames: queue.Queue[Any] = queue.Queue()
        self._pending = np.empty(0, dtype="float32")
        self._lock = Lock()
        self.speaking = Event()
        self.events: queue.Queue[tuple[str, int | None]] = queue.Queue()
        self._speech_end_at: float | None = None
        self._started_notified = False
        self._awaiting_audio = False
        self._stream_cancel = Event()
        self._rebuffer_frames = 0
        self._rebuffering = False
        self._stream_failed = False

    def _enqueue(self, audio: Any, frame_samples: int) -> None:
        for start in range(0, len(audio), frame_samples):
            frame = audio[start : start + frame_samples]
            if len(frame) < frame_samples:
                frame = self._np.pad(frame, (0, frame_samples - len(frame)))
            self._frames.put(frame)

    def play(self, audio: Any, frame_samples: int, *, more: bool = False,
             speech_end_at: float | None = None) -> None:
        with self._lock:
            self._speech_end_at = speech_end_at
            self._enqueue(audio, frame_samples)
            self._started_notified = False
            self._awaiting_audio = more
            self._rebuffer_frames = 0
            self._rebuffering = self._stream_failed = False
            self.speaking.set()

    def append_last(self, audio: Any, frame_samples: int) -> None:
        with self._lock:
            self._enqueue(audio, frame_samples)
            self._awaiting_audio = False

    def start_stream(self, speech_end_at: float | None, *, rebuffer_frames: int = 0) -> Event:
        with self._lock:
            self._stream_cancel = Event()
            self._speech_end_at = speech_end_at
            self._started_notified = False
            self._awaiting_audio = True
            self._rebuffer_frames = rebuffer_frames
            self._rebuffering = self._stream_failed = False
            self.speaking.set()
            return self._stream_cancel

    def append_stream(self, token: Event, audio: Any, frame_samples: int) -> None:
        with self._lock:
            if token is self._stream_cancel and not token.is_set():
                self._enqueue(audio, frame_samples)

    def finish_stream(self, token: Event, *, failed: bool = False) -> None:
        with self._lock:
            if token is not self._stream_cancel or token.is_set():
                return
            self._awaiting_audio = False
            self._stream_failed = failed

    def interrupt(self) -> None:
        with self._lock:
            self._stream_cancel.set()
            was_speaking = self.speaking.is_set()
            with self._frames.mutex:
                self._frames.queue.clear()
            self._pending = self._np.empty(0, dtype="float32")
            self._awaiting_audio = False
            self._rebuffering = self._stream_failed = False
            self.speaking.clear()
            if was_speaking:
                self.events.put_nowait(("interrupted", None))

    def render(self, outdata: Any, frames: int) -> bool:
        if not self._lock.acquire(blocking=False):
            outdata[:, 0] = 0
            return False
        try:
            if self._rebuffering:
                if self._awaiting_audio and self._frames.qsize() < self._rebuffer_frames:
                    outdata[:, 0] = 0
                    return False
                self._rebuffering = False
            written = 0
            while written < frames:
                if not len(self._pending):
                    try:
                        self._pending = self._frames.get_nowait()
                    except queue.Empty:
                        break
                count = min(frames - written, len(self._pending))
                outdata[written : written + count, 0] = self._pending[:count]
                self._pending = self._pending[count:]
                written += count
            if written and not self._started_notified:
                self._started_notified = True
                latency_ms = (round((time.monotonic() - self._speech_end_at) * 1000)
                              if self._speech_end_at is not None else None)
                self.events.put_nowait(("started", latency_ms))
            if written < frames:
                outdata[written:, 0] = 0
                if self._frames.empty() and self.speaking.is_set():
                    if self._awaiting_audio:
                        if self._started_notified and self._rebuffer_frames:
                            self._rebuffering = True
                            self.events.put_nowait(("buffering", None))
                    else:
                        self.speaking.clear()
                        if self._stream_failed:
                            self.events.put_nowait(("interrupted", None))
                        elif self._started_notified:
                            self.events.put_nowait(("ended", None))
            return bool(written)
        finally:
            self._lock.release()


class _VoiceBackend:
    """Synchronous client for the training stand's consultation WebSocket."""

    def __init__(self, url: str, *, review_rate: int | None = None, tts_engine: str | None = None,
                 wait_cue: bool = False) -> None:
        _configure_console()
        from websockets.sync.client import connect

        self.capture = None
        self._last_final_offset = -1
        headers = {'X-Cielink-Wait-Cue': '1'} if wait_cue else {}
        if review_rate is not None:
            from socket import create_connection
            from .review_capture import ReviewCapture, local_target
            # Supplying our own numeric loopback socket forbids WebSocket redirects.
            sock = create_connection(local_target(url), timeout=10)
            try:
                headers['X-Cielink-Record-Review'] = '1'
                if tts_engine:
                    headers['X-Cielink-TTS'] = tts_engine
                self._connection = connect(url, sock=sock, open_timeout=10, proxy=None,
                                           additional_headers=headers)
                self._socket = self._connection.__enter__()
            except BaseException:
                sock.close()
                raise
        else:
            local = urlsplit(url).hostname in {'127.0.0.1', 'localhost', '::1'}
            self._connection = connect(url, open_timeout=10, proxy=None if local else True,
                                       **({'additional_headers': headers} if headers else {}))
            self._socket = self._connection.__enter__()
        self._started_at = time.monotonic()
        try:
            ready = json.loads(self._socket.recv(timeout=10))
            if review_rate is not None:
                self.capture = ReviewCapture(url, ready, review_rate)
        except BaseException:
            self.close()
            raise
        self.greeting = ready.get('greeting')
        if ready.get('type') == 'ready':
            print(f"[Сессия] {ready.get('session_id')}")

    def offset_ms(self) -> int:
        return round((time.monotonic() - self._started_at) * 1000)

    def send(self, event_type: str, **fields: Any) -> None:
        message = {"type": event_type, "offset_ms": self.offset_ms(), **fields}
        self._socket.send(json.dumps(message, ensure_ascii=False))

    def send_final(self, text: str) -> int:
        offset = max(self.offset_ms(), getattr(self, '_last_final_offset', -1) + 1)
        self._last_final_offset = offset
        print(f'[Запрос /ws/voice] {text}')
        self.send('final', text=text, offset_ms=offset)
        return offset

    def final(self, text: str) -> tuple[str, str, str]:
        self.send_final(text)
        return self.receive_reply()[1]

    def receive_reply(self, on_progress=None):
        route = None
        while True:
            message = json.loads(self._socket.recv())
            if message.get('type') == 'lookup_pending' and on_progress:
                on_progress(message.get('input_offset_ms'))
            if message.get('type') == 'event' and message['event'].get('type') == 'reply_generated':
                event = message['event']
                route = event.get('route')
                for key, label in (('address', 'Поиск адреса'), ('coverage', 'Покрытие'),
                                   ('quote', 'Расчёт тарифа'), ('equipment', 'Справочник оборудования')):
                    lookup = event.get('lookups', {}).get(key)
                    if lookup is not None:
                        print(f'[{label}] {json.dumps(lookup, ensure_ascii=False)}')
                if operation := event.get('operation'):
                    print(f'[CRM] {json.dumps(operation, ensure_ascii=False)}')
            if message.get("type") == "reply":
                if route := message.get('route') or route:
                    print(f'[route] {route}')
                offset = message.get('input_offset_ms', self._last_final_offset)
                print(f'[Ответ сервера] {self.offset_ms() - offset} мс')
                return offset, (message["reply_id"], message["text"], message.get("action", "continue"))
            if message.get("type") == "error":
                raise RuntimeError(message.get("message", "voice backend error"))

    def close(self) -> None:
        self._connection.__exit__(None, None, None)


def _record_utterance(sample_rate: int) -> Any:
    import numpy as np
    import sounddevice as sd

    blocks = []
    callback_errors = []

    def capture(indata, frames, time_info, status):
        if status:
            callback_errors.append(str(status))
        blocks.append(indata[:, 0].copy())

    with sd.InputStream(
        samplerate=sample_rate,
        channels=1,
        dtype="float32",
        blocksize=5120,
        callback=capture,
    ):
        input("Recording. Press Enter to stop. ")

    if callback_errors:
        print("Microphone warning: " + "; ".join(callback_errors), file=sys.stderr)
    if not blocks:
        raise RuntimeError("No audio was captured from the microphone")
    return np.concatenate(blocks)


def _resample(audio: Any, source_rate: int, target_rate: int) -> Any:
    if source_rate == target_rate:
        return audio
    from math import gcd

    from scipy.signal import resample_poly

    common = gcd(source_rate, target_rate)
    return resample_poly(audio, target_rate // common, source_rate // common).astype(
        "float32"
    )


class _PlaybackEchoFilter:
    """Reduce the part of the microphone frame correlated with recent speaker output."""

    def __init__(self, np: Any) -> None:
        self._np = np
        self._reference = deque(maxlen=13)  # Current output plus 240 ms for device delay.
        from scipy.signal import correlate

        self._correlate = correlate

    def remove(self, mic: Any, output: Any, threshold: float) -> Any:
        self._reference.append(output)
        np = self._np
        mic_power = float(np.dot(mic, mic))
        if mic_power < threshold ** 2 * len(mic) or mic_power < 1e-8:
            return mic
        if not any(np.any(frame) for frame in self._reference):
            return mic
        reference = np.concatenate(tuple(self._reference))
        cross = self._correlate(reference, mic, mode="valid", method="fft")
        energy = np.concatenate(([0.0], np.cumsum(reference ** 2, dtype="float64")))
        ref_power = energy[len(mic):] - energy[:-len(mic)]
        match = cross ** 2 / np.maximum(ref_power * mic_power, 1e-12)
        start = int(np.argmax(match))
        if match[start] < 0.24 or ref_power[start] < 1e-8:
            return mic
        echo = reference[start:start + len(mic)] * (cross[start] / ref_power[start])
        return (mic - echo).astype("float32", copy=False)


def _stream_resample(chunks: Any, source_rate: int, target_rate: int):
    """Resample on a continuous clock, carrying a boundary sample across chunks."""
    import numpy as np

    if source_rate == target_rate:
        yield from chunks
        return
    source_count = 0
    output_count = 0
    previous = None
    ratio = source_rate / target_rate
    for chunk in chunks:
        start = source_count
        source_count += len(chunk)
        if previous is not None:
            chunk = np.concatenate((previous, chunk))
            start -= 1
        end = (source_count - 1) * target_rate // source_rate + 1
        positions = np.arange(output_count, end) * ratio - start
        audio = np.interp(positions, np.arange(len(chunk)), chunk).astype("float32")
        previous = chunk[-1:]
        output_count = end
        if len(audio):
            yield audio


def _resolve_voice_url(
    voice_url: str | None, *, standalone: bool, env: dict[str, str] | None = None
) -> str | None:
    if voice_url:
        return voice_url
    if standalone:
        return None
    import os

    settings = os.environ if env is None else env
    return settings.get("CIELINK_VOICE_URL", "ws://127.0.0.1:8000/ws/voice")


def _run_live_conversation(
    *,
    sample_rate: int,
    engine: Any,
    synthesizer: Any,
    llm: Any,
    system_prompt: str,
    silence_ms: int,
    threshold: float,
    voice_url: str | None = None,
    record_review: bool = False,
    fallback_tts: Any = None,
    tts_engine: str | None = None,
) -> None:
    import numpy as np
    import sounddevice as sd
    import torch

    frame_ms = 20
    frame_samples = round(sample_rate * frame_ms / 1000)
    samples_per_asr_chunk = round(sample_rate * 0.32)
    input_frames: queue.Queue[Any] = queue.Queue(maxsize=256)
    dropped_input = Event()
    playback = _InterruptiblePlayback(np)
    echo_filter = _PlaybackEchoFilter(np)
    streaming_tts = hasattr(synthesizer, "stream")
    from .wait_cue import PendingVoiceReply, WaitCue
    cue = WaitCue.load(synthesizer, sample_rate) if voice_url else None
    cue_header = {'wait_cue': True} if cue else {}
    barge_in_frames = 4 if streaming_tts else 6
    if record_review:
        backend = _VoiceBackend(voice_url, review_rate=sample_rate, **cue_header,
                                **({'tts_engine': tts_engine} if tts_engine else {}))
        capture = backend.capture
    else:
        backend = _VoiceBackend(voice_url, **cue_header) if voice_url else None
        capture = None
    remote_turn = PendingVoiceReply(backend, cue) if backend and cue else None
    active_reply_id: str | None = None
    hangup_after_reply = False
    history: list[dict[str, str]] = []
    consultation = None
    if not backend:
        from .addresses import AddressCatalog, AddressCatalogError
        from .consultation import Consultation
        from .tariffs import TariffCatalog, TariffCatalogError

        try:
            consultation = Consultation.start(AddressCatalog.load())
            print("SkyNet address catalog: loaded")
        except AddressCatalogError as exc:
            print(f"SkyNet address catalog unavailable: {exc}", file=sys.stderr)
        try:
            tariff_catalog = TariffCatalog.load()
            if consultation:
                consultation.tariff_catalog = tariff_catalog
            print(f"SkyNet tariff catalog: loaded {len(tariff_catalog.tariffs)} offers")
        except TariffCatalogError as exc:
            print(f"SkyNet tariff catalog unavailable: {exc}", file=sys.stderr)

    audio_warnings = deque(maxlen=1)

    def audio_callback(indata, outdata, frames, time_info, status):
        offset = backend.offset_ms() if capture and capture.offsets is None else 0
        if status:
            audio_warnings.append(status)
        main_audio = playback.render(outdata, frames)
        if cue and cue.playing:
            if main_audio:
                cue.stop()  # The substantive reply always gets the first available device frame.
            else:
                cue.render(outdata)
        try:
            input_frames.put_nowait((time.monotonic(), indata[:, 0].copy(), outdata[:, 0].copy()))
        except queue.Full:
            dropped_input.set()

        if capture:
            capture.append(indata[:, 0], outdata[:, 0], time_info, offset, status)

    def synthesize(text: str, voice: Any = synthesizer):
        speech = voice.synthesize(text)
        if isinstance(speech, torch.Tensor):
            speech = speech.detach().cpu().numpy()
        audio = np.asarray(speech, dtype="float32").reshape(-1)
        return _resample(audio, voice.sample_rate, sample_rate)

    def queue_speech(text: str, speech_end_at: float | None = None) -> None:
        started = time.monotonic()
        spoken = _spoken_numbers(text)
        if backend and spoken != text:
            print(f'[Текст озвучки] {spoken}')
        if streaming_tts:
            cancel = playback.start_stream(speech_end_at, rebuffer_frames=7)

            def download() -> None:
                buffered = False
                failed = False
                try:
                    stream = synthesizer.stream(spoken, cancel)
                    pending = np.empty(0, dtype="float32")
                    for chunk in _stream_resample(stream, synthesizer.sample_rate, sample_rate):
                        if cancel.is_set():
                            return
                        pending = np.concatenate((pending, chunk))
                        ready = len(pending) // frame_samples * frame_samples
                        minimum = frame_samples if buffered else 4 * frame_samples
                        if ready < minimum:
                            continue
                        playback.append_stream(cancel, pending[:ready], frame_samples)
                        pending = pending[ready:]
                        if not buffered:
                            print(f'[Первый буфер ElevenLabs PCM] {round((time.monotonic() - started) * 1000)} мс')
                            buffered = True
                    if cancel.is_set():
                        return
                    if len(pending):
                        playback.append_stream(cancel, pending, frame_samples)
                        if not buffered:
                            print(f'[Первый буфер ElevenLabs PCM] {round((time.monotonic() - started) * 1000)} мс')
                        buffered = True
                    if not buffered:
                        raise RuntimeError("пустой поток аудио")
                except Exception as exc:
                    if cancel.is_set():
                        return
                    print(f'[ElevenLabs] {exc}', file=sys.stderr)
                    failed = True
                    if not buffered and fallback_tts:
                        try:
                            audio = synthesize(spoken, fallback_tts)
                            playback.append_stream(cancel, audio, frame_samples)
                            failed = not len(audio)
                            if not failed and not cancel.is_set():
                                print('[Озвучка] Резервный голос Silero.')
                        except Exception as fallback_error:
                            print(f'[Silero] {fallback_error}', file=sys.stderr)
                finally:
                    playback.finish_stream(cancel, failed=failed)

            Thread(target=download, daemon=True, name="eleven-tts").start()
            return
        parts = re.split(r'(?<=[.!?])\s+', spoken, maxsplit=2) if len(spoken) >= 180 else [spoken]
        if len(parts) == 3:
            playback.play(synthesize(' '.join(parts[:2])), frame_samples, more=True,
                          speech_end_at=speech_end_at)
            if backend:
                print(f'[Подготовка первого фрагмента PCM] {round((time.monotonic() - started) * 1000)} мс')
            try:
                playback.append_last(synthesize(parts[2]), frame_samples)
            except BaseException:
                playback.interrupt()
                raise
        else:
            playback.play(synthesize(spoken), frame_samples, speech_end_at=speech_end_at)
        if backend:
            print(f'[Подготовка звука] {round((time.monotonic() - started) * 1000)} мс')

    if capture:
        print('Review recording enabled: microphone and rendered output. Press Ctrl+C once to save.')
    print("Live conversation. Speak to interrupt. Press Ctrl+C to quit.")
    try:
        with sd.Stream(
            samplerate=sample_rate,
            channels=(1, 1),
            dtype="float32",
            blocksize=frame_samples,
            callback=audio_callback,
        ):
            if backend and backend.greeting:
                print(f'Assistant: {backend.greeting}')
                queue_speech(backend.greeting)
            session = None
            pending_audio = np.empty(0, dtype="float32")
            active = False
            first_speech_at = 0.0
            silence_frames = 0
            previous_pause_ms = 0
            onset_frames: list[Any] = []
            partial_text = ''

            while True:
                captured_at, frame, output = input_frames.get()
                if dropped_input.is_set():
                    dropped_input.clear()
                    while True:
                        try:
                            input_frames.get_nowait()
                        except queue.Empty:
                            break
                    session = None
                    pending_audio = np.empty(0, dtype="float32")
                    active = False
                    silence_frames = 0
                    previous_pause_ms = 0
                    onset_frames.clear()
                    partial_text = ""
                    print(
                        "\n[Микрофон] Очередь аудио переполнилась. "
                        "Неполная реплика отброшена, продолжаю слушать."
                    )
                    continue
                # Keep quiet syllables at the end of a phrase. Starting a turn
                # still requires the normal threshold, including during playback.
                current_threshold = threshold * .72 if active and silence_frames < 10 else threshold
                frame = echo_filter.remove(frame, output, current_threshold)
                if audio_warnings:
                    print(f'Audio warning: {audio_warnings.popleft()}', file=sys.stderr)
                while True:
                    try:
                        event, latency_ms = playback.events.get_nowait()
                    except queue.Empty:
                        break
                    if event == "buffering":
                        print('[Озвучка] Буфер опустел, ждём следующие аудиоданные.')
                        continue
                    if latency_ms is not None:
                        print(f'[Последний речевой кадр VAD → первый выходной callback с PCM] '
                              f'{latency_ms} мс')
                    if backend and active_reply_id:
                        fields = {'latency_ms': latency_ms} if event == 'started' and latency_ms is not None else {}
                        backend.send(f"playback_{event}", reply_id=active_reply_id, **fields)
                        if event in ("ended", "interrupted"):
                            active_reply_id = None
                    if event == "interrupted":
                        hangup_after_reply = False
                    if event == "ended" and hangup_after_reply:
                        return
                is_speech = float(np.sqrt(np.mean(np.square(frame)))) >= current_threshold

                if not active:
                    if remote_turn and not is_speech and not onset_frames and (ready := remote_turn.poll()):
                        (active_reply_id, reply, action), speech_end = ready
                        hangup_after_reply = action == 'hangup'
                        print(f'Assistant: {reply}')
                        queue_speech(reply, speech_end)
                    if not is_speech:
                        onset_frames.clear()
                        continue
                    onset_frames.append(frame)
                    playing = playback.speaking.is_set() or (cue is not None and cue.playing)
                    if len(onset_frames) < (barge_in_frames if playing else 3):
                        continue
                    if cue:
                        # A cough can open VAD and produce no transcript. Mute the cue
                        # immediately, but only a new final may supersede a pending reply.
                        cue.stop()
                    if playing:
                        playback.interrupt()
                        hangup_after_reply = False
                        print("\nInterrupted.")
                    active = True
                    first_speech_at = captured_at - (len(onset_frames) - 1) * frame_ms / 1000
                    session = engine.new_session()
                    silence_frames = 0
                    previous_pause_ms = 0
                    partial_text = ''
                    print("You: ", end="", flush=True)

                if onset_frames:
                    pending_audio = np.concatenate((pending_audio, *onset_frames))
                    onset_frames.clear()
                else:
                    pending_audio = np.concatenate((pending_audio, frame))

                while len(pending_audio) >= samples_per_asr_chunk:
                    chunk = pending_audio[:samples_per_asr_chunk]
                    pending_audio = pending_audio[samples_per_asr_chunk:]
                    update = session.feed(torch.from_numpy(_resample(chunk, sample_rate, 16_000)))
                    partial_text = update.e2e_text.strip()
                    if update.e2e_delta:
                        print(update.e2e_delta, end="", flush=True)

                if is_speech:
                    last_speech_at = captured_at
                    previous_pause_ms = max(previous_pause_ms, silence_frames * frame_ms)
                    silence_frames = 0
                    continue
                silence_frames += 1
                speech_ms = round((last_speech_at - first_speech_at) * 1000) + frame_ms
                pause_ms = _turn_pause_ms(partial_text, silence_ms, previous_pause_ms, speech_ms)
                if silence_frames * frame_ms < pause_ms:
                    continue

                asr_started = time.monotonic()
                if len(pending_audio):
                    tail = session.feed(torch.from_numpy(_resample(pending_audio, sample_rate, 16_000)))
                    if tail.e2e_delta:
                        print(tail.e2e_delta, end="", flush=True)
                    pending_audio = np.empty(0, dtype="float32")
                final = session.finish()
                if final.e2e_delta:
                    print(final.e2e_delta, end="", flush=True)
                transcript = final.e2e_text.strip()
                active = False
                session = None
                print()
                if not any(char.isalnum() for char in transcript):
                    continue

                print(f'[Конец реплики] порог {pause_ms} мс, пауза {silence_frames * frame_ms} мс, '
                      f'завершение ASR {round((time.monotonic() - asr_started) * 1000)} мс')
                if backend:
                    if remote_turn:
                        remote_turn.submit(transcript, last_speech_at)
                        continue
                    backend_result = backend.final(transcript)
                    if len(backend_result) == 2:
                        active_reply_id, reply = backend_result
                        action = "continue"
                    else:
                        active_reply_id, reply, action = backend_result
                    hangup_after_reply = action == "hangup"
                else:
                    hangup_after_reply = False
                    reply = transcript
                    llm_answered = False
                    if consultation:
                        turn = consultation.process(transcript)
                        reply = turn.reply
                        llm_answered = bool(turn.reply)
                    if llm and not llm_answered and (
                        not consultation or not consultation.connection_requested
                    ):
                        try:
                            reply_system_prompt = system_prompt
                            if consultation and consultation.address:
                                reply_system_prompt += (
                                    " Текущее состояние CIELINK: "
                                    + consultation.context_text()
                                    + " Не повторяй уже найденный адрес без необходимости. "
                                    + "Не выдумывай условия или статус."
                                )
                            reply = llm.respond(
                                transcript,
                                system_prompt=reply_system_prompt,
                                history=history,
                            )
                        except LLMError:
                            reply = "Не удалось получить ответ сейчас. Повторите, пожалуйста, ещё раз."
                    history.extend(
                        [
                            {"role": "user", "content": transcript},
                            {"role": "assistant", "content": reply},
                        ]
                    )
                    del history[:-12]
                if llm or backend:
                    print(f"Assistant: {reply}")
                queue_speech(reply, last_speech_at)
    finally:
        if remote_turn:
            remote_turn.close()
        playback.interrupt()
        try:
            if capture:
                capture.upload()
                if capture.count:
                    note = f' (partial: {capture.stopped})' if capture.stopped else ''
                    print(f'Review: registered two tracks, {capture.count/sample_rate:.1f} s{note}.')
        finally:
            if backend:
                backend.close()


def main() -> int:
    _configure_console()
    from .env import load_project_env

    load_project_env()
    parser = argparse.ArgumentParser(
        description="Speak into the microphone, then hear GigaAM + local TTS output"
    )
    parser.add_argument("--context-ms", type=int, choices=(160, 320, 640), default=320)
    parser.add_argument("--device", help="Torch device, such as cpu or cuda")
    parser.add_argument(
        "--tts-engine", choices=("omnivoice", "qwen", "kokoro", "silero", "eleven-v4-turbo", "eleven-flash-v2.5"),
        help="speech synthesis engine (default: ElevenLabs v4 Turbo for the live stand, OmniVoice otherwise)",
    )
    parser.add_argument("--speaker", help="Kokoro, Silero or Qwen speaker name, or ElevenLabs voice ID")
    parser.add_argument(
        "--tts-speed", type=float, default=1.0,
        help="OmniVoice speaking speed, for example 0.9 or 1.1",
    )
    parser.add_argument(
        "--tts-style",
        help="OmniVoice tags, for example 'male, russian accent, moderate pitch',",
    )
    parser.add_argument(
        "--live", action="store_true", help="listen continuously and detect pauses"
    )
    parser.add_argument(
        "--silence-ms", type=int, default=1200, help="base pause before completing a live utterance"
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.012,
        help="live voice activity RMS threshold",
    )
    parser.add_argument(
        "--voice-url",
        default=None,
        help="training stand WebSocket URL (default: CIELINK_VOICE_URL or localhost:8000)",
    )
    parser.add_argument(
        "--standalone",
        action="store_true",
        help="answer with the CLI LLM instead of the consultation backend",
    )
    parser.add_argument('--record-review', action='store_true',
                        help='save microphone and rendered speaker tracks on an opted-in loopback voice backend')
    parser.add_argument('--no-tts-fallback', action='store_true',
                        help='keep the selected TTS provider for comparable live tests')
    args = parser.parse_args()
    if args.tts_engine is None:
        args.tts_engine = "eleven-v4-turbo" if args.live and not args.standalone else "omnivoice"
    if args.record_review and (not args.live or args.standalone):
        parser.error('--record-review requires --live without --standalone')
    if args.silence_ms <= 0:
        parser.error("--silence-ms must be positive")
    if args.threshold <= 0:
        parser.error("--threshold must be positive")
    if args.tts_speed <= 0:
        parser.error("--tts-speed must be positive")
    args.voice_url = _resolve_voice_url(
        args.voice_url, standalone=args.standalone or not args.live
    )

    try:
        import numpy as np
        import sounddevice as sd
        import torch

        from .streaming import GigaAMEngine
        from .tts import ElevenTurboTTS, KokoroTTS, OmniVoiceTTS, Qwen3TTSTTS, SileroTTS
        from .llm import (
            CONNECTION_ASSISTANT_SYSTEM_PROMPT,
            ChatClient,
            LLMError,
            VOICE_TEST_SYSTEM_PROMPT,
        )
    except ImportError as exc:
        print(
            "Install dependencies with `pip install -e '.[asr,voice-test]'`.",
            file=sys.stderr,
        )
        print(str(exc), file=sys.stderr)
        return 2

    fallback_tts = None
    if args.tts_engine.startswith("eleven-"):
        try:
            synthesizer = ElevenTurboTTS(speaker=args.speaker, model=args.tts_engine)
        except ValueError as exc:
            parser.error(str(exc))
        if args.live and not args.no_tts_fallback:
            try:
                fallback_tts = SileroTTS.from_cache()
            except Exception as exc:
                print(f"Silero fallback unavailable: {exc}", file=sys.stderr)

    input_device = sd.query_devices(kind="input")
    source_rate = int(input_device["default_samplerate"])
    target_rate = 16_000
    # Reserve GPU memory for Qwen speech synthesis when both models run together.
    asr_device = "cpu" if args.tts_engine == "qwen" else args.device
    if args.tts_engine == "qwen":
        torch.set_num_threads(min(6, torch.get_num_threads()))
    engine = GigaAMEngine(future_context_ms=args.context_ms, device=asr_device)
    if args.live:
        warmup_started = time.monotonic()
        warmup = engine.new_session()
        warmup.feed(torch.zeros(target_rate, dtype=torch.float32))
        warmup.finish()
        del warmup
        print(f'[Прогрев ASR] {round((time.monotonic() - warmup_started) * 1000)} мс')
    if args.tts_engine == "omnivoice":
        synthesizer = OmniVoiceTTS(
            device=args.device or "cuda",
            speed=args.tts_speed,
            style_instruction=args.tts_style,
        )
    elif args.tts_engine == "qwen":
        synthesizer = Qwen3TTSTTS(
            device=args.device or "cuda",
            speaker=args.speaker or "Uncle_Fu",
            speed=args.tts_speed,
            style_instruction=args.tts_style,
        )
    elif args.tts_engine == "kokoro":
        synthesizer = KokoroTTS(speaker=args.speaker or "sveta")
    elif args.tts_engine == "silero":
        speaker = args.speaker or "baya"
        synthesizer = SileroTTS.from_cache(speaker=speaker) or SileroTTS(speaker=speaker)
    try:
        llm = None if args.voice_url else ChatClient.from_env()
    except ValueError as exc:
        print(f"LLM configuration error: {exc}", file=sys.stderr)
        return 2
    print(f"Microphone rate: {source_rate} Hz. ASR rate: {target_rate} Hz.")
    print(f"TTS: {args.tts_engine} / {synthesizer.speaker}")
    if args.voice_url:
        print(f"Consultation backend: {args.voice_url}")
        print("LLM: consultation backend (configured by the API server)")
    else:
        print(f"LLM: {llm.provider} / {llm.model}" if llm else "LLM: off (repeat transcript)")
    if args.live:
        print(
            f"Live mode: pauses end phrases after {args.silence_ms} ms; "
            f"RMS threshold {args.threshold:g}."
        )
    else:
        print("Press Enter to record a phrase, then Enter again to stop. Type q to quit.")

    while True:
        if args.live:
            try:
                _run_live_conversation(
                    sample_rate=source_rate,
                    engine=engine,
                    synthesizer=synthesizer,
                    llm=llm,
                    system_prompt=(
                        CONNECTION_ASSISTANT_SYSTEM_PROMPT
                        if args.standalone
                        else VOICE_TEST_SYSTEM_PROMPT
                    ),
                    silence_ms=args.silence_ms,
                    threshold=args.threshold,
                    voice_url=args.voice_url,
                    record_review=args.record_review,
                    fallback_tts=fallback_tts,
                    tts_engine=args.tts_engine,
                )
                return 0
            except (KeyboardInterrupt, EOFError):
                print()
                return 0
            except Exception as exc:
                print(f"Test failed: {exc}", file=sys.stderr)
                return 1
            finally:
                if args.tts_engine.startswith("eleven-"):
                    synthesizer.close()

        if not args.live:
            command = input("\nReady> ").strip().lower()
            if command == "q":
                return 0

        try:
            audio = _record_utterance(source_rate)
            audio = _resample(audio, source_rate, target_rate)
            session = engine.new_session()
            chunk_samples = 320 * 16
            for start in range(0, len(audio), chunk_samples):
                session.feed(torch.from_numpy(audio[start : start + chunk_samples]))
            transcript = session.finish().e2e_text.strip()
            if not transcript:
                print("No speech was recognized.")
                continue

            print(f"Recognized: {transcript}")
            reply = (
                llm.respond(transcript, system_prompt=VOICE_TEST_SYSTEM_PROMPT)
                if llm
                else transcript
            )
            if llm:
                print(f"Assistant: {reply}")
            speech = synthesizer.synthesize(reply)
            if isinstance(speech, torch.Tensor):
                speech = speech.detach().cpu().numpy()
            sd.play(np.asarray(speech, dtype="float32"), synthesizer.sample_rate)
            sd.wait()
        except (KeyboardInterrupt, EOFError):
            print()
            return 0
        except Exception as exc:
            print(f"Test failed: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
