"""Bounded RAM-only capture for an explicitly negotiated local review session."""
import math
import re
from http.client import HTTPConnection
from ipaddress import ip_address
from urllib.parse import urlsplit

MAX_SECONDS = 120
MAX_TRACK_BYTES = 16 * 1024 * 1024


def local_target(url):
    parts = urlsplit(url)
    if (parts.scheme != 'ws' or parts.username is not None or parts.password is not None
            or parts.path != '/ws/voice' or parts.query or parts.fragment
            or '%' in (parts.hostname or '') or not ip_address(parts.hostname or '').is_loopback):
        raise ValueError('--record-review requires a numeric loopback ws:// address ending in /ws/voice')
    return parts.hostname, parts.port or 80


class ReviewCapture:
    def __init__(self, url, ready, rate):
        import numpy as np

        self.target = local_target(url)
        self.sid = ready.get('session_id')
        self.token = ready.get('review_recording_token')
        if (ready.get('type') != 'ready' or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', self.sid or '')
                or not re.fullmatch(r'[A-Za-z0-9_-]{20,256}', self.token or '')):
            raise RuntimeError('Backend did not authorize review recording; no microphone capture started')
        if not 8000 <= rate <= 96000:
            raise ValueError('Review recording requires a device rate from 8000 to 96000 Hz')
        self.rate = rate
        # Allocate before opening the audio device. Callback only copies two bounded slices.
        self.samples = np.empty((2, min(rate * MAX_SECONDS, MAX_TRACK_BYTES // 2)), dtype='float32')
        self.count = 0
        self.offsets = None
        self.stopped = None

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
        n = min(len(mic), self.samples.shape[1] - self.count)
        self.samples[0, self.count:self.count+n] = mic[:n]
        self.samples[1, self.count:self.count+n] = rendered[:n]
        self.count += n
        if self.count == self.samples.shape[1]:
            self.stopped = 'duration/byte limit'

    def upload(self):
        import numpy as np

        if not self.count:
            raise RuntimeError('No review audio frames captured')
        for i, role in enumerate(('user', 'assistant')):
            frames = self.samples[i, :self.count]
            # Outside the callback, after the stream has stopped. No proxy, redirects or client files.
            pcm = np.rint(np.clip(frames, -1, 1) * 32767).astype('<i2')
            conn = HTTPConnection(*self.target, timeout=15)
            try:
                conn.request('POST', f'/api/review-recording/{self.sid}/{role}', body=memoryview(pcm).cast('B'),
                             headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/octet-stream',
                                      'X-Sample-Rate': str(self.rate), 'X-Start-Ms': str(self.offsets[i])})
                response = conn.getresponse()
                if not 200 <= response.status < 300:
                    raise RuntimeError(f'Upload of {role} review track failed (HTTP {response.status})')
            finally:
                conn.close()
