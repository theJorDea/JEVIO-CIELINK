"""Session-scoped, direct-local PCM upload for opted-in native voice clients."""
import os
import re
import secrets
import wave
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile
from contextlib import ExitStack

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Request, Response

from .review import ReviewStore, _raw_enabled, _recording_root

router = APIRouter()
MAX_BYTES = 16 * 1024 * 1024
MAX_SECONDS = 120
MAX_PAIR_SECONDS = 30 * 60
VOICE_ENGINES = frozenset(('silero', 'eleven-v4-turbo', 'eleven-flash-v2.5', 'omnivoice', 'kokoro', 'qwen'))


@dataclass
class _Capture:
    token: str
    store: ReviewStore
    port: int
    claimed: set[str] = field(default_factory=set)


def _direct_local(conn):
    headers = conn.headers
    if (not _raw_enabled() or os.getenv('CIELINK_MODE', 'training') != 'training'
            or not conn.client or len(headers.getlist('host')) != 1
            or any(k in ('origin', 'via', 'forwarded', 'x-real-ip') or k.startswith(('x-forwarded', 'sec-fetch-'))
                   for k in headers)):
        return False
    # Parse only a literal host[:port], never userinfo, paths or DNS aliases.
    match = re.fullmatch(r'(?:\[([0-9a-fA-F:]+)\]|(localhost|[0-9.]+))(?::([0-9]{1,5}))?', headers['host'].lower())
    if not match or not conn.scope.get('server'):
        return False
    port = int(match.group(3)) if match.group(3) else (443 if conn.scope['scheme'] in ('https', 'wss') else 80)
    if port != conn.scope['server'][1] or not 1 <= port <= 65535:
        return False
    host = match.group(1) or match.group(2)
    try:
        return ip_address(conn.client.host).is_loopback and (host == 'localhost' or ip_address(host).is_loopback)
    except ValueError:
        return False


def ready_fields(ws, sid, store):
    if ws.headers.getlist('x-cielink-record-review') != ['1'] or not _direct_local(ws):
        return {}
    if not hasattr(ws.app.state, 'review_captures'):
        ws.app.state.review_captures = {}
    token = secrets.token_urlsafe(32)
    ws.app.state.review_captures[sid] = _Capture(token, store, ws.scope['server'][1])
    profile = ws.headers.getlist('x-cielink-tts')
    if len(profile) == 1 and profile[0] in VOICE_ENGINES:
        store.set_voice_profile(sid, profile[0])
    return {'review_recording_token': token}


def revoke(ws, sid):
    getattr(ws.app.state, 'review_captures', {}).pop(sid, None)


def _authorize(req, sid):
    capture = getattr(req.app.state, 'review_captures', {}).get(sid)
    auth = req.headers.getlist('authorization')
    if (not _direct_local(req) or not capture or len(auth) != 1 or not auth[0].isascii()
            or req.scope['server'][1] != capture.port
            or not secrets.compare_digest(auth[0], 'Bearer ' + capture.token)):
        raise HTTPException(403, 'Recording not authorized')
    return capture


def _number(req, name, minimum, maximum):
    values = req.headers.getlist(name)
    if len(values) == 1 and re.fullmatch(r'[0-9]{1,19}', values[0]):
        value = int(values[0])
        if minimum <= value <= maximum:
            return value
    raise HTTPException(400, f'Invalid {name}')


def _write_wav(file, rate, pcm):
    with wave.open(file, 'wb') as wav:
        wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        wav.writeframes(pcm)


@router.post('/api/review-recording/{sid}', status_code=204)
async def record_pair(sid: str, request: Request):
    capture = _authorize(request, sid)
    rate = _number(request, 'x-sample-rate', 8000, 96000)
    frames = _number(request, 'x-sample-count', 1, rate * MAX_PAIR_SECONDS)
    starts = [
        _number(request, 'x-user-start-ms', 0, 24 * 3600 * 1000),
        _number(request, 'x-assistant-start-ms', 0, 24 * 3600 * 1000),
    ]
    labels = request.headers.getlist('x-recording-status')
    if labels not in (['complete'], ['partial']):
        raise HTTPException(400, 'Invalid recording status')
    if capture.claimed:
        raise HTTPException(409, 'Recording already pending or registered')
    capture.claimed.update(('user', 'assistant'))
    paths = []
    registered = False
    try:
        root = _recording_root()
        root.mkdir(parents=True, exist_ok=True)
        track_bytes = 2 * frames
        received = 0
        with ExitStack() as stack:
            writers = []
            for _ in starts:
                file = stack.enter_context(NamedTemporaryFile(dir=root, suffix='.wav', delete=False))
                paths.append(Path(file.name))
                wav = stack.enter_context(wave.open(file, 'wb'))
                wav.setparams((1, 2, rate, frames, 'NONE', 'not compressed'))
                writers.append(wav)
            async for chunk in request.stream():
                if received + len(chunk) > 2 * track_bytes:
                    raise HTTPException(413, 'PCM pair exceeds declared length')
                first = max(0, min(len(chunk), track_bytes - received))
                if first:
                    await to_thread.run_sync(writers[0].writeframesraw, chunk[:first])
                if first < len(chunk):
                    await to_thread.run_sync(writers[1].writeframesraw, chunk[first:])
                received += len(chunk)
            if received != 2 * track_bytes:
                raise HTTPException(400, 'Incomplete PCM pair')
        # Recheck the capability immediately before the atomic registration.
        _authorize(request, sid).store.add_recording(
            sid, zip(('user', 'assistant'), paths, starts, strict=True), labels[0])
        registered = True
    finally:
        if not registered:
            capture.claimed.clear()
            for path in paths:
                path.unlink(missing_ok=True)
    return Response(status_code=204, headers={'Cache-Control': 'no-store'})


@router.post('/api/review-recording/{sid}/{role}', status_code=204)
async def record_track(sid: str, role: str, request: Request):
    capture = _authorize(request, sid)
    if role not in ('user', 'assistant'):
        raise HTTPException(400, 'Invalid track role')
    start = _number(request, 'x-start-ms', 0, 24 * 3600 * 1000)
    rate = _number(request, 'x-sample-rate', 8000, 96000)
    # Claim before the first await (and before buffering any body bytes).
    if role in capture.claimed:
        raise HTTPException(409, 'Track already pending or registered')
    capture.claimed.add(role)
    try:
        await _receive_track(request, sid, role, rate, start)
    except BaseException:  # cancellation and invalid bodies must both release the slot
        capture.claimed.discard(role)
        raise
    return Response(status_code=204, headers={'Cache-Control': 'no-store'})


async def _receive_track(request, sid, role, rate, start):
    limit = min(MAX_BYTES, 2 * rate * MAX_SECONDS)
    pcm = bytearray()
    async for chunk in request.stream():
        if len(pcm) + len(chunk) > limit:
            raise HTTPException(413, 'PCM track too long')
        pcm.extend(chunk)
    if not pcm or len(pcm) % 2:
        raise HTTPException(400, 'Expected complete signed 16-bit PCM samples')
    _authorize(request, sid)
    root = _recording_root()
    root.mkdir(parents=True, exist_ok=True)
    file = NamedTemporaryFile(dir=root, suffix='.wav', delete=False)
    path = Path(file.name)
    registered = False
    try:
        with file:
            await to_thread.run_sync(_write_wav, file, rate, pcm)
        # No await between the final capability check and track registration.
        _authorize(request, sid).store.add_track(sid, role, path, start)
        registered = True
    finally:
        if not registered:
            path.unlink(missing_ok=True)
