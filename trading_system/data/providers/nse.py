"""NSE official end-of-day data from the public bhavcopy archive (no credentials).

``sec_bhavdata_full_DDMMYYYY.csv`` is the authoritative unadjusted daily OHLCV
for every cash-market security. The archive answers HTTP 200 with a *previous*
session's file for holidays, so the embedded ``DATE1`` must equal the requested
date or the file is rejected (verified for 2024-2026 during development). HTTP
403/429 stops all NSE requests - no bypassing.
"""

from __future__ import annotations

import csv
import io
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import CalendarRegistry
from ..errors import AccessDeniedError, DataError, DataNotYetPublishedError, DataUnavailableError, SchemaError
from ..frames import BASIS_UNADJUSTED
from ..http import HttpClient, RetryPolicy
from ..store import DocumentCache, MemoryDocumentCache
from .base import BaseProvider, FetchResult, utc_now

NSE_ARCHIVES = "https://nsearchives.nseindia.com"
BHAVCOPY_URL = NSE_ARCHIVES + "/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv"
NSE_HEADERS = {"Accept": "*/*", "Referer": "https://www.nseindia.com/"}
EQUITY_SERIES: tuple[str, ...] = ("EQ", "BE")
REQUIRED_COLUMNS = {"SYMBOL", "SERIES", "DATE1", "OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE",
                    "TTL_TRD_QNTY", "TURNOVER_LACS"}
_NUMERIC = {"PREV_CLOSE": "prev_close", "OPEN_PRICE": "open", "HIGH_PRICE": "high", "LOW_PRICE": "low",
            "LAST_PRICE": "last", "CLOSE_PRICE": "close", "AVG_PRICE": "avg_price", "TTL_TRD_QNTY": "volume",
            "TURNOVER_LACS": "turnover_lacs", "NO_OF_TRADES": "trades", "DELIV_QTY": "delivery_qty",
            "DELIV_PER": "delivery_pct"}


def nse_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="nse", min_interval=0.5, timeout=20.0, user_agent="Mozilla/5.0", default_headers=NSE_HEADERS,
        retry=RetryPolicy(max_attempts=3, retry_statuses=frozenset({408, 425, 500, 502, 503, 504}),
                          deny_statuses=frozenset({403, 429})),
    )
    options.update(overrides)
    return HttpClient(**options)


def parse_bhavcopy(text: str, expected: date) -> pd.DataFrame:
    """Parse a full bhavcopy into a whole-market frame; rejects wrong-date (holiday) files."""
    if text.startswith("PK\x03\x04"):
        raise SchemaError(f"NSE archived the {expected} bhavcopy as a zip/XLSX file; not parsed.")
    if "<html" in text[:300].lower():
        raise SchemaError(f"NSE served HTML instead of the {expected} bhavcopy.")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in reader]
    if not rows or not rows[0].keys() >= REQUIRED_COLUMNS:
        raise SchemaError(f"Invalid bhavcopy schema for {expected}.")
    embedded = {row["DATE1"] for row in rows}
    try:
        dates = {datetime.strptime(value, "%d-%b-%Y").replace(tzinfo=UTC).date() for value in embedded}
    except ValueError as exc:
        raise SchemaError(f"Unparseable DATE1 in bhavcopy for {expected}: {sorted(embedded)[:3]}") from exc
    if dates != {expected}:
        raise DataUnavailableError(
            f"NSE archive returned a bhavcopy for {', '.join(str(d) for d in sorted(dates))} when {expected} was"
            " requested (no session)."
        )
    frame = pd.DataFrame(rows)
    out = pd.DataFrame({"symbol": frame["SYMBOL"], "series": frame["SERIES"]})
    for source, target in _NUMERIC.items():
        if source in frame.columns:
            out[target] = pd.to_numeric(frame[source].replace({"-": None, "": None}), errors="coerce")
    out["traded_value"] = out["turnover_lacs"] * 100_000.0
    out["date"] = pd.Timestamp(expected)
    return out


