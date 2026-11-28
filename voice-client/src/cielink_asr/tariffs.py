"""Reader for the public SkyNet internet tariff cards."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen


TARIFFS_URL = "https://skynet.ru/internet/tarify/"
_CACHE_MAX_AGE_SECONDS = 86_400


class TariffCatalogError(RuntimeError):
    """Raised when the public tariff page cannot be read or parsed."""


@dataclass(frozen=True)
class Tariff:
    name: str
    price_rub: int
    speed_mbps: str
    is_min_price: bool
    description: str
    url: str

    def price_text(self) -> str:
        prefix = "от " if self.is_min_price else ""
        return f"{prefix}{self.price_rub} ₽ в месяц"

    def speed_text(self) -> str:
        if "Мбит/с" in self.speed_mbps or "зависит" in self.speed_mbps:
            return self.speed_mbps
        return f"{self.speed_mbps} Мбит/с"


class _PageContextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._capture = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script" and attributes.get("id") == "vite-plugin-ssr_pageContext":
            self._capture = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._capture:
            self._capture = False

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._parts.append(data)

    @property
    def page_context(self) -> dict[str, Any]:
        try:
            return json.loads("".join(self._parts))
        except json.JSONDecodeError as exc:
            raise TariffCatalogError("SkyNet tariff page has invalid page context") from exc


def _speed_text(body: dict[str, Any]) -> str:
    speed = body.get("speed")
    if isinstance(speed, dict) and speed.get("type") == "text":
        return str(speed.get("content", "")).strip()
    for icon in body.get("icons", []):
        label = icon.get("mobileText", {}).get("content", "")
        if str(label).startswith("Интернет "):
            return str(label).removeprefix("Интернет ").removesuffix(" Мбит/с")
    return "скорость зависит от адреса и технологии"


def _parse_cards(payload: dict[str, Any]) -> tuple[Tariff, ...]:
    try:
        schemes = payload["pageContext"]["pageProps"]["scheme"]
        for scheme in schemes:
            if scheme.get("type") != "tariffs-internet":
                continue
            tariffs = []
            seen_urls = set()
            for item in scheme.get("items", []):
                body = item.get("body", {})
                title = body.get("title", {})
                name = str(title.get("content", "")).strip()
                relative_url = str(title.get("link", "")).strip()
                raw_price = str(body.get("price", {}).get("content", ""))
                if not name or not relative_url.startswith("/internet/tarify/"):
                    continue
                if relative_url in seen_urls or not raw_price.isdigit():
                    continue
                seen_urls.add(relative_url)
                tariffs.append(
                    Tariff(
                        name=name,
                        price_rub=int(raw_price),
                        speed_mbps=_speed_text(body),
                        is_min_price=bool(body.get("isMinPrice", False)),
                        description=str(body.get("description", {}).get("content", "")).strip(),
                        url=f"https://skynet.ru{relative_url}",
                    )
                )
            if tariffs:
                return tuple(tariffs)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise TariffCatalogError("Invalid SkyNet tariff page structure") from exc
    raise TariffCatalogError("No internet tariff cards found on SkyNet page")


@dataclass(frozen=True)
class TariffCatalog:
    tariffs: tuple[Tariff, ...]
    source_url: str = TARIFFS_URL
    loaded_at: datetime | None = None

    @classmethod
    def from_page_context(cls, payload: dict[str, Any]) -> TariffCatalog:
        return cls(_parse_cards(payload))

    @classmethod
    def load(
        cls,
        cache_path: str | Path | None = None,
        *,
        opener: Callable[..., Any] | None = None,
    ) -> TariffCatalog:
        cache = Path(
            cache_path
            or os.getenv("CIELINK_TARIFF_CACHE")
            or Path.home() / ".cache" / "cielink" / "skynet-tariffs.json"
        )
        cached: TariffCatalog | None = None
        if cache.is_file():
            try:
                cached = replace(
                    cls.from_page_context(json.loads(cache.read_text(encoding="utf-8"))),
                    loaded_at=datetime.fromtimestamp(cache.stat().st_mtime, tz=timezone.utc),
                )
                age = (datetime.now(timezone.utc) - cached.loaded_at).total_seconds()
                if 0 <= age < _CACHE_MAX_AGE_SECONDS:
                    return cached
            except (OSError, json.JSONDecodeError, TariffCatalogError):
                pass

        try:
            request = Request(TARIFFS_URL, headers={"User-Agent": "CIELINK/0.1"})
            with (opener or urlopen)(request, timeout=20) as response:
                html = response.read().decode("utf-8")
            parser = _PageContextParser()
            parser.feed(html)
            payload = parser.page_context
            catalog = cls.from_page_context(payload)
            cache_payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (URLError, TimeoutError, OSError, UnicodeDecodeError, TariffCatalogError) as exc:
            if cached is not None:
                return cached
            raise TariffCatalogError(f"Cannot load SkyNet tariff catalog: {exc}") from exc

        temporary_path: Path | None = None
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=cache.parent, prefix=f"{cache.name}.", delete=False
            ) as temporary:
                temporary.write(cache_payload)
                temporary_path = Path(temporary.name)
            temporary_path.replace(cache)
        except OSError:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return replace(catalog, loaded_at=datetime.now(timezone.utc))

    def summarize(self) -> str:
        return "\n".join(
            f"- {tariff.name}: {tariff.speed_text()}, {tariff.price_text()}. "
            f"{tariff.description} Источник: {tariff.url}"
            for tariff in self.tariffs
        )
