"""Local training API. Run with: uv run uvicorn cielink.api:app."""
import os
from pathlib import Path
from fastapi import FastAPI


def _load_env() -> None:
    candidates = [Path.cwd() / '.env', Path(__file__).resolve().parents[1] / '.env']
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        return
    for raw in path.read_text(encoding='utf-8-sig').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        name, value = line.split('=', 1)
        value = value.strip().strip('"\'')
        os.environ.setdefault(name.strip(), value)


_load_env()


def create_app() -> FastAPI:
    if os.getenv("CIELINK_MODE", "training") != "training":
        raise ValueError("Only CIELINK_MODE=training is implemented")

    from .live_advisor import advisor_lifespan
    from .voice import router as voice_router
    from .review import router as review_router
    app = FastAPI(title="CIELINK", version="0.1.0", lifespan=advisor_lifespan)
    app.include_router(voice_router)
    app.include_router(review_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": "training"}

    return app


app = create_app()