class NseBhavcopyProvider(BaseProvider):
    """Unadjusted official OHLCV for NSE EQ/BE series (``adj_close == close``).

    Per session the daily ``sec_bhavdata_full`` file is used; when it is missing or unreadable (e.g. the
    2022-08-08 XLSX quirk, or published later than the cash-market archive) the official CM archive
    (UDiFF, legacy before 2024-07-08; ``archive``) is tried. Which file served each bar is recorded in
    ``provenance.extra["session_sources"]``. Parsed sessions are kept in a compact per-session index of
    EQ/BE rows so a full lookback over many symbols parses every file once.
    """

    name = "nse_bhavcopy"
    markets = frozenset({Market.IN})

    def __init__(self, http: HttpClient | None = None, *, documents: DocumentCache | None = None,
                 calendars: CalendarRegistry | None = None, now_fn: Callable[[], datetime] = utc_now,
                 series: Iterable[str] = EQUITY_SERIES, session_cache_size: int = 260,
                 archive: Any | None = None, index_cache_size: int = 520) -> None:
        super().__init__(calendars=calendars, now_fn=now_fn)
        self.http = http or nse_http()
        self.documents: DocumentCache = documents if documents is not None else MemoryDocumentCache()
        self.series = tuple(series)
        self._sessions: OrderedDict[date, pd.DataFrame] = OrderedDict()
        self.session_cache_size = session_cache_size
        self._unavailable: dict[date, str] = {}
        self.archive = archive
        self.index_cache_size = index_cache_size
        self._index: OrderedDict[date, tuple[pd.DataFrame, str]] = OrderedDict()
        self.session_origin: dict[date, str] = {}

    def _from_archive(self, d: date) -> pd.DataFrame | None:
        """Official CM archive (UDiFF/legacy) mapped to the ``sec_bhavdata_full`` schema, or None."""
        if self.archive is None:
            return None
        try:
            frame = self.archive.session(d)
        except AccessDeniedError:
            raise
        except DataError:
            return None
        out = pd.DataFrame({"symbol": frame["symbol"], "series": frame["series"]})
        for column in ("prev_close", "open", "high", "low", "last", "close", "volume", "traded_value", "trades"):
            if column in frame.columns:
                out[column] = pd.to_numeric(frame[column], errors="coerce")
        out["turnover_lacs"] = out["traded_value"] / 100_000.0
        out["date"] = pd.Timestamp(d)
        fmt = str(getattr(self.archive, "sources", {}).get(d, {}).get("format", "archive"))
        self.session_origin[d] = f"cm_archive_{fmt}"
        return out.reset_index(drop=True)

    def session_table(self, d: date, *, keep: bool = True) -> pd.DataFrame:
        """Whole-market bhavcopy for one completed session (cached once validated; ``keep=False`` skips the
        in-memory full-table cache, used when only the compact per-symbol index is needed)."""
        if d in self._sessions:
            self._sessions.move_to_end(d)
            return self._sessions[d]
        if d in self._unavailable:
            raise DataUnavailableError(self._unavailable[d])
        calendar = self.calendar(Market.IN)
        if not calendar.is_session(d):
            raise DataUnavailableError(f"{d} is not an NSE session.")
        if not calendar.is_session_complete(d, self.now_fn()):
            raise DataNotYetPublishedError(f"{d} is not a completed NSE session.")
        key = f"sec_bhavdata_full/{d.isoformat()}"
        cached = self.documents.get_document(self.name, key)
        if cached is not None:
            table = parse_bhavcopy(cached.text, d)
            self.session_origin[d] = "sec_bhavdata_full"
        else:
            table = None
            errors: list[str] = []
            # The archive occasionally files a session under the next day's name (2021-11-04 Muhurat).
            for candidate in (d, d + timedelta(days=1)):
                url = BHAVCOPY_URL.format(d=candidate)
                try:
                    response = self.http.get(url)
                    table = parse_bhavcopy(response.text, d)
                except AccessDeniedError:
                    raise
                except (DataUnavailableError, SchemaError) as exc:
                    errors.append(f"{url}: {exc}")
                    continue
                self.documents.put_document(self.name, key, url, response.content, response.fetched_at)
                self.session_origin[d] = "sec_bhavdata_full"
                break
            if table is None:
                table = self._from_archive(d)
            if table is None:
                message = f"No valid NSE bhavcopy for {d}: " + " | ".join(errors)
                # Only remember absence once the file is overdue by a day; today's bhavcopy is
                # published hours after the close and must be retried.
                if self.now_fn() - calendar.session_close(d) > timedelta(days=1):
                    self._unavailable[d] = message
                    raise DataUnavailableError(message)
                raise DataNotYetPublishedError(message)
        if keep:
            self._sessions[d] = table
            while len(self._sessions) > self.session_cache_size:
                self._sessions.popitem(last=False)
        return table

    def _session_index(self, d: date) -> tuple[pd.DataFrame, str]:
        """EQ/BE rows of one session indexed by symbol (preferred series first) + which file served it."""
        if d in self._index:
            self._index.move_to_end(d)
            return self._index[d]
        table = self.session_table(d, keep=False)
        eligible = table.loc[table["series"].isin(self.series), ["symbol", "series", "open", "high", "low",
                                                                "close", "volume"]]
        rank = eligible["series"].map({s: i for i, s in enumerate(self.series)})
        compact = (eligible.assign(_rank=rank).sort_values(["symbol", "_rank"], kind="stable")
                   .drop_duplicates("symbol").drop(columns="_rank").set_index("symbol"))
        entry = (compact, self.session_origin.get(d, "sec_bhavdata_full"))
        self._index[d] = entry
        while len(self._index) > self.index_cache_size:
            self._index.popitem(last=False)
        return entry

    def market_snapshot(self, d: date, series: Iterable[str] | None = None) -> pd.DataFrame:
        """EQ/BE rows indexed by symbol with series, close, volume, traded_value (INR) - liquidity input."""
        allowed = tuple(series or self.series)
        table = self.session_table(d)
        eligible = table.loc[table["series"].isin(allowed)]
        if eligible["symbol"].duplicated().any():
            duplicates = sorted(eligible.loc[eligible["symbol"].duplicated(), "symbol"])[:5]
            raise SchemaError(f"Duplicate {allowed} symbols in bhavcopy for {d}: {duplicates}")
        return eligible.set_index("symbol")

    def recent_snapshots(self, sessions: int, *, as_of: date | None = None) -> dict[date, pd.DataFrame]:
        """Most recent ``sessions`` completed snapshots (fails rather than returning fewer)."""
        calendar = self.calendar(Market.IN)
        day = as_of or calendar.last_completed_session(self.now_fn())
        if not calendar.is_session(day):
            day = calendar.previous_session(day)
        out: dict[date, pd.DataFrame] = {}
        while len(out) < sessions:
            out[day] = self.market_snapshot(day)
            day = calendar.previous_session(day)
        return out

    def _fetch(self, instrument: Instrument, start: date, end: date) -> FetchResult:
        calendar = self.calendar(Market.IN)
        symbol = instrument.symbol.strip().upper().removesuffix(".NS")
        rows: list[dict[str, Any]] = []
        missing: list[str] = []
        origins: dict[str, int] = {}
        latest_fetch: datetime | None = None
        for day in calendar.sessions(start, end):
            try:
                index, origin = self._session_index(day)
            except DataUnavailableError as exc:
                missing.append(f"{day}: {exc}")
                continue
            if symbol not in index.index:
                continue
            row = index.loc[symbol]
            rows.append({"date": pd.Timestamp(day), "open": row["open"], "high": row["high"], "low": row["low"],
                         "close": row["close"], "adj_close": row["close"], "volume": row["volume"],
                         "series": row["series"]})
            origins[origin] = origins.get(origin, 0) + 1
            doc = self.documents.get_document(self.name, f"sec_bhavdata_full/{day.isoformat()}") \
                if origin == "sec_bhavdata_full" else None
            if doc is not None and (latest_fetch is None or doc.fetched_at > latest_fetch):
                latest_fetch = doc.fetched_at
        if not rows:
            raise DataUnavailableError(f"No NSE bhavcopy rows for {symbol} in [{start}, {end}].")
        frame = pd.DataFrame(rows).set_index("date")
        series_seen = sorted(set(frame.pop("series")))
        notes = ["unadjusted official prices; adj_close equals close (no corporate-action adjustment)"]
        if missing:
            notes.append(f"{len(missing)} session file(s) unavailable")
        if set(origins) - {"sec_bhavdata_full"}:
            notes.append("some sessions from the official CM archive: "
                         + ", ".join(f"{k}={v}" for k, v in sorted(origins.items())))
        return FetchResult(frame, BHAVCOPY_URL.replace("{d:%d%m%Y}", "<DDMMYYYY>"),
                           latest_fetch or self.now_fn(), BASIS_UNADJUSTED, None, notes,
                           {"series": series_seen, "unavailable_sessions": missing, "session_sources": origins})
