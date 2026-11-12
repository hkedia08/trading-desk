"""India total-return benchmarks: official Nifty TRI when niftyindices.com serves it, else an estimate.

* Official: ``POST https://www.niftyindices.com/Backpage.aspx/getTotalReturnIndexString`` with
  ``{"cinfo": "{'name':'NIFTY 50','startDate':'01-Jan-2024','endDate':'31-Jan-2024','indexName':'NIFTY 50'}"}``.
  **As of 2026-11-08 this endpoint redirects to ``/Sitefinity/Login``** (a login is now required), so
  the source is detected as refused (:class:`AccessDeniedError`) and never worked around.
* Fallback (no login): the official NSE daily index snapshot ``ind_close_all_DDMMYYYY.csv`` (NSE
  archives; every index's close, P/E, P/B and **dividend yield**). The total-return index is estimated as
  ``TRI_t = TRI_{t-1} * (P_t + P_{t-1} * DY_{t-1} / 100 * days / 365) / P_{t-1}`` - dividends accrued
  daily at the published trailing yield. It is labelled ``estimated_tri_from_official_price_and_yield``
  and must not be presented as the official TRI (typical drift is a few basis points a year because
  real dividends cluster around ex-dates).
"""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd

from trading_system.core.models import Market

from .calendars import CalendarRegistry, default_calendars
from .errors import AccessDeniedError, DataUnavailableError, SchemaError
from .http import REFUSED_STATUSES, TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .providers.nse import NSE_ARCHIVES, nse_http
from .store import DocumentCache, MemoryDocumentCache

log = logging.getLogger("trading_system.data.nifty_indices")

NIFTY_TRI_URL = "https://www.niftyindices.com/Backpage.aspx/getTotalReturnIndexString"
INDEX_SNAPSHOT_URLS = (NSE_ARCHIVES + "/content/indices/ind_close_all_{d:%d%m%Y}.csv",
                       "https://archives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv")
BENCHMARK_INDICES = ("NIFTY 50", "NIFTY 200", "NIFTY200 MOMENTUM 30")
BASIS_OFFICIAL_TRI = "official_tri"
BASIS_ESTIMATED_TRI = "estimated_tri_from_official_price_and_yield"


def nifty_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="niftyindices", min_interval=2.0, timeout=30.0, user_agent="Mozilla/5.0",
        default_headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                         "Content-Type": "application/json; charset=UTF-8", "X-Requested-With": "XMLHttpRequest",
                         "Referer": "https://www.niftyindices.com/reports/historical-data"},
        retry=RetryPolicy(max_attempts=2, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=REFUSED_STATUSES),
    )
    options.update(overrides)
    return HttpClient(**options)


def _norm(name: str) -> str:
    return " ".join(name.upper().split())


# --------------------------------------------------------------------------- official TRI


def parse_official_tri(content: bytes) -> pd.Series:
    head = content[:400].lstrip().lower()
    if head.startswith(b"<") or b"<html" in head:
        raise AccessDeniedError("niftyindices.com served an HTML page (login required) instead of TRI data")
    try:
        payload = json.loads(content.decode("utf-8-sig"))
        rows = json.loads(payload["d"]) if isinstance(payload, dict) and isinstance(payload.get("d"), str) \
            else payload.get("d") if isinstance(payload, dict) else payload
    except (ValueError, KeyError, TypeError) as exc:
        raise SchemaError(f"niftyindices TRI payload not understood: {exc}") from exc
    if isinstance(payload, dict) and "Message" in payload and "d" not in payload:
        raise AccessDeniedError(f"niftyindices refused the TRI request: {payload.get('Message')}")
    if not isinstance(rows, list):
        raise SchemaError("niftyindices TRI payload is not a list")
    values: dict[pd.Timestamp, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise SchemaError("niftyindices TRI row is not an object")
        date_key = next((k for k in row if "date" in k.lower()), None)
        value_key = next((k for k in row if "totalreturn" in k.lower().replace(" ", "") or k.upper() == "TRI"), None)
        if date_key is None or value_key is None:
            raise SchemaError(f"niftyindices TRI row lacks date/value columns: {sorted(row)}")
        stamp = pd.to_datetime(str(row[date_key]), format="mixed", dayfirst=True, errors="coerce")
        value = pd.to_numeric(str(row[value_key]).replace(",", ""), errors="coerce")
        if pd.isna(stamp) or pd.isna(value) or float(value) <= 0:
            raise SchemaError(f"niftyindices TRI row unparseable: {row}")
        values[pd.Timestamp(stamp).normalize()] = float(value)
    return pd.Series(values, dtype="float64").sort_index()


def fetch_official_tri(http: HttpClient, index_name: str, start: date, end: date) -> tuple[pd.Series, list[str]]:
    """Official TRI in <=1-year chunks; raises :class:`AccessDeniedError` when a login is demanded."""
    parts: list[pd.Series] = []
    urls: list[str] = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=364))
        cinfo = {"name": index_name, "startDate": f"{cursor:%d-%b-%Y}", "endDate": f"{chunk_end:%d-%b-%Y}",
                 "indexName": index_name}
        response = http.post(NIFTY_TRI_URL, data=json.dumps({"cinfo": json.dumps(cinfo)}))
        try:
            parts.append(parse_official_tri(response.content))
        except AccessDeniedError as exc:
            http.block(str(exc))
            raise
        urls.append(f"{NIFTY_TRI_URL} {cinfo}")
        cursor = chunk_end + timedelta(days=1)
    series = pd.concat(parts).sort_index() if parts else pd.Series(dtype="float64")
    return series.loc[~series.index.duplicated(keep="last")], urls


