"""One localhost address for the jury recordings, review worker and live calls."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import urllib.request
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "fixtures/jury/six-calls.zip"
SEED_SHA = "c15f0ce30d65e3767006f734c1a646abf83306497d6c653344b0a0de25d97c53"
FAMILY = "f70469b0a1ee45d0aa48d9eb996ae393"
MOVE = "76bea2792dd0420cbc60a93a885f4ec2"


def prepare(directory):
    marker = ".cielink-seed"
    if (directory / marker).is_file() and (
        directory / marker
    ).read_text().strip() == SEED_SHA:
        if all(
            (directory / name).exists()
            for name in ("review.db", "crm.db", "recordings")
        ):
            return
        raise RuntimeError(
            f"Incomplete jury data in {directory}; choose a new --data-dir"
        )
    if directory.exists():
        raise RuntimeError(
            f"Directory already exists: {directory}; choose a new --data-dir"
        )
    if hashlib.sha256(SEED.read_bytes()).hexdigest() != SEED_SHA:
        raise RuntimeError(
            "Download fixtures/jury/six-calls.zip again; SHA-256 mismatch"
        )
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        stage = Path(temp) / "seed"
        with ZipFile(SEED) as archive:
            archive.extractall(stage)
        (stage / marker).write_text(SEED_SHA)
        stage.rename(directory)


def restore_application_reviews(store):
    # Older recordings can have a receipt and events but no stored application audit.
    # The card already reconstructs this audit; statistics reads its stored snapshot.
    with store._connect() as db:
        ids = [
            row[0]
            for row in db.execute(
                "SELECT id FROM sessions WHERE status='finished' AND outcome IN ('order','demo_application') "
                "AND application_review IS NULL"
            )
        ]
    for sid in ids:
        audit = store.detail(sid)["application_review"]
        if audit is not None:
            with store._connect() as db:
                db.execute(
                    "UPDATE sessions SET application_review=? WHERE id=? AND application_review IS NULL",
                    (json.dumps(audit, ensure_ascii=False), sid),
                )


def serve(port, directory):
    import uvicorn
    from fastapi.staticfiles import StaticFiles

    dist = ROOT / "dashboard/dist"
    if not (dist / "index.html").is_file():
        raise SystemExit(
            "Build the dashboard: npm --prefix dashboard ci, then npm --prefix dashboard run build"
        )
    prepare(directory)
    os.environ.update(
        CIELINK_MODE="training",
        CIELINK_ALLOW_RAW_RECORDINGS="1",
        CIELINK_REVIEW_DB=str(directory / "review.db"),
        CIELINK_RECORDINGS_DIR=str(directory / "recordings"),
        CIELINK_CRM_URL="sqlite:///" + str(directory / "crm.db"),
        CIELINK_DEMO_ADDRESS_DB=str(directory / "addresses.db"),
    )
    from .api import create_app
    from .review import ReviewStore

    app = create_app()
    original_lifespan = app.router.lifespan_context
    store = ReviewStore()
    restore_application_reviews(store)

    async def review(stop):
        while not stop.is_set():
            if await asyncio.to_thread(store.analyze_next) is None:
                try:
                    await asyncio.wait_for(stop.wait(), 1)
                except TimeoutError:
                    pass

    @asynccontextmanager
    async def lifespan(server):
        async with original_lifespan(server):
            stop = asyncio.Event()
            task = asyncio.create_task(review(stop))
            try:
                yield
            finally:
                stop.set()
                await task

    app.router.lifespan_context = lifespan
    app.mount("/", StaticFiles(directory=dist, html=True), name="jury-dashboard")
    print(f"Dashboard, API and voice: http://127.0.0.1:{port}/", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port)


def check(port):
    url = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def read(route, audio=False):
        req = urllib.request.Request(
            url + route, headers={"Range": "bytes=0-43"} if audio else {}
        )
        with opener.open(req, timeout=10) as res:
            return res.read(44 if audio else -1)

    if (
        b"<html" not in read("/").lower()
        or json.loads(read("/health")).get("status") != "ok"
    ):
        raise RuntimeError("Dashboard or API is unavailable")
    calls = json.loads(read("/api/sessions"))
    # New live sessions can coexist with the six original calls.
    demo_ids = set(json.loads((SEED.parent / "session-ids.json").read_text()))
    if len(demo_ids) != 6 or not demo_ids <= {row["id"] for row in calls}:
        raise RuntimeError("The dashboard is missing demo calls")
    price_findings = Counter()
    for sid in demo_ids:
        detail = json.loads(read("/api/sessions/" + sid))
        if (
            detail["analysis_status"] in ("error", "pending")
            or len(detail["tracks"]) != 2
        ):
            raise RuntimeError(f"Incomplete verification or recordings: {sid}")
        for track in detail["tracks"]:
            if not track["visible"] or read(track["url"], audio=True)[:4] != b"RIFF":
                raise RuntimeError("Missing WAV audio: " + track["url"])
        price_findings.update(
            f["code"]
            for f in detail["findings"]
            if f.get("code", "").startswith("price_")
        )
        if sid in (FAMILY, MOVE):
            expected = ("order", 2) if sid == FAMILY else ("coverage_request", 3)
            receipt = detail.get("receipt") or {}
            if (
                not detail.get("receipt_linked")
                or (detail["outcome"], receipt.get("spoken_reference")) != expected
            ):
                raise RuntimeError(
                    "The CRM receipt differs from the recorded call: " + sid
                )
    if price_findings != {"price_match": 16, "price_unverified": 12}:
        raise RuntimeError("Unexpected local price analysis: " + str(price_findings))
    stats = json.loads(read("/api/sessions/statistics/summary"))
    if stats["applications"]["checked_calls"] < 4:
        raise RuntimeError("Statistics is missing the four checked demo applications")
    if len(calls) == len(demo_ids) and (
        stats["applications"]["eligible_calls"] != 4
        or stats["applications"]["missing_calls"] != 0
        or stats["prices"]["match"] != 16
        or stats["prices"]["unverified"] != 12
    ):
        raise RuntimeError(
            "The initial dashboard statistics differ from the recorded demo"
        )
    print(
        "OK: dashboard, 6 demo calls, 12 WAV tracks, local analysis, CRM and statistics"
    )
    print(f"{url}/?call={MOVE}")


def voice(port, engine, probe, scenario):
    from .api import _load_env

    _load_env()
    python = os.getenv("CIELINK_VOICE_PYTHON") or str(
        ROOT
        / "voice-client"
        / ".venv-jury"
        / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )
    if not Path(python).is_file():
        raise SystemExit(
            "Install the voice environment as described in docs/jury-start.md"
        )
    if engine == "eleven" and not os.getenv("ELEVENLABS_API_KEY"):
        raise SystemExit("Set ELEVENLABS_API_KEY in the local .env or your environment")
    actual = "qwen" if engine == "serena" else "eleven-v4-turbo"
    env = dict(os.environ, PYTHONUTF8="1")
    if probe:
        argv = [
            "-m",
            "cielink_asr.jury_probe",
            "--engine",
            actual,
            "--port",
            str(port),
            "--scenario",
            scenario,
        ]
    else:
        device = subprocess.check_output(
            [
                python,
                "-c",
                "import torch; print('cuda' if torch.cuda.is_available() else 'cpu')",
            ],
            text=True,
        ).strip()
        argv = [
            "-m",
            "cielink_asr.echo",
            "--live",
            "--device",
            device,
            "--voice-url",
            f"ws://127.0.0.1:{port}/ws/voice",
            "--tts-engine",
            actual,
            "--no-tts-fallback",
            "--record-review",
        ]
        if engine == "serena":
            argv += ["--speaker", "Serena"]
    return subprocess.call([python, *argv], cwd=ROOT, env=env)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "action",
        choices=["serve", "check", "voice", "probe"],
        nargs="?",
        default="serve",
    )
    cli.add_argument("--port", type=int, default=5187)
    cli.add_argument("--data-dir", type=Path, default=ROOT / "local-data/jury")
    cli.add_argument("--engine", choices=["serena", "eleven"], default="serena")
    cli.add_argument(
        "--scenario",
        choices=["short", "move"],
        default="short",
        help="For probe: short farewell or a full five-turn correction and CRM receipt",
    )
    args = cli.parse_args()
    if not 1 <= args.port <= 65535:
        cli.error("Port must be between 1 and 65535")
    if args.action == "serve":
        return serve(args.port, args.data_dir.resolve())
    if args.action == "check":
        return check(args.port)
    return voice(args.port, args.engine, args.action == "probe", args.scenario)


if __name__ == "__main__":
    raise SystemExit(main())
