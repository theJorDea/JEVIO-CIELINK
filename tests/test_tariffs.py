import json
import os
import time

import pytest

from cielink_asr.tariffs import TariffCatalog, TariffCatalogError


def page_payload():
    def item(name, price, speed, *, minimum=False, url=None):
        return {
            "body": {
                "title": {"content": name, "link": url or f"/internet/tarify/{name.lower().replace(' ', '-')}/"},
                "price": {"content": str(price)},
                "speed": {"type": "text", "content": speed},
                "isMinPrice": minimum,
                "description": {"content": "Акция для ограниченного списка адресов."},
            }
        }

    return {
        "pageContext": {
            "pageProps": {
                "scheme": [
                    {"type": "tariffs-internet", "items": [{"body": {}}]},
                    {
                        "type": "tariffs-internet",
                        "items": [
                            item("Хочу СкайНэт 100", 325, "100"),
                            item("Хочу СкайНэт 100", 325, "100"),
                            item("T-400 / T-500", 850, "400/500", minimum=True),
                        ],
                    },
                ]
            }
        }
    }


def html_for(payload):
    return (
        '<script id="vite-plugin-ssr_pageContext" type="application/json">'
        + json.dumps(payload, ensure_ascii=False)
        + "</script>"
    ).encode("utf-8")


def test_tariff_page_context_skips_empty_group_and_deduplicates_urls():
    catalog = TariffCatalog.from_page_context(page_payload())

    assert [tariff.name for tariff in catalog.tariffs] == ["Хочу СкайНэт 100", "T-400 / T-500"]
    assert catalog.tariffs[0].price_text() == "325 ₽ в месяц"
    assert catalog.tariffs[1].price_text() == "от 850 ₽ в месяц"
    assert catalog.tariffs[1].speed_text() == "400/500 Мбит/с"


def test_tariff_catalog_caches_page_and_uses_stale_cache_when_refresh_fails(tmp_path):
    cache = tmp_path / "tariffs.json"
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return html_for(page_payload())

    def opener(*args, **kwargs):
        calls.append(True)
        return Response()

    first = TariffCatalog.load(cache, opener=opener)
    second = TariffCatalog.load(cache, opener=lambda *args, **kwargs: pytest.fail("cache was not used"))
    assert len(first.tariffs) == len(second.tariffs) == 2
    assert len(calls) == 1

    old_time = time.time() - 2 * 86_400
    os.utime(cache, (old_time, old_time))
    stale = TariffCatalog.load(cache, opener=lambda *args, **kwargs: (_ for _ in ()).throw(OSError("offline")))
    assert stale.tariffs == first.tariffs
    assert stale.loaded_at.timestamp() < time.time() - 86_400


def test_tariff_catalog_rejects_missing_cards():
    with pytest.raises(TariffCatalogError):
        TariffCatalog.from_page_context({"pageContext": {"pageProps": {"scheme": []}}})
