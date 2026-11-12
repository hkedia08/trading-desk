"""BSE corporate actions (official public JSON, no login): splits, bonuses, dividends, rights, mergers.

Endpoints (``api.bseindia.com``; verified 2026-11-08, they need the ordinary ``Referer``/``Origin`` of
``www.bseindia.com`` that every browser sends, nothing else):

* ``BseIndiaAPI/api/DefaultData/w?Fdate=YYYYMMDD&TDate=YYYYMMDD&ddlcategorys=E&segment=0&strSearch=S``:
  every equity corporate action with an ex-date in the range (``scrip_code, short_name, Ex_date,
  exdate, Purpose, RD_Date, long_name``). One year is ~2,600 rows.
* ``BseIndiaAPI/api/ListofScripData/w?segment=Equity&status=Active|Delisted|Suspended``: scrip master
  with ``ISIN_NUMBER`` (used to map BSE scrip codes to NSE symbols via ISIN).

BSE is fronted by Akamai, which answers ``403 Access Denied`` (or an HTML page with status 200) when a
client asks too often. The client is therefore deliberately slow (one request per 3 s), every denial
trips the circuit breaker, and the feeds cache per-year files so a weekly refresh is two requests.
Nothing is bypassed; a refused refresh keeps the cached copy.

Parsed purposes: ``Stock  Split From Rs.10/- to Rs.1/-`` (x10), ``Bonus issue a:b`` (a new per b held,
multiplier ``(a+b)/b``), ``Consolidation of Shares From Rs.1/- to Rs.10/-`` (x0.1), dividends with an
``Rs. - 7.5000`` amount, and informational kinds (rights, buy-back, amalgamation/scheme of arrangement,
spin-off/demerger, capital reduction, resolution plan, InvIT/REIT distribution).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .corporate_actions import DIVIDEND, SPLIT, CorporateAction
from .errors import AccessDeniedError, SchemaError
from .http import REFUSED_STATUSES, TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .reference import CachedFile

log = logging.getLogger("trading_system.data.bse")

BSE_API = "https://api.bseindia.com/BseIndiaAPI/api"
BSE_CA_URL = (BSE_API + "/DefaultData/w?Fdate={start:%Y%m%d}&Purposecode=&TDate={end:%Y%m%d}"
              "&ddlcategorys=E&ddlindustrys=&scripcode=&segment=0&strSearch=S")
BSE_SCRIPS_URL = BSE_API + "/ListofScripData/w?Group=&Scripcode=&industry=&segment=Equity&status={status}"
BSE_HEADERS = {"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com",
               "Accept": "application/json, text/plain, */*"}
SCRIP_STATUSES = ("Active", "Suspended", "Delisted")

BONUS = "bonus"
CONSOLIDATION = "consolidation"
RIGHTS = "rights"
BUYBACK = "buyback"
MERGER = "merger"
DEMERGER = "demerger"
CAPITAL_REDUCTION = "capital_reduction"
RESOLUTION_PLAN = "resolution_plan"
DISTRIBUTION = "distribution"
OTHER = "other"

_SPLIT_RE = re.compile(r"split\s+from\s+rs\.?\s*([\d.]+)\s*/?-?\s*to\s+rs\.?\s*([\d.]+)", re.I)
_CONSOLIDATION_RE = re.compile(r"consolidation.*?from\s+rs\.?\s*([\d.]+)\s*/?-?\s*to\s+rs\.?\s*([\d.]+)", re.I)
_BONUS_RE = re.compile(r"bonus\s+issue\s+(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)", re.I)
_AMOUNT_RE = re.compile(r"rs\.?\s*-?\s*([\d]+(?:\.\d+)?)", re.I)


def bse_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="bse", min_interval=3.0, timeout=60.0, user_agent="Mozilla/5.0", default_headers=BSE_HEADERS,
        retry=RetryPolicy(max_attempts=2, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=REFUSED_STATUSES),
    )
    options.update(overrides)
    return HttpClient(**options)


@dataclass(frozen=True)
class BseCorporateAction:
    scrip_code: str
    bse_symbol: str
    name: str
    ex_date: date
    purpose: str
    kind: str
    ratio: float | None = None     # share multiplier (split/bonus/consolidation)
    amount: float | None = None    # cash per share (dividends)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["ex_date"] = self.ex_date.isoformat()
        return out


@dataclass(frozen=True)
class BseScrip:
    scrip_code: str
    scrip_id: str
    isin: str
    status: str
    name: str


def parse_purpose(purpose: str) -> tuple[str, float | None, float | None]:
    """``(kind, share multiplier, cash amount)`` for one BSE purpose string."""
    text = " ".join(purpose.split())
    lower = text.lower()
    if (m := _SPLIT_RE.search(text)) and "split" in lower:
        before, after = float(m.group(1)), float(m.group(2))
        return (SPLIT, before / after, None) if before > 0 and after > 0 and before != after else (OTHER, None, None)
    if (m := _CONSOLIDATION_RE.search(text)):
        before, after = float(m.group(1)), float(m.group(2))
        return (CONSOLIDATION, before / after, None) if before > 0 and after > 0 else (OTHER, None, None)
    if (m := _BONUS_RE.search(text)):
        new, held = float(m.group(1)), float(m.group(2))
        return (BONUS, (new + held) / held, None) if new > 0 and held > 0 else (OTHER, None, None)
    if "income distribution" in lower or "invit" in lower or "reit" in lower:
        return DISTRIBUTION, None, None
    if "dividend" in lower:
        m = _AMOUNT_RE.search(text)
        amount = float(m.group(1)) if m else None
        return DIVIDEND, None, amount if amount and amount > 0 else None
    if "right" in lower:
        return RIGHTS, None, None
    if "buy back" in lower or "buyback" in lower:
        return BUYBACK, None, None
    if "amalgamation" in lower or "scheme of arrangement" in lower or "merger" in lower:
        return MERGER, None, None
    if "spin off" in lower or "demerger" in lower:
        return DEMERGER, None, None
    if "reduction of capital" in lower or "capital reduction" in lower:
        return CAPITAL_REDUCTION, None, None
    if "resolution plan" in lower:
        return RESOLUTION_PLAN, None, None
    return OTHER, None, None


def _json_payload(content: bytes, what: str) -> Any:
    head = content[:300].lstrip().lower()
    if head.startswith(b"<") or b"<html" in head:
        raise AccessDeniedError(f"BSE served an HTML page instead of {what} (access denied or changed)")
    try:
        return json.loads(content.decode("utf-8-sig"))
    except ValueError as exc:
        raise SchemaError(f"BSE {what} is not JSON: {exc}") from exc


def parse_bse_corporate_actions(content: bytes) -> list[BseCorporateAction]:
    payload = _json_payload(content, "corporate actions")
    if not isinstance(payload, list):
        raise SchemaError(f"BSE corporate actions: expected a JSON list, got {type(payload).__name__}")
    out: list[BseCorporateAction] = []
    malformed = 0
    for row in payload:
        if not isinstance(row, dict) or not {"scrip_code", "Purpose"} <= set(row):
            malformed += 1
            continue
        ex = str(row.get("exdate") or "").strip()
        text, fmt = (ex, "%Y%m%d") if ex else (str(row.get("Ex_date", "")).strip(), "%d %b %Y")
        try:
            ex_date = datetime.strptime(text, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            malformed += 1
            continue
        purpose = str(row["Purpose"]).strip()
        kind, ratio, amount = parse_purpose(purpose)
        out.append(BseCorporateAction(str(row["scrip_code"]).strip(), str(row.get("short_name") or "").strip().upper(),
                                      str(row.get("long_name") or "").strip(), ex_date, purpose, kind, ratio, amount))
    if payload and malformed > max(5, 0.05 * len(payload)):
        raise SchemaError(f"{malformed} of {len(payload)} BSE corporate-action rows malformed; schema changed?")
    return sorted(out, key=lambda a: (a.ex_date, a.scrip_code, a.purpose))


def parse_bse_scrips(content: bytes) -> list[BseScrip]:
    payload = _json_payload(content, "scrip master")
    if not isinstance(payload, list):
        raise SchemaError("BSE scrip master: expected a JSON list")
    out = []
    for row in payload:
        if not isinstance(row, dict) or "SCRIP_CD" not in row:
            raise SchemaError(f"BSE scrip master row without SCRIP_CD: {str(row)[:120]}")
        out.append(BseScrip(str(row["SCRIP_CD"]).strip(), str(row.get("scrip_id") or "").strip().upper(),
                            str(row.get("ISIN_NUMBER") or "").strip().upper(), str(row.get("Status") or "").strip(),
                            str(row.get("Scrip_Name") or "").strip()))
    return out


def fetch_bse_corporate_actions(http: HttpClient, start: date, end: date) -> tuple[list[BseCorporateAction], bytes]:
    response = http.get(BSE_CA_URL.format(start=start, end=end))
    try:
        return parse_bse_corporate_actions(response.content), response.content
    except AccessDeniedError as exc:
        http.block(str(exc))
        raise


@dataclass(frozen=True)
class MappedActions:
    actions: list[CorporateAction]          # splits (incl. bonus/consolidation) and cash dividends, NSE symbols
    informational: list[dict[str, Any]]     # rights, mergers, demergers, buy-backs ... (mapped when possible)
    unmapped: list[dict[str, Any]]


def map_to_nse(actions: Iterable[BseCorporateAction], scrips: Iterable[BseScrip],
               nse_isins: Mapping[str, Iterable[str]]) -> MappedActions:
    """Map BSE actions to NSE symbols: ISIN first (scrip master), then identical BSE/NSE symbol."""
    isin_to_nse: dict[str, str] = {}
    for nse_symbol, isins in nse_isins.items():
        for isin in isins:
            isin_to_nse.setdefault(isin, nse_symbol)
    by_code = {s.scrip_code: s for s in scrips}
    out: list[CorporateAction] = []
    info: list[dict[str, Any]] = []
    unmapped: list[dict[str, Any]] = []
    for action in actions:
        scrip = by_code.get(action.scrip_code)
        symbol: str | None = isin_to_nse.get(scrip.isin) if scrip and scrip.isin else None
        basis = "isin"
        if symbol is None and action.bse_symbol in nse_isins:
            symbol, basis = action.bse_symbol, "symbol"
        if symbol is None:
            if action.kind in (SPLIT, BONUS, CONSOLIDATION, DIVIDEND):
                unmapped.append(action.to_dict())
            continue
        if action.kind in (SPLIT, BONUS, CONSOLIDATION) and action.ratio:
            out.append(CorporateAction(symbol, action.ex_date, SPLIT, action.ratio, f"bse:{action.kind}"))
        elif action.kind == DIVIDEND and action.amount:
            out.append(CorporateAction(symbol, action.ex_date, DIVIDEND, action.amount, "bse:dividend"))
        elif action.kind not in (DIVIDEND, OTHER):
            info.append({**action.to_dict(), "nse_symbol": symbol, "mapped_by": basis})
    # Same-day duplicates (e.g. one action listed twice) are collapsed.
    unique = {(a.symbol, a.ex_date, a.kind, round(a.value, 8)): a for a in out}
    return MappedActions(sorted(unique.values(), key=lambda a: (a.ex_date, a.symbol, a.kind)), info, unmapped)


class BseCorporateActionFeed:
    """Per-year cached BSE corporate actions + scrip master under ``directory`` (e.g. ``reference/bse``).

    Past years are immutable once fetched after the year ended (plus a 45-day grace for late entries);
    the current year refreshes when older than ``max_age``. The scrip master refreshes monthly.
    """

    def __init__(self, directory: Path, http_factory: Callable[[], HttpClient] | None = None, *,
                 max_age: timedelta = timedelta(days=7), clock: Callable[[], datetime] = lambda: datetime.now(UTC)
                 ) -> None:
        self.directory = Path(directory)
        self.http_factory = http_factory
        self.max_age = max_age
        self.clock = clock
        self.status: dict[str, Any] = {}
        self._http: HttpClient | None = None

    def _client(self) -> HttpClient:
        if self.http_factory is None:
            raise RuntimeError("no HTTP client configured")
        if self._http is None:
            self._http = self.http_factory()
        return self._http

    def _year_file(self, year: int) -> CachedFile:
        return CachedFile(self.directory, f"corporate-actions-{year}.json", max_age=self.max_age, clock=self.clock)

    def _year_stale(self, year: int, cache: CachedFile) -> bool:
        fetched = cache.fetched_at()
        if fetched is None or cache.read() is None:
            return True
        final_after = datetime(year, 12, 31, tzinfo=UTC) + timedelta(days=45)
        if self.clock() > final_after:  # a closed year needs one fetch made after it closed
            return fetched < final_after
        return self.clock() - fetched >= self.max_age

    def _scrip_file(self, status: str) -> CachedFile:
        return CachedFile(self.directory, f"scrips-{status.lower()}.json", max_age=timedelta(days=30),
                          clock=self.clock)

    def refresh(self, years: Iterable[int], *, include_scrips: bool = True, force: bool = False) -> dict[str, Any]:
        status: dict[str, Any] = {}
        try:
            for year in sorted(set(years)):
                cache = self._year_file(year)
                if not force and not self._year_stale(year, cache):
                    status[str(year)] = "cached"
                    continue
                today = self.clock().date()
                end = min(date(year, 12, 31), today + timedelta(days=60))
                actions, content = fetch_bse_corporate_actions(self._client(), date(year, 1, 1), end)
                if end == date(year, 12, 31) and today > end and len(actions) < 100:
                    raise SchemaError(f"BSE returned only {len(actions)} corporate actions for {year}")
                cache.store(content, url=BSE_CA_URL.format(start=date(year, 1, 1), end=end),
                            fetched_at=self.clock(), summary={"rows": len(actions)})
                status[str(year)] = {"refreshed": True, "rows": len(actions)}
            if include_scrips:
                for scrip_status in SCRIP_STATUSES:
                    cache = self._scrip_file(scrip_status)
                    if not force and not cache.is_stale():
                        status[f"scrips_{scrip_status.lower()}"] = "cached"
                        continue
                    url = BSE_SCRIPS_URL.format(status=scrip_status)
                    response = self._client().get(url)
                    try:
                        scrips = parse_bse_scrips(response.content)
                    except AccessDeniedError as exc:
                        self._client().block(str(exc))
                        raise
                    cache.store(response.content, url=url, fetched_at=response.fetched_at,
                                summary={"rows": len(scrips)})
                    status[f"scrips_{scrip_status.lower()}"] = {"refreshed": True, "rows": len(scrips)}
        except Exception as exc:  # cached copies stay usable; reported, never fatal
            log.warning("BSE refresh incomplete: %s", exc)
            status["error"] = f"{type(exc).__name__}: {exc}"
        self.status = status
        return status

    def actions(self, years: Iterable[int]) -> list[BseCorporateAction]:
        out: list[BseCorporateAction] = []
        for year in sorted(set(years)):
            content = self._year_file(year).read()
            if content is None:
                continue
            try:
                out.extend(parse_bse_corporate_actions(content))
            except (SchemaError, AccessDeniedError) as exc:
                log.warning("cached BSE corporate actions %s unreadable: %s", year, exc)
        return out

    def scrips(self) -> list[BseScrip]:
        out: list[BseScrip] = []
        for scrip_status in SCRIP_STATUSES:
            content = self._scrip_file(scrip_status).read()
            if content is None:
                continue
            try:
                out.extend(parse_bse_scrips(content))
            except (SchemaError, AccessDeniedError) as exc:
                log.warning("cached BSE scrip master (%s) unreadable: %s", scrip_status, exc)
        return out

    def missing_years(self, years: Iterable[int]) -> list[int]:
        return [y for y in sorted(set(years)) if self._year_file(y).read() is None]
