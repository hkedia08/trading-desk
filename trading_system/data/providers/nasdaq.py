"""Nasdaq.com public historical-quotes endpoint: free US fallback (no credentials).

Stooq was evaluated first but now answers CSV requests with a JavaScript
proof-of-work page; that is an access control and is not bypassed.

Nasdaq rows are strings (``"$342.37"``, ``"44,703,810"``, ``MM/DD/YYYY``) with
no dividend-adjusted series, so ``adj_close == close`` and the basis is marked
``provider_adjusted_unverified``. Use it to keep US data flowing / reconcile
closes, not as a total-return source.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import CalendarRegistry
from ..errors import DataUnavailableError, SchemaError
from ..frames import BASIS_PROVIDER_ADJUSTED
from ..http import HttpClient, RetryPolicy
from .base import BaseProvider, FetchResult, utc_now

NASDAQ_HISTORICAL_URL = "https://api.nasdaq.com/api/quote/{symbol}/historical"
NASDAQ_HEADERS = {"Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
                  "Referer": "https://www.nasdaq.com/"}
ASSET_CLASSES: tuple[str, ...] = ("stocks", "etf")


def nasdaq_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="nasdaq", min_interval=0.5, timeout=20.0,
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64)", default_headers=NASDAQ_HEADERS,
        retry=RetryPolicy(max_attempts=4, deny_statuses=frozenset({403})),
    )
    options.update(overrides)
    return HttpClient(**options)


def _number(text: Any) -> float:
    cleaned = str(text).replace("$", "").replace(",", "").strip()
    if cleaned in {"", "N/A", "--"}:
        return float("nan")
    return float(cleaned)


def decode_nasdaq(payload: dict[str, Any]) -> pd.DataFrame | None:
    """Return a raw bar frame, or ``None`` when the payload has no data (wrong asset class)."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not data:
        return None
    rows = ((data.get("tradesTable") or {}).get("rows")) or []
    if not rows:
        return None
    try:
        # Session dates are deliberately naive here; the frame normaliser assigns the market's index semantics.
        records = [{"date": datetime.strptime(row["date"], "%m/%d/%Y"), "open": _number(row["open"]),  # noqa: DTZ007
                    "high": _number(row["high"]), "low": _number(row["low"]), "close": _number(row["close"]),
                    "volume": _number(row["volume"])} for row in rows]
    except (KeyError, ValueError) as exc:
        raise SchemaError(f"Unexpected Nasdaq historical row format: {exc}") from exc
    frame = pd.DataFrame(records).set_index("date").sort_index()
    frame["adj_close"] = frame["close"]
    return frame


def nasdaq_symbol(instrument: Instrument) -> str:
    return instrument.symbol.strip().upper().replace("-", ".").replace("/", ".")


class NasdaqProvider(BaseProvider):
    name = "nasdaq"
    markets = frozenset({Market.US})

    def __init__(self, http: HttpClient | None = None, *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now) -> None:
        super().__init__(calendars=calendars, now_fn=now_fn)
        self.http = http or nasdaq_http()

    def _fetch(self, instrument: Instrument, start: date, end: date) -> FetchResult:
        symbol = nasdaq_symbol(instrument)
        url = NASDAQ_HISTORICAL_URL.format(symbol=quote(symbol, safe="."))
        # Nasdaq treats todate as inclusive; pad so a late-published bar is not cut off.
        base = {"fromdate": start.isoformat(), "todate": (end + timedelta(days=1)).isoformat(), "limit": 9999}
        for asset_class in ASSET_CLASSES:
            params = {"assetclass": asset_class, **base}
            response = self.http.get(url, params=params)
            try:
                payload = response.json()
            except ValueError as exc:
                raise SchemaError(f"Nasdaq returned non-JSON for {symbol}.") from exc
            frame = decode_nasdaq(payload)
            if frame is not None:
                query = "&".join(f"{k}={v}" for k, v in params.items())
                return FetchResult(frame, f"{url}?{query}", response.fetched_at, BASIS_PROVIDER_ADJUSTED, None,
                                   ["adj_close equals close; dividends not adjusted"],
                                   {"asset_class": asset_class})
        raise DataUnavailableError(f"Nasdaq has no historical data for {symbol} in [{start}, {end}].")
