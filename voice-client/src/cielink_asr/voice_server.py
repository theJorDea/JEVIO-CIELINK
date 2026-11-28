"""Local WebSocket consultation server used by ``cielink-echo --live``."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from .addresses import AddressCatalog, AddressCatalogError
from .consultation import Consultation
from .env import load_project_env
from .llm import CONNECTION_ASSISTANT_SYSTEM_PROMPT, ChatClient, LLMError
from .tariffs import TariffCatalog, TariffCatalogError


@dataclass(frozen=True)
class VoiceDecision:
    text: str
    action: str = "continue"


_FAREWELL = re.compile(
    r"^(?:до свидания|до встречи|всего доброго|пока|спасибо\s*,?\s*пока|"
    r"мне пора|я\s+(?:пош[её]л|пошла)|заканчиваем|всё\s*,?\s*спасибо)[.!\s]*$",
    re.IGNORECASE,
)


def _decision_from_model(raw: str) -> VoiceDecision:
    """Extract the action envelope even when a model wraps it in prose or Markdown."""
    candidate = raw.strip()
    values: list[str] = [candidate]
    values.extend(match.group(1).strip() for match in re.finditer(
        r"```(?:json)?\s*(\{.*?\})\s*```", candidate, flags=re.IGNORECASE | re.DOTALL
    ))
    opening = candidate.find("{")
    if opening >= 0:
        values.append(candidate[opening:])
    value = None
    for item in values:
        try:
            parsed, _ = json.JSONDecoder().raw_decode(item)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, dict):
            value = parsed
            break
    if not isinstance(value, dict) or not isinstance(value.get("reply"), str):
        return VoiceDecision(raw.strip())
    action = value.get("action", "continue")
    if action not in {"continue", "hangup"}:
        action = "continue"
    text = value["reply"].strip()
    return VoiceDecision(text or raw.strip(), action)


class VoiceSession:
    def __init__(
        self,
        catalog: AddressCatalog,
        llm: Any = None,
        tariff_catalog: TariffCatalog | None = None,
    ) -> None:
        self.consultation = Consultation.start(catalog, tariff_catalog)
        self.llm = llm
        self.history: list[dict[str, str]] = []

    def reply_decision(self, transcript: str) -> VoiceDecision:
        if _FAREWELL.fullmatch(transcript.strip()):
            return VoiceDecision("До свидания!", "hangup")
        turn = self.consultation.process(transcript)
        if turn.reply:
            decision = VoiceDecision(turn.reply)
        elif self.llm:
            try:
                raw = self.llm.respond(
                    transcript,
                    system_prompt=(
                        CONNECTION_ASSISTANT_SYSTEM_PROMPT
                        + " Текущее состояние: "
                        + self.consultation.context_text()
                        + " Не повторяй уже найденный адрес без необходимости. "
                        + "Не выдумывай цены и покрытие. "
                        + 'Верни JSON вида {"reply":"короткий ответ","action":"continue"}. '
                        + 'Если клиент явно завершает разговор, используй action "hangup". '
                        + "Доступны только действия continue и hangup."
                    ),
                    history=self.history,
                )
                decision = _decision_from_model(raw)
            except LLMError:
                decision = VoiceDecision("Не удалось получить ответ сейчас. Повторите, пожалуйста, ещё раз.")
        else:
            decision = VoiceDecision(transcript)
        self.history.extend(
            [{"role": "user", "content": transcript}, {"role": "assistant", "content": decision.text}]
        )
        del self.history[:-12]
        return decision

    def reply(self, transcript: str) -> str:
        return self.reply_decision(transcript).text


async def _handle(
    websocket: Any,
    catalog: AddressCatalog,
    llm: Any,
    tariff_catalog: TariffCatalog | None = None,
) -> None:
    session = VoiceSession(catalog, llm, tariff_catalog)
    await websocket.send(
        json.dumps(
            {
                "type": "ready",
                "session_id": uuid.uuid4().hex,
                "config": {
                    "catalog_url": catalog.source_url,
                    "tariff_url": tariff_catalog.source_url if tariff_catalog else None,
                },
            },
            ensure_ascii=False,
        )
    )
    async for raw in websocket:
        try:
            event = json.loads(raw)
            if not isinstance(event, dict):
                raise ValueError('expected an event object')
            if event.get("type") != "final":
                continue
            if not isinstance(event.get('text'), str):
                raise ValueError('expected transcript text')
            transcript = event['text'].strip()
            if not transcript:
                continue
            decision = await asyncio.to_thread(session.reply_decision, transcript)
            await websocket.send(
                json.dumps(
                    {
                        "type": "reply",
                        "reply_id": uuid.uuid4().hex,
                        "text": decision.text,
                        "action": decision.action,
                    },
                    ensure_ascii=False,
                )
            )
        except (ValueError, TypeError, KeyError) as exc:
            await websocket.send(
                json.dumps({"type": "error", "message": f"invalid voice event: {exc}"})
            )


async def _serve(
    host: str,
    port: int,
    catalog: AddressCatalog,
    llm: Any,
    tariff_catalog: TariffCatalog | None = None,
) -> None:
    try:
        from websockets.asyncio.server import serve
    except ImportError:
        from websockets.server import serve

    async with serve(
        lambda websocket: _handle(websocket, catalog, llm, tariff_catalog), host, port
    ):
        print(f"CIELINK voice server: ws://{host}:{port}/ws/voice")
        await asyncio.Future()


def main() -> int:
    load_project_env()
    parser = argparse.ArgumentParser(description="Run the local CIELINK voice consultation server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        catalog = AddressCatalog.load()
    except AddressCatalogError as exc:
        print(f"Cannot load SkyNet address catalog: {exc}")
        return 1
    try:
        tariff_catalog = TariffCatalog.load()
        print(f"SkyNet tariff catalog: loaded {len(tariff_catalog.tariffs)} offers")
    except TariffCatalogError as exc:
        tariff_catalog = None
        print(f"SkyNet tariff catalog unavailable: {exc}")
    try:
        llm = ChatClient.from_env()
    except ValueError as exc:
        print(f"LLM configuration error: {exc}")
        return 2
    try:
        asyncio.run(_serve(args.host, args.port, catalog, llm, tariff_catalog))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