# --------------------------------------------------------------------------- NSE index snapshots


def parse_index_snapshot(text: str, expected: date) -> pd.DataFrame:
    """``ind_close_all_DDMMYYYY.csv`` -> rows indexed by normalized index name (close, div_yield, pe, pb)."""
    body = text.lstrip("\ufeff")
    if "<html" in body[:400].lower():
        raise SchemaError(f"NSE served HTML instead of the {expected} index snapshot")
    reader = csv.DictReader(io.StringIO(body))
    fields = {(f or "").strip() for f in reader.fieldnames or []}
    required = {"Index Name", "Index Date", "Closing Index Value", "Div Yield"}
    if not required <= fields:
        raise SchemaError(f"index snapshot {expected}: missing columns {sorted(required - fields)}")
    rows: dict[str, dict[str, Any]] = {}
    stamps: set[str] = set()
    for raw in reader:
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items() if k}
        if not row.get("Index Name"):
            continue
        stamps.add(row["Index Date"])
        name = _norm(row["Index Name"])
        rows.setdefault(name, {
            "close": pd.to_numeric(row["Closing Index Value"], errors="coerce"),
            "div_yield": pd.to_numeric(row.get("Div Yield", ""), errors="coerce"),
            "pe": pd.to_numeric(row.get("P/E", ""), errors="coerce"),
            "pb": pd.to_numeric(row.get("P/B", ""), errors="coerce")})
    try:
        dates = {datetime.strptime(s, "%d-%m-%Y").replace(tzinfo=UTC).date() for s in stamps}
    except ValueError as exc:
        raise SchemaError(f"index snapshot {expected}: bad Index Date {sorted(stamps)[:3]}") from exc
    if dates != {expected}:
        raise DataUnavailableError(f"index snapshot requested for {expected} embeds {sorted(dates)}")
    frame = pd.DataFrame.from_dict(rows, orient="index")
    frame.index.name = "index_name"
    return frame.astype("float64")


