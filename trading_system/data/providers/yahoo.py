"""Yahoo Finance v8 chart provider for NSE (``.NS``) and US listings. No credentials.

Proven research checks are kept: daily granularity must be ``1d``, the series
must not be silently downsampled, ``adjclose`` must exist (total returns are
never fabricated), and unadjusted split jumps are corrected only when they
match an announced split ratio.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import ET, IST, CalendarRegistry
from ..corporate_actions import CorporateAction, adjust_verified_splits, parse_yahoo_events
from ..errors import DataUnavailableError, SchemaError
from ..frames import BASIS_TOTAL_RETURN
from ..http import HttpClient, RetryPolicy
from .base import BaseProvider, FetchResult, utc_now

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"


def yahoo_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="yahoo", min_interval=0.25, timeout=20.0, user_agent="Mozilla/5.0",
        retry=RetryPolicy(max_attempts=5, retry_statuses=frozenset({408, 425, 429, 500, 502, 503, 504}),
                          deny_statuses=frozenset({403})),
    )
    options.update(overrides)
    return HttpClient(**options)


def yahoo_symbol(instrument: Instrument) -> str:
    symbol = instrument.symbol.strip().upper()
    if symbol.startswith("^") or (instrument.market is Market.IN and symbol.endswith((".NS", ".BO"))):
        return symbol
    if instrument.market is Market.IN:
        suffix = ".BO" if instrument.exchange.upper() in {"BSE", "BOM"} else ".NS"
        return symbol + suffix
    return symbol.replace(".", "-").replace("/", "-")


def decode_chart(result: dict[str, Any], market: Market) -> tuple[pd.DataFrame, list[CorporateAction]]:
    """Decode one ``chart.result[0]`` into a raw bar frame + corporate actions."""
    tz = IST if market is Market.IN else ET
    meta = result.get("meta", {})
    if meta.get("dataGranularity") != "1d":
        raise SchemaError(f"Non-daily Yahoo history (granularity={meta.get('dataGranularity')!r}).")
    timestamps = result.get("timestamp") or []
    quotes = (result.get("indicators", {}).get("quote") or [{}])[0]
    adjclose = (result.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose")
    if not timestamps:
        raise DataUnavailableError("Yahoo returned no timestamps.")
    if not adjclose:
        raise SchemaError("Yahoo adjusted closes missing; refusing to fabricate total returns.")
    columns = {"open": quotes.get("open"), "high": quotes.get("high"), "low": quotes.get("low"),
               "close": quotes.get("close"), "volume": quotes.get("volume"), "adj_close": adjclose}
    for name, values in columns.items():
        if values is None or len(values) != len(timestamps):
            raise SchemaError(f"Yahoo series '{name}' length does not match timestamps.")
    dates = pd.to_datetime(timestamps, unit="s", utc=True).tz_convert(tz).normalize().tz_localize(None)
    frame = pd.DataFrame(columns, index=pd.DatetimeIndex(dates, name="date")).astype("float64")
    frame = frame.dropna(how="all", subset=["open", "high", "low", "close"])
    frame = frame.loc[~frame.index.duplicated(keep="last")].sort_index()
    if len(frame) > 2 and pd.Series(frame.index).diff().dt.days.median() > 4:
        raise SchemaError("Yahoo downsampled the requested daily history.")
    symbol = str(meta.get("symbol", ""))
    actions = parse_yahoo_events(symbol, result.get("events"), tz)
    return frame, actions


class YahooProvider(BaseProvider):
    name = "yahoo"

    def __init__(self, http: HttpClient | None = None, *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now) -> None:
        super().__init__(calendars=calendars, now_fn=now_fn)
        self.http = http or yahoo_http()

    def _request(self, instrument: Instrument, start: date, end: date) -> tuple[dict[str, Any], str, datetime]:
        symbol = yahoo_symbol(instrument)
        period1 = int(datetime.combine(start - timedelta(days=3), datetime.min.time(), timezone.utc).timestamp())
        period2 = int(datetime.combine(end + timedelta(days=2), datetime.min.time(), timezone.utc).timestamp())
        url = YAHOO_CHART_URL.format(symbol=quote(symbol, safe=""))
        params = {"period1": period1, "period2": period2, "interval": "1d",
                  "events": "div,splits", "includeAdjustedClose": "true"}
        response = self.http.get(url, params=params)
        try:
            chart = response.json()["chart"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SchemaError(f"Yahoo returned a non-chart payload for {symbol}.") from exc
        if chart.get("error"):
            raise DataUnavailableError(f"Yahoo chart error for {symbol}: {chart['error']}")
        results = chart.get("result") or []
        if not results:
            raise DataUnavailableError(f"Yahoo returned no chart result for {symbol}.")
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return results[0], f"{url}?{query}", response.fetched_at

    def _fetch(self, instrument: Instrument, start: date, end: date) -> FetchResult:
        result, url, fetched_at = self._request(instrument, start, end)
        frame, actions = decode_chart(result, instrument.market)
        actions = [CorporateAction(instrument.symbol, a.ex_date, a.kind, a.value, self.name) for a in actions]
        corrected, corrections = adjust_verified_splits(frame, actions)
        notes = [f"corrected unadjusted split on {c['date']} (factor {c['price_factor']:.6g})" for c in corrections]
        return FetchResult(corrected, url, fetched_at, BASIS_TOTAL_RETURN, actions, notes,
                           {"yahoo_symbol": yahoo_symbol(instrument), "split_corrections": corrections})

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]:
        result, _, _ = self._request(instrument, start, end)
        _, actions = decode_chart(result, instrument.market)
        return [CorporateAction(instrument.symbol, a.ex_date, a.kind, a.value, self.name)
                for a in actions if start <= a.ex_date <= end]
