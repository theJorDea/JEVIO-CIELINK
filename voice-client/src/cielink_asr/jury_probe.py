"""One recorded synthetic caller turn through GigaAM, /ws/voice, TTS and the audio journal."""

import argparse
import json
from pathlib import Path
import time
from types import SimpleNamespace
import urllib.request


def main():
    import numpy as np
    import soundfile as sf
    import torch
    from .echo import _VoiceBackend, _resample
    from .streaming import GigaAMEngine
    from .tts import ElevenTurboTTS, Qwen3TTSTTS

    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--engine", choices=["qwen", "eleven-v4-turbo"], required=True)
    args.add_argument("--port", type=int, required=True)
    opt = args.parse_args()
    root = Path.cwd()
    mic, rate = sf.read(root / "fixtures/jury/goodbye.wav", dtype="float32")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cpu":
        torch.set_num_threads(min(6, torch.get_num_threads()))
    engine = GigaAMEngine(device=device)
    tts = (
        Qwen3TTSTTS(device=device, speaker="Serena")
        if opt.engine == "qwen"
        else ElevenTurboTTS(model=opt.engine)
    )
    backend = _VoiceBackend(
        f"ws://127.0.0.1:{opt.port}/ws/voice", review_rate=rate, tts_engine=opt.engine
    )
    cap = backend.capture
    clock = SimpleNamespace(currentTime=1, inputBufferAdcTime=1, outputBufferDacTime=1)
    try:
        session = engine.new_session()
        for start in range(0, len(mic), 320):
            session.feed(torch.from_numpy(mic[start : start + 320]))
        result = session.finish()
        phrase = result.e2e_text or result.raw_text
        if not ("свидан" in phrase.casefold() or "спасибо" in phrase.casefold()):
            raise RuntimeError("Unexpected recognition: " + phrase)
        cap.append(mic, np.zeros_like(mic), clock, 0, None)
        time.sleep(max(0, len(mic) / rate - backend.offset_ms() / 1000))
        rid, reply, _ = backend.final(phrase)
        pcm = _resample(
            np.asarray(tts.synthesize(reply), dtype="float32").reshape(-1),
            tts.sample_rate,
            rate,
        )
        if (
            len(pcm) < rate // 4
            or not np.isfinite(pcm).all()
            or np.max(np.abs(pcm)) < 0.005
        ):
            raise RuntimeError("Empty, silent or invalid speech synthesis")
        pad = max(0, round(rate * backend.offset_ms() / 1000) - len(mic))
        if pad:
            silence = np.zeros(pad, dtype="float32")
            cap.append(silence, silence, clock, 0, None)
        backend.send("playback_started", reply_id=rid)
        cap.append(np.zeros_like(pcm), pcm, clock, 0, None)
        time.sleep(len(pcm) / rate)
        backend.send("playback_ended", reply_id=rid)
    finally:
        try:
            cap.upload()
        finally:
            backend.close()
            if hasattr(tts, "close"):
                tts.close()
    url = f"http://127.0.0.1:{opt.port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(25):
        with opener.open(url + "/api/sessions/" + cap.sid, timeout=4) as response:
            card = json.load(response)
        if card["status"] == "finished" and card["analysis_status"] != "pending":
            break
        time.sleep(0.25)
    if (
        card["status"] != "finished"
        or card["analysis_status"] in ("pending", "error")
        or len(card["tracks"]) != 2
        or not card["has_audio"]
        or not any(e["type"] == "playback_ended" for e in card["events"])
    ):
        raise RuntimeError("Recording or analysis incomplete: " + cap.sid)
    print(f"OK: {phrase!r} -> {reply!r}; {len(pcm) / rate:.1f}s; {url}/?call={cap.sid}")


if __name__ == "__main__":
    main()
