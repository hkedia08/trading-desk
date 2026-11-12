"""Tiingo end-of-day prices for U.S. stocks/ETFs, including delisted tickers (optional; needs a free API key).

Endpoint: ``https://api.tiingo.com/tiingo/daily/<ticker>/prices?startDate=&endDate=`` with the token in an
``Authorization: Token ...`` header (never in the URL, so it cannot leak into logs or error messages).
Each row has the raw ``open/high/low/close/volume``, Tiingo's split- and dividend-adjusted ``adj*`` fields,
``divCash`` (cash per share on the ex-date, in the shares of that date) and ``splitFactor``.

Mapped to the bar contract like Yahoo: ``open/high/low/close/volume`` split-adjusted (``Close`` convention
of the research), ``adj_close`` = Tiingo ``adjClose`` (basis ``provider_split_dividend_adjusted``), and the
events as :class:`CorporateAction` (dividends restated per post-split share, as Yahoo states them).

Free-tier limits (2026): 50 requests/hour, 1,000/day, 500 unique symbols/month. The client therefore
spaces requests, stops on 401/403/429 (circuit breaker, no retries around a refusal) and enforces a
per-process request budget (``max_requests``); the budget surfaces as ``TransientSourceError`` so a
fallback chain simply moves on.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import date, datetime
from typing import Any
from urllib.parse import quote

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import CalendarRegistry
from ..corporate_actions import DIVIDEND, SPLIT, CorporateAction
from ..errors import DataUnavailableError, SchemaError, TransientSourceError
from ..frames import BASIS_TOTAL_RETURN
from ..http import REFUSED_STATUSES, TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .base import BaseProvider, FetchResult, utc_now

TIINGO_PRICES_URL = "https://api.tiingo.com/tiingo/daily/{ticker}/prices"
TIINGO_META_URL = "https://api.tiingo.com/tiingo/daily/{ticker}"
REQUIRED_FIELDS = ("date", "open", "high", "low", "close", "volume", "adjClose", "divCash", "splitFactor")


def tiingo_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="tiingo", min_interval=1.0, timeout=30.0,
        default_headers={"Accept": "application/json", "Content-Type": "application/json"},
        retry=RetryPolicy(max_attempts=3, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=REFUSED_STATUSES),
    )
    options.update(overrides)
    return HttpClient(**options)


def tiingo_ticker(instrument: Instrument | str) -> str:
    symbol = instrument.symbol if isinstance(instrument, Instrument) else str(instrument)
    return symbol.strip().upper().replace(".", "-").replace("/", "-")


def decode_prices(payload: Any, symbol: str) -> tuple[pd.DataFrame, list[CorporateAction]]:
    """Tiingo price rows -> (split-adjusted bar frame with ``adj_close``, corporate actions)."""
    if isinstance(payload, Mapping) and payload.get("detail"):
        raise DataUnavailableError(f"Tiingo: {payload['detail']}")
    if not isinstance(payload, list):
        raise SchemaError(f"Tiingo prices for {symbol}: expected a JSON list, got {type(payload).__name__}")
    if not payload:
        raise DataUnavailableError(f"Tiingo returned no prices for {symbol}")
    rows = []
    for row in payload:
        if not isinstance(row, Mapping) or not all(k in row for k in REQUIRED_FIELDS):
            raise SchemaError(f"Tiingo price row for {symbol} lacks {REQUIRED_FIELDS}: {str(row)[:160]}")
        rows.append(row)
    frame = pd.DataFrame(rows)
    # Tiingo stamps each session as midnight UTC of the exchange date: keep the calendar date as is.
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame["date"].astype(str).str[:10]), name="date")
    numeric = frame[["open", "high", "low", "close", "volume", "adjClose", "divCash", "splitFactor"]].apply(
        pd.to_numeric, errors="coerce").astype("float64")
    numeric = numeric.loc[~numeric.index.duplicated(keep="last")].sort_index()
    split = numeric["splitFactor"].where(numeric["splitFactor"] > 0, 1.0).fillna(1.0)
    # Cumulative multiplier of splits strictly after each date (the ex-date row carries its factor).
    later = split.iloc[::-1].cumprod().iloc[::-1].shift(-1).fillna(1.0)
    out = pd.DataFrame({"open": numeric["open"] / later, "high": numeric["high"] / later,
                        "low": numeric["low"] / later, "close": numeric["close"] / later,
                        "adj_close": numeric["adjClose"], "volume": numeric["volume"] * later},
                       index=numeric.index)
    actions: list[CorporateAction] = []
    for stamp, factor in split.items():
        if factor != 1.0 and math.isfinite(factor):
            actions.append(CorporateAction(symbol, stamp.date(), SPLIT, float(factor), "tiingo"))
    for stamp, cash in numeric["divCash"].items():
        if cash > 0:
            actions.append(CorporateAction(symbol, stamp.date(), DIVIDEND, float(cash / later.loc[stamp]), "tiingo"))
    return out, sorted(actions, key=lambda a: (a.ex_date, a.kind))


class TiingoProvider(BaseProvider):
    """U.S. EOD bars from Tiingo (incl. delisted tickers). Construct only when a key is configured."""

    name = "tiingo"
    markets = frozenset({Market.US})

    def __init__(self, api_key: str, http: HttpClient | None = None, *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now, max_requests: int = 45) -> None:
        if not api_key:
            raise ValueError("TiingoProvider needs an API key (TS_TIINGO_API_KEY or keyring 'tiingo')")
        super().__init__(calendars=calendars, now_fn=now_fn)
        self.http = http or tiingo_http()
        self._auth = {"Authorization": f"Token {api_key}"}
        self.max_requests = max_requests
        self.requests_made = 0

    def __repr__(self) -> str:  # never show the key
        return f"TiingoProvider(requests_made={self.requests_made}, max_requests={self.max_requests})"

    def _get(self, url: str, params: Mapping[str, Any] | None = None) -> Any:
        if self.requests_made >= self.max_requests:
            raise TransientSourceError(f"tiingo: request budget of {self.max_requests} per run exhausted "
                                       "(free tier: 50/hour); remaining symbols use the next source")
        self.requests_made += 1
        return self.http.get(url, params=params, headers=self._auth)

    def raw_history(self, ticker: str, start: date, end: date) -> tuple[Any, str, datetime]:
        url = TIINGO_PRICES_URL.format(ticker=quote(ticker, safe=""))
        params = {"startDate": start.isoformat(), "endDate": end.isoformat(), "format": "json",
                  "resampleFreq": "daily"}
        response = self._get(url, params)
        try:
            payload = response.json()
        except ValueError as exc:
            raise SchemaError(f"Tiingo returned non-JSON prices for {ticker}") from exc
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return payload, f"{url}?{query}", response.fetched_at

    def metadata(self, ticker: str) -> dict[str, Any]:
        response = self._get(TIINGO_META_URL.format(ticker=quote(ticker, safe="")))
        payload = response.json()
        if not isinstance(payload, dict):
            raise SchemaError(f"Tiingo metadata for {ticker} is not an object")
        return payload

    def _fetch(self, instrument: Instrument, start: date, end: date) -> FetchResult:
        ticker = tiingo_ticker(instrument)
        payload, url, fetched_at = self.raw_history(ticker, start, end)
        frame, actions = decode_prices(payload, ticker)
        actions = [CorporateAction(instrument.symbol, a.ex_date, a.kind, a.value, self.name) for a in actions]
        return FetchResult(frame, url, fetched_at, BASIS_TOTAL_RETURN, actions,
                           ["Tiingo EOD; OHLCV split-adjusted from splitFactor, adj_close = adjClose"],
                           {"tiingo_ticker": ticker})
