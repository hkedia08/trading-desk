"""FxRateProvider: IBKR rate first, ECB then Yahoo fallback, staleness bound, cache with provenance. No network."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from trading_system.broker.fx import (
    ECB_DAILY_URL,
    FxRateProvider,
    FxRateUnavailableError,
    parse_ecb,
    parse_yahoo,
)

NOW = datetime(2026, 11, 11, 3, 0, tzinfo=UTC)
ECB_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
 <gesmes:subject>Reference rates</gesmes:subject>
 <Cube><Cube time='2026-11-10'>
   <Cube currency='USD' rate='1.1214'/><Cube currency='JPY' rate='170.1'/><Cube currency='INR' rate='105.3315'/>
 </Cube></Cube>
</gesmes:Envelope>"""


def yahoo_payload(price: float, when: datetime, currency: str = "INR") -> bytes:
    meta = {"currency": currency, "symbol": "INR=X", "regularMarketPrice": price,
            "regularMarketTime": int(when.timestamp())}
    return json.dumps({"chart": {"result": [{"meta": meta}], "error": None}}).encode()


class Fetcher:
    def __init__(self, routes: dict[str, bytes | Exception]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        item = self.routes.get(url.split("?")[0] if "yahoo" in url else url, OSError("no route"))
        if isinstance(item, Exception):
            raise item
        return item


YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/INR=X"


def provider(tmp_path: Path, fetch: Fetcher, now: datetime = NOW) -> FxRateProvider:
    return FxRateProvider(tmp_path, fetcher=fetch, clock=lambda: now)


def test_parsers() -> None:
    rate, as_of = parse_ecb(ECB_XML, "INR")
    assert rate == Decimal("93.928571") and as_of == date(2026, 11, 10)
    with pytest.raises(ValueError, match="no USD/XYZ"):
        parse_ecb(ECB_XML, "XYZ")
    rate, as_of = parse_yahoo(yahoo_payload(93.918, NOW), "INR")
    assert rate == Decimal("93.918") and as_of == NOW.date()
    with pytest.raises(ValueError):
        parse_yahoo(yahoo_payload(93.9, NOW, currency="USD"), "INR")
    with pytest.raises(ValueError):
        parse_yahoo(yahoo_payload(-1, NOW), "INR")


def test_ibkr_rate_wins_without_network(tmp_path: Path) -> None:
    fetch = Fetcher({})
    q = provider(tmp_path, fetch).usd_rate("inr", ibkr_rate=Decimal("88.5"))
    assert (q.rate, q.source, q.currency) == (Decimal("88.5"), "ibkr", "INR") and fetch.calls == []
    assert provider(tmp_path, fetch).usd_rate("USD").rate == 1


def test_ecb_fallback_cached_with_provenance(tmp_path: Path) -> None:
    fetch = Fetcher({ECB_DAILY_URL: ECB_XML})
    q = provider(tmp_path, fetch).usd_rate("INR")
    assert q.source == "ecb" and q.as_of == date(2026, 11, 10) and q.url == ECB_DAILY_URL
    cached = json.loads((tmp_path / "USD_INR.json").read_text())
    assert cached["source"] == "ecb" and cached["rate"] == "93.928571" and cached["fetched_at"] == NOW.isoformat()
    # Within refresh_after: reused without network.
    again = Fetcher({})
    assert provider(tmp_path, again, NOW + timedelta(hours=1)).usd_rate("INR").rate == q.rate
    assert again.calls == []


def test_yahoo_used_when_ecb_fails(tmp_path: Path) -> None:
    fetch = Fetcher({ECB_DAILY_URL: OSError("ecb down"), YAHOO: yahoo_payload(93.918, NOW)})
    q = provider(tmp_path, fetch).usd_rate("INR")
    assert q.source == "yahoo" and q.rate == Decimal("93.918") and len(fetch.calls) == 2


def test_stale_sources_rejected_and_clear_error(tmp_path: Path) -> None:
    old = NOW - timedelta(days=9)
    fetch = Fetcher({ECB_DAILY_URL: ECB_XML.replace(b"2026-11-10", b"2026-11-01"), YAHOO: yahoo_payload(90, old)})
    with pytest.raises(FxRateUnavailableError) as info:
        provider(tmp_path, fetch).usd_rate("INR")
    text = str(info.value)
    assert "ibkr: no ExchangeRate" in text and "ecb: rate dated 2026-11-01" in text and "yahoo: rate dated" in text


def test_stale_cache_used_only_within_bound(tmp_path: Path) -> None:
    provider(tmp_path, Fetcher({ECB_DAILY_URL: ECB_XML})).usd_rate("INR")
    offline = Fetcher({})
    q = provider(tmp_path, offline, NOW + timedelta(days=2)).usd_rate("INR")
    assert q.source == "ecb (cached)" and len(offline.calls) == 2
    with pytest.raises(FxRateUnavailableError, match="cache: ecb rate dated 2026-11-10"):
        provider(tmp_path, offline, NOW + timedelta(days=7)).usd_rate("INR")


def test_no_sources_no_cache(tmp_path: Path) -> None:
    with pytest.raises(FxRateUnavailableError, match="ecb: OSError"):
        provider(tmp_path, Fetcher({})).usd_rate("INR")
