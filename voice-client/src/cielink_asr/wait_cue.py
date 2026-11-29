"""Play a short, voice-matched cue only while a technical comparison is pending."""
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock, Thread
import time
import wave

from .tts import DEMO_VOICE, ELEVEN_MODELS


class WaitCue:
    def __init__(self, audio):
        self.audio = audio
        self.cursor = len(audio)
        self.used = False
        self.lock = Lock()

    @classmethod
    def load(cls, voice, sample_rate):
        from .echo import _resample
        import numpy as np

        model = getattr(voice, 'model_id', None)
        if model not in ELEVEN_MODELS.values() or voice.speaker != DEMO_VOICE:
            return None
        path = Path(__file__).with_name('audio') / (model + '-sarah-wait.wav')
        try:
            with wave.open(str(path)) as wav:
                rate = wav.getframerate()
                if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                    return None
                audio = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype('float32') / 32768
        except (OSError, EOFError, wave.Error):
            return None
        return cls(_resample(audio, rate, sample_rate)) if len(audio) else None

    @property
    def playing(self):
        return self.cursor < len(self.audio)

    def start(self):
        with self.lock:
            self.used = True
            self.cursor = 0

    def stop(self):
        with self.lock:
            self.cursor = len(self.audio)

    def render(self, out):
        if not self.playing or not self.lock.acquire(blocking=False):
            return False
        try:
            if not self.playing:
                return False
            chunk = self.audio[self.cursor:self.cursor + len(out)]
            out[:, 0] = 0
            out[:len(chunk), 0] = chunk
            self.cursor += len(chunk)
            return True
        finally:
            self.lock.release()


class PendingVoiceReply:
    """One reader owns recv. New turns can be sent while old read-only work is pending."""
    def __init__(self, backend, cue):
        self.backend = backend
        self.cue = cue
        self.inbox = Queue()
        self.closed = Event()
        self.reader = None
        self.pending = None

    def submit(self, text, speech_end):
        offset = self.backend.send_final(text)
        self.pending = offset, time.monotonic(), speech_end
        self.lookup = None
        if self.reader is None:
            self.reader = Thread(target=self._receive, name='voice-reply', daemon=True)
            self.reader.start()

    def _receive(self):
        def progress(offset):
            self.inbox.put(('lookup', offset, None))
        try:
            while not self.closed.is_set():
                offset, reply = self.backend.receive_reply(progress)
                self.inbox.put(('reply', offset, reply))
        except Exception as error:
            if not self.closed.is_set():
                self.inbox.put(('error', None, error))

    def poll(self):
        while True:
            try:
                kind, offset, value = self.inbox.get_nowait()
            except Empty:
                break
            if kind == 'error':
                raise value
            if self.pending is None or offset != self.pending[0]:
                continue
            if kind == 'reply':
                speech_end = self.pending[2]
                self.pending = None
                return value, speech_end
            self.lookup = offset
        if (self.pending is not None and self.lookup == self.pending[0] and not self.cue.used
                and time.monotonic() - self.pending[1] >= .80):
            self.cue.start()
            print('[Ожидание] Локальная реплика перед техническим сравнением.')
        return None

    def supersede(self):
        self.pending = None
        self.cue.stop()

    def close(self):
        self.supersede()
        self.closed.set()  # Closing the WebSocket releases the reader.
