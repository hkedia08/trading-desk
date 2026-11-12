"""SEC EDGAR (free, no account): XBRL fundamentals with point-in-time joins, and delisting filings.

APIs (https://www.sec.gov/search-filings/edgar-application-programming-interfaces):

* ``https://www.sec.gov/files/company_tickers.json`` - current ticker -> CIK map.
* ``https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`` - every XBRL fact a company filed,
  each with ``end`` (period end), ``filed`` (filing date), ``form``, ``fy``/``fp`` and ``accn``.
* ``https://data.sec.gov/submissions/CIK##########.json`` - filing history, former names, tickers.
* ``https://data.sec.gov/api/xbrl/frames/{taxonomy}/{tag}/{unit}/{period}.json`` - one fact per company
  for a period. **Frames are not point-in-time** (they show the latest filed value, including later
  restatements); use them only for cross-sectional exploration, never in a backtest.
* ``https://www.sec.gov/Archives/edgar/full-index/YYYY/QTRn/form.gz`` - quarterly filing index; forms
  ``25-NSE`` (exchange removes a security from listing) and ``25`` (issuer's voluntary delisting).

SEC fair-access rules: a descriptive ``User-Agent`` with a contact e-mail is **required** (set
``TS_SEC_CONTACT``, e.g. ``"Jane Doe jane@example.com"``) and at most 10 requests/second (this client
spaces requests 0.125 s apart = 8/s). HTTP 403/429 trip the circuit breaker; nothing is retried around.

Point-in-time rule: a fact is usable on ``as_of`` only if its **filing date** is on or before
``as_of`` - never its period end (a December fiscal year is typically filed in February). For each
period the value known on ``as_of`` is the most recently *filed* one by then (restatements included only
once filed).
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .errors import AccessDeniedError, DataUnavailableError, SchemaError
from .http import TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .store import DocumentCache, MemoryDocumentCache

log = logging.getLogger("trading_system.data.sec_edgar")

SEC_CONTACT_ENV = "TS_SEC_CONTACT"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_FRAMES_URL = "https://data.sec.gov/api/xbrl/frames/{taxonomy}/{tag}/{unit}/{period}.json"
SEC_FORM_INDEX_URL = "https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{quarter}/form.gz"
SEC_MAX_REQUESTS_PER_SECOND = 10
DELISTING_FORMS = ("25-NSE", "25-NSE/A", "25", "25/A")
ANNUAL_FORMS = ("10-K", "10-K/A", "10-KT", "20-F", "20-F/A", "40-F", "40-F/A")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")


class SecConfigError(ValueError):
    """No SEC contact configured (the SEC requires one in the User-Agent)."""


def sec_contact(explicit: str | None = None, *, environ: Mapping[str, str] | None = None,
                use_keyring: bool | None = None) -> str:
    """``explicit``, else ``TS_SEC_CONTACT``, else the keyring entry ``trading_system/sec_contact``.

    The keyring is consulted only when reading the real process environment (``environ`` is None) unless
    ``use_keyring`` says otherwise, so tests with an explicit environment stay hermetic.
    """
    if explicit is not None:
        value = explicit.strip()
    else:
        from trading_system.secrets import lookup

        keyring_ok = environ is None if use_keyring is None else use_keyring
        value = (lookup("sec_contact", environ=environ if environ is not None else os.environ,
                        use_keyring=keyring_ok) or "").strip()
    if not value or not _EMAIL.search(value):
        raise SecConfigError(f"SEC EDGAR needs a contact in the User-Agent: set {SEC_CONTACT_ENV} to "
                             "'<name> <email>' (e.g. 'Jane Doe jane@example.com') or store it with "
                             "'python -m trading_system secrets set sec_contact'.")
    return value


def sec_http(contact: str, **overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="sec", min_interval=1.0 / (SEC_MAX_REQUESTS_PER_SECOND - 2), timeout=60.0,
        user_agent=f"paper-trading-system/0.1 {contact}",
        default_headers={"Accept-Encoding": "gzip, deflate", "Accept": "application/json, text/plain, */*"},
        retry=RetryPolicy(max_attempts=3, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=frozenset({403, 429})),
    )
    options.update(overrides)
    return HttpClient(**options)


@dataclass(frozen=True)
class SecFiling:
    form: str
    company: str
    cik: int
    filed: date
    path: str

    @property
    def url(self) -> str:
        return f"https://www.sec.gov/Archives/{self.path}"

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "filed": self.filed.isoformat(), "url": self.url}


_INDEX_LINE = re.compile(r"^(?P<form>\S.*?)\s{2,}(?P<company>\S.*?)\s{2,}(?P<cik>\d+)\s{2,}"
                         r"(?P<date>\d{4}-\d{2}-\d{2})\s{2,}(?P<path>\S+)\s*$")


def parse_form_index(text: str, forms: Iterable[str] = DELISTING_FORMS) -> list[SecFiling]:
    """Parse EDGAR ``form.idx`` (fixed width) keeping only ``forms``."""
    wanted = {f.upper() for f in forms}
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines[:30]) if line.startswith("-----")) + 1
    except StopIteration as exc:
        raise SchemaError("EDGAR form index: header separator not found") from exc
    if "Form Type" not in "\n".join(lines[:start]):
        raise SchemaError("EDGAR form index: unexpected header")
    out: list[SecFiling] = []
    bad = 0
    for line in lines[start:]:
        if not line.strip():
            continue
        match = _INDEX_LINE.match(line)
        if match is None:
            bad += 1
            continue
        form = match["form"].strip().upper()
        if form in wanted:
            out.append(SecFiling(form, match["company"].strip(), int(match["cik"]),
                                 date.fromisoformat(match["date"]), match["path"]))
    if bad > max(50, 0.01 * len(lines)):
        raise SchemaError(f"EDGAR form index: {bad} unparseable lines")
    return out


@dataclass(frozen=True)
class Fact:
    tag: str
    unit: str
    value: float
    start: date | None
    end: date
    filed: date
    form: str
    fy: int | None
    fp: str
    accn: str

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out.update(start=self.start.isoformat() if self.start else None, end=self.end.isoformat(),
                   filed=self.filed.isoformat())
        return out


def facts_for(companyfacts: Mapping[str, Any], tags: Sequence[str], *, unit: str = "USD",
              taxonomy: str = "us-gaap") -> list[Fact]:
    """All facts for the first tags present (earlier tags win when two tags report the same period)."""
    root = (companyfacts.get("facts") or {}).get(taxonomy) or {}
    seen: set[tuple[date | None, date, date, str]] = set()
    out: list[Fact] = []
    for tag in tags:
        for item in ((root.get(tag) or {}).get("units") or {}).get(unit, []):
            try:
                value = float(item["val"])
                end = date.fromisoformat(item["end"])
                filed = date.fromisoformat(item["filed"])
                start = date.fromisoformat(item["start"]) if item.get("start") else None
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            key = (start, end, filed, str(item.get("accn", "")))
            if key in seen:
                continue
            seen.add(key)
            out.append(Fact(tag, unit, value, start, end, filed, str(item.get("form", "")),
                            int(item["fy"]) if isinstance(item.get("fy"), int) else None, str(item.get("fp") or ""),
                            str(item.get("accn", ""))))
    return out


def pit_annual(facts: Iterable[Fact], as_of: date, *, duration: bool, max_age_days: int = 550,
               end_before: date | None = None) -> Fact | None:
    """Latest fiscal-year value whose filing date is on/before ``as_of`` (never the period end).

    ``duration`` selects flows (income statement; 330-380-day periods) versus instants (balance sheet).
    Among facts for the chosen period end, the most recently filed one by ``as_of`` wins.
    """
    eligible = []
    for fact in facts:
        if fact.filed > as_of or fact.form not in ANNUAL_FORMS:
            continue
        if end_before is not None and fact.end >= end_before:
            continue
        if duration:
            if fact.start is None or not 330 <= (fact.end - fact.start).days <= 380:
                continue
        elif fact.start is not None:
            continue
        eligible.append(fact)
    if not eligible:
        return None
    best = max(eligible, key=lambda f: (f.end, f.filed))
    if (as_of - best.end).days > max_age_days:
        return None
    return best


def pit_latest(facts: Iterable[Fact], as_of: date, *, max_age_days: int = 400) -> Fact | None:
    """Latest instant fact from any form filed on/before ``as_of`` (e.g. cover-page shares outstanding)."""
    eligible = [f for f in facts if f.filed <= as_of and (as_of - f.end).days <= max_age_days]
    return max(eligible, key=lambda f: (f.end, f.filed)) if eligible else None


REVENUE_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax")
COST_TAGS = ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices")
EQUITY_TAGS = ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")


def fundamental_factors(companyfacts: Mapping[str, Any], as_of: date, *, price: float | None = None
                        ) -> dict[str, Any]:
    """Standard factors known on ``as_of`` (filing-date joins), with the facts used as provenance.

    * ``gross_profitability`` = gross profit / total assets (Novy-Marx 2013), same fiscal year.
      Gross profit is ``GrossProfit`` or revenue - cost of revenue from the same filing period.
    * ``roe`` = net income / average stockholders' equity (current and prior fiscal year end).
    * ``book_equity``, ``shares_outstanding`` (cover page ``dei:EntityCommonStockSharesOutstanding``) and,
      when ``price`` is given, ``book_to_market`` = book equity / (price x shares).
    Missing inputs give ``None`` - nothing is imputed.
    """
    used: dict[str, dict[str, Any]] = {}

    def take(name: str, fact: Fact | None) -> float | None:
        if fact is None:
            return None
        used[name] = fact.to_dict()
        return fact.value

    assets_fact = pit_annual(facts_for(companyfacts, ("Assets",)), as_of, duration=False)
    assets = take("assets", assets_fact)
    gp_fact = pit_annual(facts_for(companyfacts, ("GrossProfit",)), as_of, duration=True)
    gross_profit = None
    if gp_fact is not None and (assets_fact is None or abs((gp_fact.end - assets_fact.end).days) <= 7):
        gross_profit = take("gross_profit", gp_fact)
    elif assets_fact is not None:
        revenue = pit_annual(facts_for(companyfacts, REVENUE_TAGS), as_of, duration=True)
        cost = pit_annual(facts_for(companyfacts, COST_TAGS), as_of, duration=True)
        if revenue is not None and cost is not None and revenue.end == cost.end \
                and abs((revenue.end - assets_fact.end).days) <= 7:
            gross_profit = take("revenue", revenue) - take("cost_of_revenue", cost)  # type: ignore[operator]
    net_income_fact = pit_annual(facts_for(companyfacts, ("NetIncomeLoss", "ProfitLoss")), as_of, duration=True)
    net_income = take("net_income", net_income_fact)
    equity_facts = facts_for(companyfacts, EQUITY_TAGS)
    equity_fact = pit_annual(equity_facts, as_of, duration=False)
    equity = take("book_equity", equity_fact)
    prior_equity = None
    if equity_fact is not None:
        prior = pit_annual(equity_facts, as_of, duration=False, end_before=equity_fact.end - timedelta(days=300),
                           max_age_days=550 + 400)
        if prior is not None and 330 <= (equity_fact.end - prior.end).days <= 400:
            prior_equity = take("prior_book_equity", prior)
    shares = take("shares_outstanding", pit_latest(
        facts_for(companyfacts, ("EntityCommonStockSharesOutstanding",), unit="shares", taxonomy="dei"), as_of))
    roe = None
    if net_income is not None and equity is not None and (net_income_fact and equity_fact
                                                           and abs((net_income_fact.end - equity_fact.end).days) <= 7):
        base = (equity + prior_equity) / 2 if prior_equity is not None else equity
        roe = net_income / base if base > 0 else None
    out: dict[str, Any] = {
        "as_of": as_of.isoformat(), "cik": companyfacts.get("cik"), "entity": companyfacts.get("entityName"),
        "gross_profitability": gross_profit / assets if gross_profit is not None and assets else None,
        "roe": roe, "book_equity": equity, "shares_outstanding": shares,
        "book_to_market": (equity / (price * shares) if price and shares and equity is not None and price > 0
                           and shares > 0 else None),
        "inputs": used,
    }
    return out


class SecEdgarClient:
    """Cached, rate-limited EDGAR client. Documents are cached with their fetch time; stale entries are
    refetched, and a failed refetch falls back to the cached copy (logged)."""

    source = "sec_edgar"

    def __init__(self, contact: str | None = None, *, http: HttpClient | None = None,
                 documents: DocumentCache | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.http = http or sec_http(sec_contact(contact))
        self.documents: DocumentCache = documents if documents is not None else MemoryDocumentCache()
        self.clock = clock

    def _get(self, key: str, url: str, max_age: timedelta | None) -> bytes:
        cached = self.documents.get_document(self.source, key)
        if cached is not None and (max_age is None or self.clock() - cached.fetched_at < max_age):
            return cached.content
        try:
            response = self.http.get(url)
        except (AccessDeniedError, DataUnavailableError):
            raise
        except Exception as exc:
            if cached is not None:
                log.warning("SEC refresh of %s failed; using cached copy from %s: %s", key, cached.fetched_at, exc)
                return cached.content
            raise
        self.documents.put_document(self.source, key, url, response.content, response.fetched_at)
        return response.content

    def _json(self, key: str, url: str, max_age: timedelta | None) -> Any:
        content = self._get(key, url, max_age)
        try:
            return json.loads(content.decode("utf-8-sig"))
        except ValueError as exc:
            raise SchemaError(f"SEC {key} is not JSON") from exc

    def company_tickers(self) -> dict[str, int]:
        payload = self._json("company_tickers", SEC_TICKERS_URL, timedelta(days=1))
        if not isinstance(payload, dict) or not payload:
            raise SchemaError("SEC company_tickers.json: unexpected payload")
        out: dict[str, int] = {}
        for row in payload.values():
            try:
                out[str(row["ticker"]).upper()] = int(row["cik_str"])
            except (KeyError, TypeError, ValueError) as exc:
                raise SchemaError(f"SEC company_tickers.json row malformed: {row}") from exc
        return out

    def company_facts(self, cik: int, *, max_age: timedelta = timedelta(days=7)) -> dict[str, Any]:
        payload = self._json(f"companyfacts/{cik}", SEC_FACTS_URL.format(cik=cik), max_age)
        if not isinstance(payload, dict) or "facts" not in payload:
            raise SchemaError(f"SEC companyfacts for CIK {cik}: no 'facts'")
        return payload

    def submissions(self, cik: int, *, max_age: timedelta = timedelta(days=1)) -> dict[str, Any]:
        payload = self._json(f"submissions/{cik}", SEC_SUBMISSIONS_URL.format(cik=cik), max_age)
        if not isinstance(payload, dict) or "filings" not in payload:
            raise SchemaError(f"SEC submissions for CIK {cik}: no 'filings'")
        return payload

    def frames(self, tag: str, period: str, *, unit: str = "USD", taxonomy: str = "us-gaap") -> dict[str, Any]:
        """Cross-sectional frame - not point-in-time (latest filed values incl. restatements; see module docs)."""
        url = SEC_FRAMES_URL.format(taxonomy=taxonomy, tag=tag, unit=unit, period=period)
        payload = self._json(f"frames/{taxonomy}/{tag}/{unit}/{period}", url, timedelta(days=7))
        if not isinstance(payload, dict) or "data" not in payload:
            raise SchemaError(f"SEC frame {tag}/{period}: no 'data'")
        return payload

    def form_index(self, year: int, quarter: int, forms: Iterable[str] = DELISTING_FORMS) -> list[SecFiling]:
        """Filings of ``forms`` in one quarter.

        The open quarter refreshes after 7 days. A closed quarter is final only once a copy fetched after
        it closed (plus a 7-day grace for late index entries) is cached; an earlier copy is refetched once.
        """
        if quarter not in (1, 2, 3, 4):
            raise ValueError("quarter must be 1-4")
        next_start = date(year + 1, 1, 1) if quarter == 4 else date(year, 3 * quarter + 1, 1)
        final_after = datetime(next_start.year, next_start.month, next_start.day, tzinfo=UTC) + timedelta(days=7)
        key = f"form_index/{year}Q{quarter}"
        url = SEC_FORM_INDEX_URL.format(year=year, quarter=quarter)
        if self.clock() > final_after:
            cached = self.documents.get_document(self.source, key)
            max_age = None if cached is not None and cached.fetched_at >= final_after else timedelta(0)
        else:
            max_age = timedelta(days=7)
        raw = self._get(key, url, max_age)
        try:
            text = gzip.decompress(raw).decode("latin-1")
        except (OSError, EOFError) as exc:
            raise SchemaError(f"EDGAR form index {year}Q{quarter} is not gzip") from exc
        return parse_form_index(text, forms)


def delistings_by_cik(filings: Iterable[SecFiling]) -> dict[int, list[SecFiling]]:
    out: dict[int, list[SecFiling]] = {}
    for filing in filings:
        out.setdefault(filing.cik, []).append(filing)
    return {cik: sorted(items, key=lambda f: f.filed) for cik, items in out.items()}


def quarters_between(start: date, end: date) -> list[tuple[int, int]]:
    out = []
    year, quarter = start.year, (start.month - 1) // 3 + 1
    while (year, quarter) <= (end.year, (end.month - 1) // 3 + 1):
        out.append((year, quarter))
        year, quarter = (year + 1, 1) if quarter == 4 else (year, quarter + 1)
    return out
