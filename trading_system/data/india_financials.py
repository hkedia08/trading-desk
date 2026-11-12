"""India company financials from official exchange filings (optional module; no strategy uses it).

Source: the NSE corporate filings list ``/api/corporates-financial-results?index=equities&symbol=S&period=
Quarterly`` (requested after one ordinary homepage GET in the same HTTP session, like the holiday list) whose
rows link the filed **XBRL** instance on ``nsearchives.nseindia.com/corporate/xbrl/...xml``. The XBRL uses the
exchanges' ``in-bse-fin`` (Ind-AS) taxonomy, so BSE-filed instances parse identically
(:func:`parse_financials_xbrl`).

Point-in-time: a filing is usable at ``as_of`` only if its exchange broadcast/filing timestamp (IST) is on or
before ``as_of``; revisions are separate filings with their own timestamps. Fields: revenue from operations,
net profit (profit/loss for the period), basic EPS, and - when the filing carries the half-yearly statement of
assets and liabilities (Q2/Q4) - total assets and total equity. Amounts are in INR as filed.

Politeness and blocking: one shared, slow client (``min_interval`` 2 s), a hard per-instance request budget
(``max_requests``), every document cached (lists for a day, XBRL instances forever: a filing never changes),
and 401/403/429 or an HTML page instead of JSON/XML (Akamai) trip the circuit breaker. Callers get
``None``/empty results with ``status["error"]`` set - nothing raises into a trading run.
"""

from __future__ import annotations

import json
import logging
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .errors import AccessDeniedError, DataError, SchemaError, TransientSourceError
from .http import REFUSED_STATUSES, TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .store import DocumentCache, MemoryDocumentCache

log = logging.getLogger("trading_system.data.india_financials")

IST = ZoneInfo("Asia/Kolkata")
NSE_HOME_URL = "https://www.nseindia.com/"
NSE_RESULTS_URL = "https://www.nseindia.com/api/corporates-financial-results"
XBRLI = "{http://www.xbrl.org/2003/instance}"
FIELDS: dict[str, tuple[str, ...]] = {
    "revenue": ("RevenueFromOperations", "Revenue", "TotalRevenueFromOperations"),
    "net_profit": ("ProfitLossForPeriod", "ProfitLossForThePeriod", "ProfitLossAttributableToOwnersOfParent"),
    "eps_basic": ("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
                  "BasicEarningsLossPerShareFromContinuingOperations", "BasicEarningsPerShareAfterExtraordinaryItems"),
}
INSTANT_FIELDS: dict[str, tuple[str, ...]] = {
    "total_assets": ("Assets", "TotalAssets"),
    "equity": ("Equity", "EquityAttributableToOwnersOfParent", "TotalEquity"),
}
MAX_XBRL_BYTES = 20 * 1024 * 1024


def nse_api_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="nse_api", min_interval=2.0, timeout=30.0, user_agent="Mozilla/5.0",
        default_headers={"Accept": "application/json, text/plain, */*", "Referer": "https://www.nseindia.com/"},
        retry=RetryPolicy(max_attempts=2, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=REFUSED_STATUSES),
    )
    options.update(overrides)
    return HttpClient(**options)


@dataclass(frozen=True)
class FilingRecord:
    symbol: str
    isin: str
    period_start: date | None
    period_end: date
    consolidated: bool
    audited: str
    filed_at: datetime          # exchange broadcast time (IST, aware)
    xbrl_url: str
    seq: str

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out.update(period_start=self.period_start.isoformat() if self.period_start else None,
                   period_end=self.period_end.isoformat(), filed_at=self.filed_at.isoformat())
        return out


def _nse_date(text: Any) -> date | None:
    try:
        return datetime.strptime(str(text).strip(), "%d-%b-%Y").replace(tzinfo=UTC).date()
    except ValueError:
        return None