class NseIndexSnapshotArchive:
    """Daily official NSE index snapshots, validated and cached (one small CSV per session)."""

    name = "nse_index_snapshot"

    def __init__(self, http: HttpClient | None = None, *, documents: DocumentCache | None = None,
                 calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.http = http or nse_http()
        self.documents: DocumentCache = documents if documents is not None else MemoryDocumentCache()
        self.calendars = calendars or default_calendars()
        self.now_fn = now_fn
        self.unavailable: dict[date, str] = {}
        # Only days where every mirror answered 404 or a file for another date: safe to remember long-term.
        self.confirmed_missing: dict[date, str] = {}

    def session(self, d: date) -> pd.DataFrame:
        key = d.isoformat()
        cached = self.documents.get_document(self.name, key)
        if cached is not None:
            return parse_index_snapshot(cached.text, d)
        if d in self.unavailable:
            raise DataUnavailableError(self.unavailable[d])
        if not self.calendars[Market.IN].is_session_complete(d, self.now_fn()):
            raise DataUnavailableError(f"{d} is not a completed NSE session")
        errors: list[str] = []
        for template in INDEX_SNAPSHOT_URLS:
            url = template.format(d=d)
            try:
                response = self.http.get(url)
                frame = parse_index_snapshot(response.text, d)
            except AccessDeniedError:
                raise
            except SchemaError as exc:
                if "HTML" in str(exc):  # throttle/maintenance page: stop this run politely, retry later
                    self.http.block(f"NSE served HTML for {url}")
                    raise AccessDeniedError(f"NSE served an HTML page instead of {url}; stopped") from exc
                errors.append(f"{url}: {exc}")
                continue
            except DataUnavailableError as exc:
                errors.append(f"{url}: {exc}")
                continue
            self.documents.put_document(self.name, key, url, response.content, response.fetched_at)
            return frame
        message = f"no NSE index snapshot for {d}: " + " | ".join(errors)
        if all("HTTP 404" in e or "embeds" in e for e in errors):
            self.confirmed_missing[d] = message
        raise DataUnavailableError(message)

    def history(self, index_names: Iterable[str], start: date, end: date) -> dict[str, pd.DataFrame]:
        names = [_norm(n) for n in index_names]
        rows: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
        for day in self.calendars[Market.IN].sessions(start, end):
            try:
                table = self.session(day)
            except DataUnavailableError as exc:
                self.unavailable[day] = str(exc)
                continue
            for name in names:
                if name in table.index:
                    rows[name].append({"date": pd.Timestamp(day), **table.loc[name].to_dict()})
        return {n: pd.DataFrame(r).set_index("date") if r else pd.DataFrame() for n, r in rows.items()}


def estimate_total_return_index(close: pd.Series, div_yield: pd.Series, *, base: float | None = None) -> pd.Series:
    """Daily-accrual TRI estimate from an official price index and its trailing dividend yield (percent)."""
    frame = pd.DataFrame({"close": close, "dy": div_yield}).sort_index().dropna(subset=["close"])
    if frame.empty:
        raise DataUnavailableError("no price-index closes to estimate a TRI from")
    if (frame["close"] <= 0).any():
        raise SchemaError("non-positive index close")
    dy = frame["dy"].ffill().fillna(0.0).clip(lower=0.0, upper=20.0)
    days = frame.index.to_series().diff().dt.days.fillna(0).astype(float)
    prev = frame["close"].shift(1)
    growth = ((frame["close"] + prev * dy.shift(1) / 100.0 * days / 365.0) / prev).fillna(1.0)
    start = float(base if base is not None else frame["close"].iloc[0])
    return (growth.cumprod() * start).rename("tri")


class TotalReturnIndexSource:
    """Official TRI first; on refusal/failure, the labelled estimate from official NSE snapshots."""

    def __init__(self, snapshots: NseIndexSnapshotArchive, official_http: HttpClient | None = None) -> None:
        self.snapshots = snapshots
        self.official_http = official_http

    def get(self, index_name: str, start: date, end: date) -> tuple[pd.Series, dict[str, Any]]:
        return self.get_many([index_name], start, end)[index_name]

    def get_many(self, index_names: Iterable[str], start: date, end: date
                 ) -> dict[str, tuple[pd.Series, dict[str, Any]]]:
        """Each index's TRI; one pass over the NSE snapshots serves every index needing the estimate."""
        names = list(index_names)
        out: dict[str, tuple[pd.Series, dict[str, Any]]] = {}
        attempts: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
        for name in names:
            if self.official_http is None or self.official_http.blocked:
                continue
            try:
                series, urls = fetch_official_tri(self.official_http, name, start, end)
                if len(series):
                    out[name] = (series, {"basis": BASIS_OFFICIAL_TRI, "index": name, "urls": urls,
                                          "attempts": attempts[name]})
                    continue
                attempts[name].append({"source": "niftyindices", "error": "empty series"})
            except Exception as exc:
                attempts[name].append({"source": "niftyindices", "error": f"{type(exc).__name__}: {exc}"})
        pending = [n for n in names if n not in out]
        if pending:
            histories = self.snapshots.history(pending, start, end)
            for name in pending:
                history = histories[_norm(name)]
                if history.empty:
                    raise DataUnavailableError(f"no TRI or price-index history for {name} in [{start}, {end}]")
                tri = estimate_total_return_index(history["close"], history["div_yield"])
                out[name] = (tri, {"basis": BASIS_ESTIMATED_TRI, "index": name, "attempts": attempts[name],
                                   "sessions": len(tri), "missing_snapshots": len(self.snapshots.unavailable),
                                   "note": "estimate: official price index + published trailing dividend "
                                           "yield accrued daily"})
        return out
