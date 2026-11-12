"""Alpaca market-data API (``data.alpaca.markets``) for U.S. daily bars - optional, data endpoints only.

Uses paper-account keys (``TS_ALPACA_KEY_ID`` / ``TS_ALPACA_SECRET_KEY`` or the keyring entries
``alpaca_key_id`` / ``alpaca_secret_key``) as ``APCA-API-KEY-ID`` / ``APCA-API-SECRET-KEY`` headers. Only
``GET /v2/stocks/{symbol}/bars`` is called: this module cannot place orders or touch an account.

Two requests per symbol: ``adjustment=split`` for OHLCV (the research ``Close`` convention) and
``adjustment=all`` for ``adj_close`` (splits + dividends). Alpaca publishes no per-event feed with the
bars, so the basis is ``provider_split_dividend_adjusted_no_events`` and corporate actions are ``None``.
``feed=sip`` (consolidated volume) is the default; the free plan serves SIP history older than 15 minutes,
which covers completed sessions. HTTP 401/403/429 stop the client (circuit breaker).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import CalendarRegistry
from ..errors import DataUnavailableError, SchemaError
from ..frames import BASIS_TOTAL_RETURN_NO_EVENTS
from ..http import REFUSED_STATUSES, TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .base import BaseProvider, FetchResult, utc_now

ALPACA_DATA_URL = "https://data.alpaca.markets"
ALPACA_BARS_URL = ALPACA_DATA_URL + "/v2/stocks/{symbol}/bars"


def alpaca_data_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="alpaca_data", min_interval=0.35, timeout=30.0, default_headers={"Accept": "application/json"},
        retry=RetryPolicy(max_attempts=3, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=REFUSED_STATUSES),
    )
    options.update(overrides)
    return HttpClient(**options)


def decode_bars(pages: list[Any], symbol: str) -> pd.DataFrame:
    rows: list[Mapping[str, Any]] = []
    for page in pages:
        if not isinstance(page, Mapping) or "bars" not in page:
            raise SchemaError(f"Alpaca bars for {symbol}: unexpected payload {str(page)[:160]}")
        for bar in page["bars"] or []:
            if not isinstance(bar, Mapping) or not {"t", "o", "h", "l", "c", "v"} <= set(bar):
                raise SchemaError(f"Alpaca bar for {symbol} malformed: {str(bar)[:160]}")
            rows.append(bar)
    if not rows:
        raise DataUnavailableError(f"Alpaca returned no bars for {symbol}")
    frame = pd.DataFrame(rows)
    stamps = pd.to_datetime(frame["t"], utc=True).dt.tz_convert("America/New_York").dt.normalize()
    out = pd.DataFrame({"open": frame["o"], "high": frame["h"], "low": frame["l"], "close": frame["c"],
                        "volume": frame["v"]}).apply(pd.to_numeric, errors="coerce").astype("float64")
    out.index = pd.DatetimeIndex(stamps.dt.tz_localize(None), name="date")
    return out.loc[~out.index.duplicated(keep="last")].sort_index()


class AlpacaDataProvider(BaseProvider):
    """U.S. daily bars from the Alpaca market-data API. Construct only when both keys are configured."""

    name = "alpaca_data"
    markets = frozenset({Market.US})

    def __init__(self, key_id: str, secret_key: str, http: HttpClient | None = None, *,
                 calendars: CalendarRegistry | None = None, now_fn: Callable[[], datetime] = utc_now,
                 feed: str = "sip", max_pages: int = 10) -> None:
        if not key_id or not secret_key:
            raise ValueError("AlpacaDataProvider needs TS_ALPACA_KEY_ID and TS_ALPACA_SECRET_KEY (or keyring)")
        super().__init__(calendars=calendars, now_fn=now_fn)
        self.http = http or alpaca_data_http()
        self._auth = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key}
        self.feed = feed
        self.max_pages = max_pages

    def __repr__(self) -> str:  # never show keys
        return f"AlpacaDataProvider(feed={self.feed!r})"

    def _pages(self, symbol: str, start: date, end: date, adjustment: str) -> tuple[list[Any], str, datetime]:
        url = ALPACA_BARS_URL.format(symbol=quote(symbol, safe=""))
        params: dict[str, Any] = {
            "timeframe": "1Day", "adjustment": adjustment, "feed": self.feed, "limit": 10000,
            "start": datetime.combine(start, time(0), UTC).isoformat().replace("+00:00", "Z"),
            "end": datetime.combine(end + timedelta(days=1), time(0), UTC).isoformat().replace("+00:00", "Z")}
        pages: list[Any] = []
        fetched = self.now_fn()
        for _ in range(self.max_pages):
            response = self.http.get(url, params=params, headers=self._auth)
            fetched = response.fetched_at
            try:
                payload = response.json()
            except ValueError as exc:
                raise SchemaError(f"Alpaca returned non-JSON bars for {symbol}") from exc
            pages.append(payload)
            token = payload.get("next_page_token") if isinstance(payload, Mapping) else None
            if not token:
                break
            params = {**params, "page_token": token}
        query = "&".join(f"{k}={v}" for k, v in params.items() if k != "page_token")
        return pages, f"{url}?{query}", fetched

    def _fetch(self, instrument: Instrument, start: date, end: date) -> FetchResult:
        symbol = instrument.symbol.strip().upper().replace("-", ".")
        split_pages, url, fetched = self._pages(symbol, start, end, "split")
        all_pages, _, _ = self._pages(symbol, start, end, "all")
        frame = decode_bars(split_pages, symbol)
        total = decode_bars(all_pages, symbol)["close"]
        frame["adj_close"] = total.reindex(frame.index)
        return FetchResult(frame, url, fetched, BASIS_TOTAL_RETURN_NO_EVENTS, None,
                           [f"Alpaca {self.feed} bars; OHLCV adjustment=split, adj_close from adjustment=all"],
                           {"alpaca_symbol": symbol, "feed": self.feed})