def _nse_stamp(text: Any) -> datetime | None:
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
        try:
            return datetime.strptime(str(text).strip(), fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def parse_results_list(payload: Any, symbol: str) -> list[FilingRecord]:
    """NSE filings list -> records with an XBRL link and a parseable filing timestamp (newest first)."""
    if isinstance(payload, Mapping) and isinstance(payload.get("data"), list):
        payload = payload["data"]
    if not isinstance(payload, list):
        raise SchemaError(f"NSE financial results for {symbol}: expected a JSON list")
    out: list[FilingRecord] = []
    for row in payload:
        if not isinstance(row, Mapping):
            continue
        url = str(row.get("xbrl") or "").strip()
        end = _nse_date(row.get("toDate"))
        filed = _nse_stamp(row.get("broadCastDate")) or _nse_stamp(row.get("filingDate"))
        if not url.lower().endswith(".xml") or end is None or filed is None:
            continue
        out.append(FilingRecord(str(row.get("symbol") or symbol).upper(), str(row.get("isin") or ""),
                                _nse_date(row.get("fromDate")), end,
                                str(row.get("consolidated", "")).strip().lower() == "consolidated",
                                str(row.get("audited") or ""), filed, url, str(row.get("seqNumber") or "")))
    return sorted(out, key=lambda r: (r.filed_at, r.seq), reverse=True)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_financials_xbrl(content: bytes) -> dict[str, Any]:
    """Basic fields from one filed results instance (``in-bse-fin`` taxonomy, NSE or BSE).

    Duration facts are read from the unsegmented context of the quarter (latest reported start, not the
    year-to-date); balance-sheet facts from the unsegmented instant at the period end.
    """
    if len(content) > MAX_XBRL_BYTES:
        raise SchemaError("XBRL instance too large")
    head = content[:2048].lower()
    if b"<!doctype" in head or b"<!entity" in content[:65536].lower():
        raise SchemaError("XBRL instance with DOCTYPE/ENTITY declarations rejected")
    if b"<html" in head:
        raise AccessDeniedError("NSE served an HTML page instead of the XBRL instance")
    try:
        root = ET.fromstring(content)  # noqa: S314 - DOCTYPE/entities rejected above
    except ET.ParseError as exc:
        raise SchemaError(f"unparseable XBRL: {exc}") from exc
    contexts: dict[str, dict[str, Any]] = {}
    for ctx in root.iter(f"{XBRLI}context"):
        cid = ctx.get("id") or ""
        segmented = ctx.find(f"{XBRLI}scenario") is not None or ctx.find(f"{XBRLI}entity/{XBRLI}segment") is not None
        period = ctx.find(f"{XBRLI}period")
        if period is None:
            continue
        start, end, instant = (period.findtext(f"{XBRLI}{k}") for k in ("startDate", "endDate", "instant"))
        try:
            contexts[cid] = {"segmented": segmented,
                             "start": date.fromisoformat(start) if start else None,
                             "end": date.fromisoformat(end) if end else None,
                             "instant": date.fromisoformat(instant) if instant else None}
        except ValueError:
            continue
    facts: dict[tuple[str, str], str] = {}
    for el in root:
        ref = el.get("contextRef")
        if ref and el.text is not None:
            facts[(_local(el.tag), ref)] = el.text.strip()
    period_end = period_start = None
    for (name, ref), value in facts.items():
        if name == "DateOfEndOfReportingPeriod" and not contexts.get(ref, {}).get("segmented"):
            candidate = date.fromisoformat(value)
            if period_end is None or candidate > period_end:
                period_end = candidate
    if period_end is None:
        raise SchemaError("XBRL instance has no DateOfEndOfReportingPeriod")
    # The quarter is the unsegmented duration ending on the period end with the latest *reported* start
    # (``DateOfStartOfReportingPeriod`` in that context): some filings stamp the year-to-date context with the
    # quarter's dates, so the context period alone cannot tell the quarter from the year-to-date.
    candidates = []
    for cid, c in contexts.items():
        if c["segmented"] or not c["start"] or c["end"] != period_end:
            continue
        reported = facts.get(("DateOfStartOfReportingPeriod", cid))
        reported_start: date = c["start"]
        if reported:
            try:
                reported_start = date.fromisoformat(reported)
            except ValueError:
                pass
        candidates.append((reported_start, c["start"], cid))
    instants = [cid for cid, c in contexts.items() if not c["segmented"] and c["instant"] == period_end]
    if not candidates:
        raise SchemaError("XBRL instance has no unsegmented context for the reporting period")
    period_start, _, duration_ctx = max(candidates, key=lambda c: (c[0], c[1], c[2] == "OneD"))

    def pick(names: Iterable[str], refs: Iterable[str]) -> float | None:
        refs = list(refs)
        for name in names:
            for ref in refs:
                raw = facts.get((name, ref))
                if raw not in (None, ""):
                    try:
                        return float(str(raw).replace(",", ""))
                    except ValueError:
                        continue
        return None

    out: dict[str, Any] = {"period_start": period_start.isoformat() if period_start else None,
                           "period_end": period_end.isoformat(), "currency": "INR"}
    for field, names in FIELDS.items():
        out[field] = pick(names, [duration_ctx])
    for field, names in INSTANT_FIELDS.items():
        out[field] = pick(names, instants)
    return out


class IndiaFinancials:
    """Cached, capped NSE filings + XBRL reader with point-in-time lookups (see module docs)."""

    source = "nse_financials"

    def __init__(self, http_factory: Callable[[], HttpClient] = nse_api_http, *,
                 documents: DocumentCache | None = None, max_requests: int = 30,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 list_max_age: timedelta = timedelta(days=1)) -> None:
        self.http_factory = http_factory
        self.documents: DocumentCache = documents if documents is not None else MemoryDocumentCache()
        self.max_requests = max_requests
        self.clock = clock
        self.list_max_age = list_max_age
        self.requests_made = 0
        self.status: dict[str, Any] = {}
        self._http: HttpClient | None = None
        self._warmed = False

    def _get(self, url: str, params: Mapping[str, Any] | None = None) -> bytes:
        if self.requests_made >= self.max_requests:
            raise TransientSourceError(f"{self.source}: request budget ({self.max_requests}) exhausted")
        if self._http is None:
            self._http = self.http_factory()
        if not self._warmed:
            self._warmed = True
            self.requests_made += 1
            try:
                self._http.get(NSE_HOME_URL, headers={"Accept": "text/html,application/xhtml+xml"})
            except (TransientSourceError, DataError) as exc:
                if isinstance(exc, AccessDeniedError):
                    raise
                log.info("NSE homepage unavailable (%s); trying the API directly", exc)
        self.requests_made += 1
        return self._http.get(url, params=params).content

    def filings(self, symbol: str) -> list[FilingRecord]:
        key = f"results_list/{symbol.upper()}"
        cached = self.documents.get_document(self.source, key)
        if cached is not None and self.clock() - cached.fetched_at < self.list_max_age:
            content = cached.content
        else:
            params = {"index": "equities", "symbol": symbol.upper(), "period": "Quarterly"}
            try:
                content = self._get(NSE_RESULTS_URL, params)
                if content[:300].lstrip().startswith(b"<"):
                    if self._http is not None:
                        self._http.block("NSE served HTML instead of the results list (access denied?)")
                    raise AccessDeniedError("NSE served HTML instead of the results list")
                json.loads(content.decode("utf-8-sig"))
            except (DataError, ValueError) as exc:
                if cached is None:
                    raise
                log.warning("NSE results list for %s not refreshed (%s); using cached copy", symbol, exc)
                content = cached.content
            else:
                self.documents.put_document(self.source, key, NSE_RESULTS_URL + f"?symbol={symbol.upper()}",
                                            content, self.clock())
        try:
            return parse_results_list(json.loads(content.decode("utf-8-sig")), symbol)
        except ValueError as exc:
            raise SchemaError(f"NSE results list for {symbol} is not JSON") from exc

    def statement(self, record: FilingRecord) -> dict[str, Any]:
        key = f"xbrl/{record.xbrl_url.rsplit('/', 1)[-1]}"
        cached = self.documents.get_document(self.source, key)
        if cached is not None:
            content = cached.content
        else:
            content = self._get(record.xbrl_url)
            parse_financials_xbrl(content)  # validate before caching
            self.documents.put_document(self.source, key, record.xbrl_url, content, self.clock())
        out = parse_financials_xbrl(content)
        out.update(symbol=record.symbol, consolidated=record.consolidated, filed_at=record.filed_at.isoformat(),
                   audited=record.audited, source_url=record.xbrl_url)
        return out

    def point_in_time(self, symbol: str, as_of: datetime, *, consolidated: bool = True) -> dict[str, Any] | None:
        """Latest quarterly statement filed on/before ``as_of`` (``None`` when unknown or blocked)."""
        if as_of.tzinfo is None:
            raise ValueError("as_of must be timezone-aware")
        try:
            records = [r for r in self.filings(symbol) if r.filed_at <= as_of]
            preferred = [r for r in records if r.consolidated == consolidated] or records
            if not preferred:
                return None
            return self.statement(preferred[0])
        except DataError as exc:
            self.status[symbol.upper()] = f"{type(exc).__name__}: {exc}"
            log.warning("India financials unavailable for %s: %s", symbol, exc)
            return None
