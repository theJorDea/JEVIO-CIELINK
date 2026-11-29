"""Recorded caller audio through GigaAM, /ws/voice, new TTS and the audio journal."""

import argparse
import json
import time
import urllib.request
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile


def main():
    import numpy as np
    import soundfile as sf
    import torch

    from .echo import _resample, _spoken_numbers, _VoiceBackend
    from .streaming import GigaAMEngine
    from .tts import ElevenTurboTTS, Qwen3TTSTTS

    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--engine", choices=["qwen", "eleven-v4-turbo"], required=True)
    args.add_argument("--port", type=int, required=True)
    args.add_argument("--scenario", choices=["short", "move"], default="short")
    opt = args.parse_args()
    root = Path.cwd()
    if opt.scenario == "move":
        with ZipFile(root / "fixtures/jury/move-caller.zip") as clips:
            turns = [
                sf.read(BytesIO(clips.read(f"{i}.wav")), dtype="float32")
                for i in range(1, 6)
            ]
    else:
        turns = [sf.read(root / "fixtures/jury/goodbye.wav", dtype="float32")]
    rate = 16_000
    if any(sr != rate or mic.ndim != 1 for mic, sr in turns):
        raise RuntimeError("Expected mono caller audio at 16 kHz")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    asr_device = "cpu" if opt.engine == "qwen" else device
    if asr_device == "cpu":
        torch.set_num_threads(min(6, torch.get_num_threads()))
    engine = GigaAMEngine(device=asr_device)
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

    def turn(mic, goodbye):
        pad = max(0, round(rate * backend.offset_ms() / 1000) - cap.count)
        if pad:
            silence = np.zeros(pad, dtype="float32")
            cap.append(silence, silence, clock, 0, None)
        cap.append(mic, np.zeros_like(mic), clock, 0, None)
        session = engine.new_session()
        for start in range(0, len(mic), 320):
            session.feed(torch.from_numpy(mic[start : start + 320]))
        result = session.finish()
        phrase = result.e2e_text or result.raw_text
        if (
            not phrase.strip()
            or goodbye
            and not ("свидан" in phrase.casefold() or "спасибо" in phrase.casefold())
        ):
            raise RuntimeError("Unexpected recognition: " + phrase)
        time.sleep(max(0, cap.count / rate - backend.offset_ms() / 1000))
        rid, reply, _ = backend.final(phrase)
        pcm = _resample(
            np.asarray(tts.synthesize(_spoken_numbers(reply)), dtype="float32").reshape(-1),
            tts.sample_rate,
            rate,
        )
        if (
            len(pcm) < rate // 4
            or not np.isfinite(pcm).all()
            or np.max(np.abs(pcm)) < 0.005
        ):
            raise RuntimeError("Empty, silent or invalid speech synthesis")
        pad = max(0, round(rate * backend.offset_ms() / 1000) - cap.count)
        if pad:
            silence = np.zeros(pad, dtype="float32")
            cap.append(silence, silence, clock, 0, None)
        backend.send("playback_started", reply_id=rid)
        cap.append(np.zeros_like(pcm), pcm, clock, 0, None)
        time.sleep(len(pcm) / rate)
        backend.send("playback_ended", reply_id=rid)
        print(f"{phrase!r} -> {reply!r}; {len(pcm) / rate:.1f}s", flush=True)

    try:
        for i, (mic, _) in enumerate(turns):
            turn(mic, i == len(turns) - 1)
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
        or sum(e["type"] == "playback_ended" for e in card["events"]) != len(turns)
    ):
        raise RuntimeError("Recording or analysis incomplete: " + cap.sid)
    if opt.scenario == "move":
        receipt = card.get("receipt") or {}
        address = (receipt.get("confirmed_terms") or {}).get("address") or {}
        if (
            not card.get("receipt_linked")
            or receipt.get("operation_type") != "coverage_request"
            or address.get("house_id") != "uchebnaya-18-k2"
        ):
            raise RuntimeError("Wrong CRM result for the corrected address: " + cap.sid)
    print(f"OK: {len(turns)} turns, recording, analysis; {url}/?call={cap.sid}")


if __name__ == "__main__":
    main()
