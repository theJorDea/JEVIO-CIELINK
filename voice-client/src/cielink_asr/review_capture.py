"""Two-track disk capture for an explicitly negotiated local review session."""
import math
import re
import wave
from contextlib import ExitStack
from http.client import HTTPConnection
from ipaddress import ip_address
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import mkdtemp
from threading import Event, Thread
from urllib.parse import urlsplit

MAX_SECONDS = 30 * 60
MAX_TRACK_BYTES = 2 * 96_000 * MAX_SECONDS
ROLES = ('user', 'assistant')


def local_target(url):
    parts = urlsplit(url)
    if (parts.scheme != 'ws' or parts.username is not None or parts.password is not None
            or parts.path != '/ws/voice' or parts.query or parts.fragment
            or '%' in (parts.hostname or '') or not ip_address(parts.hostname or '').is_loopback):
        raise ValueError('--record-review requires a numeric loopback ws:// address ending in /ws/voice')
    return parts.hostname, parts.port or 80


class ReviewCapture:
    def __init__(self, url, ready, rate):
        self.target = local_target(url)
        self.sid = ready.get('session_id')
        self.token = ready.get('review_recording_token')
        if (ready.get('type') != 'ready' or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', self.sid or '')
                or not re.fullmatch(r'[A-Za-z0-9_-]{20,256}', self.token or '')):
            raise RuntimeError('Backend did not authorize review recording; no microphone capture started')
        if not 8000 <= rate <= 96000:
            raise ValueError('Review recording requires a device rate from 8000 to 96000 Hz')
        self.rate = rate
        self.limit = min(rate * MAX_SECONDS, MAX_TRACK_BYTES // 2)
        self.count = 0
        self.offsets = None
        self.stopped = None
        self.directory = Path(mkdtemp(prefix=f'cielink-review-{self.sid}-'))
        self.paths = tuple(self.directory / f'{role}.wav' for role in ROLES)
        self._queue = Queue(maxsize=250)
        self._done = Event()
        self._error = None
        self._writer = Thread(target=self._write, daemon=True, name='review-recording')
        self._writer.start()

    def _write(self):
        import numpy as np

        try:
            with ExitStack() as stack:
                tracks = [stack.enter_context(wave.open(str(path), 'wb')) for path in self.paths]
                for wav in tracks:
                    wav.setparams((1, 2, self.rate, 0, 'NONE', 'not compressed'))
                written = 0
                next_checkpoint = self.rate
                while not self._done.is_set() or not self._queue.empty():
                    try:
                        frames = self._queue.get(timeout=.05)
                    except Empty:
                        continue
                    written += len(frames[0])
                    checkpoint = written >= next_checkpoint
                    for wav, frame in zip(tracks, frames, strict=True):
                        samples = np.rint(np.clip(frame, -1, 1) * 32767).astype('<i2').tobytes()
                        if checkpoint:
                            wav.writeframes(samples)  # Leave a readable WAV if the console closes abruptly.
                        else:
                            wav.writeframesraw(samples)
                    if checkpoint:
                        next_checkpoint = written + self.rate
        except Exception as error:
            self._error = error
            self.stopped = 'recording disk error'

    def append(self, mic, rendered, clock, offset_ms, status):
        if self.stopped:
            return
        if status and self.count:
            self.stopped = 'audio device discontinuity'
            return
        if self.offsets is None:
            def offset(device_time):
                delta = device_time - clock.currentTime
                if not device_time or not clock.currentTime or not math.isfinite(delta) or abs(delta) > 2:
                    delta = 0
                return max(0, round(offset_ms + 1000 * delta))
            self.offsets = offset(clock.inputBufferAdcTime), offset(clock.outputBufferDacTime)
        n = min(len(mic), self.limit - self.count)
        if not n:
            return
        try:
            self._queue.put_nowait((mic[:n].copy(), rendered[:n].copy()))
        except Full:
            self.stopped = 'recording disk fell behind'
            return
        self.count += n
        if self.count == self.limit:
            self.stopped = 'duration limit'

    def finish(self):
        self._done.set()
        self._writer.join()

    def discard(self):
        for path in self.paths:
            path.unlink(missing_ok=True)
        self.directory.rmdir()

    def upload(self):
        self.finish()
        if self._error:
            raise RuntimeError(f'Review recording failed; files kept in {self.directory}') from self._error
        if not self.count:
            self.discard()
            return

        def body():
            for path in self.paths:
                with wave.open(str(path), 'rb') as wav:
                    while chunk := wav.readframes(32_768):
                        yield chunk

        headers = {
            'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/octet-stream',
            'Content-Length': str(4 * self.count), 'X-Sample-Rate': str(self.rate),
            'X-Sample-Count': str(self.count), 'X-User-Start-Ms': str(self.offsets[0]),
            'X-Assistant-Start-Ms': str(self.offsets[1]),
            'X-Recording-Status': 'partial' if self.stopped else 'complete',
        }
        conn = HTTPConnection(*self.target, timeout=30)
        try:
            conn.request('POST', f'/api/review-recording/{self.sid}', body=body(), headers=headers)
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raise RuntimeError(f'HTTP {response.status}')
        except (OSError, RuntimeError) as error:
            raise RuntimeError(f'Review upload failed; WAV files kept in {self.directory}') from error
        finally:
            conn.close()
        self.discard()
