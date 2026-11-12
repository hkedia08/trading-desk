"""U.S. survivorship: point-in-time S&P 500 membership (fja05680/sp500, MIT), vendored with sha256.

Source: https://github.com/fja05680/sp500 - ``S&P 500 Historical Components & Changes (Updated).csv``
(``date,tickers``; one row per membership change since 1996-01-02, tickers as they were *then*; a
``-YYYYMM`` suffix marks an old ticker that was later reused by another company) and ``sp500.csv``
(current constituents with ``Date added`` and ``CIK``). A compressed snapshot is vendored in
``resources/`` with the original sha256 in ``sp500_manifest.json``; :func:`refresh_sp500` downloads a
newer copy into the state directory (validated: schema, ascending dates, 450-520 members per row, no
regression of the last date), and :meth:`Sp500Membership.load` prefers that copy when it is valid.

Limitation: the dataset is community-maintained from Wikipedia/S&P announcements, not an S&P license;
it lags (the 2026-11 snapshot ends 2026-08-18) - dates after the last row carry the last membership.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import json
import lzma
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

from .errors import AccessDeniedError, SchemaError
from .http import TRANSIENT_STATUSES, HttpClient, RetryPolicy
from .reference import CachedFile

SP500_REPO_RAW = "https://raw.githubusercontent.com/fja05680/sp500/master/"
SP500_HISTORICAL_URL = SP500_REPO_RAW + "S%26P%20500%20Historical%20Components%20%26%20Changes%20(Updated).csv"
SP500_CURRENT_URL = SP500_REPO_RAW + "sp500.csv"
MIN_MEMBERS, MAX_MEMBERS = 450, 520
RENAME_TOLERANCE = timedelta(days=31)


def github_http(**overrides: Any) -> HttpClient:
    options: dict[str, Any] = dict(
        name="github", min_interval=1.0, timeout=60.0,
        retry=RetryPolicy(max_attempts=3, retry_statuses=TRANSIENT_STATUSES,
                          deny_statuses=frozenset({403, 429})))
    options.update(overrides)
    return HttpClient(**options)


def _read_resource(name: str) -> bytes:
    return resources.files("trading_system.data").joinpath("resources", name).read_bytes()


def split_ticker(ticker: str) -> tuple[str, date | None]:
    """``"TMC-200006"`` -> ``("TMC", 2000-06-01)``: the suffix marks the month the old ticker stopped."""
    base, sep, suffix = ticker.rpartition("-")
    if sep and len(suffix) == 6 and suffix.isdigit():
        return base, date(int(suffix[:4]), int(suffix[4:]), 1)
    return ticker, None


def yahoo_symbol(ticker: str) -> str | None:
    """Yahoo symbol for a membership ticker, or ``None`` for reused historical tickers (not fetchable)."""
    base, until = split_ticker(ticker)
    return None if until is not None else base.replace(".", "-")


def parse_sp500_history(text: str, *, min_rows: int = 100) -> list[tuple[date, frozenset[str]]]:
    body = text.lstrip("\ufeff")
    if "<html" in body[:400].lower():
        raise SchemaError("S&P 500 history: got HTML, not CSV")
    reader = csv.reader(io.StringIO(body))
    header = next(reader, None)
    if header is None or [h.strip().lower() for h in header[:2]] != ["date", "tickers"]:
        raise SchemaError(f"S&P 500 history: unexpected header {header}")
    rows: list[tuple[date, frozenset[str]]] = []
    for line in reader:
        if not line or not line[0].strip():
            continue
        try:
            day = date.fromisoformat(line[0].strip())
        except ValueError as exc:
            raise SchemaError(f"S&P 500 history: bad date {line[0]!r}") from exc
        members = frozenset(t.strip().upper() for t in ",".join(line[1:]).split(",") if t.strip())
        if not MIN_MEMBERS <= len(members) <= MAX_MEMBERS:
            raise SchemaError(f"S&P 500 history: {len(members)} members on {day}")
        if rows and day <= rows[-1][0]:
            raise SchemaError(f"S&P 500 history: dates not strictly ascending at {day}")
        rows.append((day, members))
    if len(rows) < min_rows:
        raise SchemaError(f"S&P 500 history: only {len(rows)} rows")
    return rows


def parse_sp500_current(text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required = {"Symbol", "Security", "Date added", "CIK"}
    if not required <= set(reader.fieldnames or []):
        raise SchemaError(f"S&P 500 current list: missing {sorted(required - set(reader.fieldnames or []))}")
    out = []
    for row in reader:
        symbol = (row.get("Symbol") or "").strip().upper()
        if not symbol:
            continue
        added: date | None
        try:
            added = date.fromisoformat((row.get("Date added") or "").strip()[:10])
        except ValueError:
            added = None
        cik = (row.get("CIK") or "").strip()
        out.append({"symbol": symbol, "name": (row.get("Security") or "").strip(), "date_added": added,
                    "cik": int(cik) if cik.isdigit() else None})
    if not MIN_MEMBERS <= len(out) <= MAX_MEMBERS:
        raise SchemaError(f"S&P 500 current list has {len(out)} rows")
    return out


@dataclass(frozen=True)
class TickerRename:
    old: str
    new: str
    effective: date
    evidence: str
    strong: bool = True   # False when "Date added" predates the history (any 1996 member would match)

    def to_dict(self) -> dict[str, Any]:
        return {"old": self.old, "new": self.new, "effective": self.effective.isoformat(), "evidence": self.evidence,
                "strong": self.strong}


class Sp500Membership:
    """Point-in-time S&P 500 constituents (``members_on(d)``) with provenance."""

    def __init__(self, rows: list[tuple[date, frozenset[str]]], current: list[dict[str, Any]],
                 provenance: dict[str, Any]) -> None:
        self.rows = rows
        self.current = current
        self.provenance = provenance
        self._dates = [d for d, _ in rows]

    @classmethod
    def vendored(cls) -> Sp500Membership:
        manifest = json.loads(_read_resource("sp500_manifest.json"))
        raw_hist = lzma.decompress(_read_resource(manifest["files"]["historical"]["file"]))
        raw_cur = lzma.decompress(_read_resource(manifest["files"]["current"]["file"]))
        for key, raw in (("historical", raw_hist), ("current", raw_cur)):
            if hashlib.sha256(raw).hexdigest() != manifest["files"][key]["sha256"]:
                raise SchemaError(f"vendored S&P 500 {key} file fails its sha256 check")
        return cls(parse_sp500_history(raw_hist.decode("utf-8")), parse_sp500_current(raw_cur.decode("utf-8")),
                   {"origin": "vendored", **manifest})

    @classmethod
    def load(cls, directory: Path | None = None) -> Sp500Membership:
        """Refreshed copy under ``directory`` when valid and not older than the vendored one, else vendored."""
        vendored = cls.vendored()
        if directory is None:
            return vendored
        hist = CachedFile(Path(directory), "sp500-historical.csv", max_age=timedelta(days=30))
        cur = CachedFile(Path(directory), "sp500-current.csv", max_age=timedelta(days=30))
        raw_hist, raw_cur = hist.read(), cur.read()
        if raw_hist is None or raw_cur is None:
            return vendored
        try:
            refreshed = cls(parse_sp500_history(raw_hist.decode("utf-8")), parse_sp500_current(raw_cur.decode("utf-8")),
                            {"origin": "refreshed", "historical": hist.meta(), "current": cur.meta()})
        except SchemaError:
            return vendored
        return refreshed if refreshed.last_date >= vendored.last_date else vendored

    @property
    def first_date(self) -> date:
        return self._dates[0]

    @property
    def last_date(self) -> date:
        return self._dates[-1]

    def members_on(self, d: date) -> frozenset[str]:
        if d < self.first_date:
            raise ValueError(f"S&P 500 membership history starts {self.first_date}; {d} not covered")
        return self.rows[bisect.bisect_right(self._dates, d) - 1][1]

    def tickers_between(self, start: date, end: date) -> set[str]:
        out: set[str] = set(self.members_on(max(start, self.first_date)))
        for day, members in self.rows:
            if start <= day <= end:
                out |= members
        return out

    def intervals(self) -> list[dict[str, Any]]:
        """Contiguous membership spans: ``{ticker, start, end}`` (``end`` = first date absent, or None)."""
        spans: list[dict[str, Any]] = []
        open_: dict[str, date] = {}
        previous: frozenset[str] = frozenset()
        for day, members in self.rows:
            for ticker in members - previous:
                open_[ticker] = day
            for ticker in previous - members:
                spans.append({"ticker": ticker, "start": open_.pop(ticker), "end": day})
            previous = members
        spans.extend({"ticker": t, "start": s, "end": None} for t, s in open_.items())
        return sorted(spans, key=lambda s: (s["ticker"], s["start"]))

    def infer_renames(self) -> list[TickerRename]:
        """Ticker changes of current constituents, proven by the current list's ``Date added``.

        If a current member ``Y`` first appears under that ticker well after its ``Date added``, it was in
        the index under an earlier ticker: the ``X`` removed on the very date ``Y`` appeared whose span
        started at ``Date added`` (+/-31 days, following chains up to 3 deep). Ambiguous cases are skipped.
        """
        spans = self.intervals()
        by_end: dict[date, list[dict[str, Any]]] = {}
        for span in spans:
            if span["end"] is not None:
                by_end.setdefault(span["end"], []).append(span)
        first_seen: dict[str, date] = {}
        for span in spans:
            first_seen.setdefault(span["ticker"], span["start"])
        out: list[TickerRename] = []

        def chain(start: date, target: date, depth: int) -> list[dict[str, Any]] | None:
            matches = []
            for span in by_end.get(start, []):
                if abs(span["start"] - target) <= RENAME_TOLERANCE:
                    matches.append([span])
                elif depth < 3 and span["start"] > target + RENAME_TOLERANCE:
                    deeper = chain(span["start"], target, depth + 1)
                    if deeper:
                        matches.append([*deeper, span])
            return matches[0] if len(matches) == 1 else None

        for member in self.current:
            ticker, added = member["symbol"], member["date_added"]
            seen = first_seen.get(ticker)
            if seen is None or added is None:
                continue
            target = max(added, self.first_date)
            if seen <= target + RENAME_TOLERANCE:
                continue
            found = chain(seen, target, 1)
            if not found:
                continue
            names = [s["ticker"] for s in found] + [ticker]
            strong = added > self.first_date + RENAME_TOLERANCE
            for old_span, new in zip(found, names[1:], strict=True):
                out.append(TickerRename(old_span["ticker"], new, old_span["end"],
                                        f"{ticker} date added {added} precedes its first appearance {seen}", strong))
        return sorted(out, key=lambda r: (r.effective, r.old))


def refresh_sp500(http: HttpClient, directory: Path, *, force: bool = False,
                  clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> dict[str, Any]:
    """Download a newer membership file pair into ``directory`` (validated; vendored copy is the floor)."""
    hist = CachedFile(Path(directory), "sp500-historical.csv", max_age=timedelta(days=30), clock=clock)
    cur = CachedFile(Path(directory), "sp500-current.csv", max_age=timedelta(days=30), clock=clock)
    if not force and not hist.is_stale() and not cur.is_stale():
        return {"refreshed": False, "reason": "cache fresh", "fetched_at": hist.meta().get("fetched_at")}
    try:
        r_hist = http.get(SP500_HISTORICAL_URL)
        r_cur = http.get(SP500_CURRENT_URL)
        rows = parse_sp500_history(r_hist.text)
        current = parse_sp500_current(r_cur.text)
    except AccessDeniedError:
        raise
    except Exception as exc:
        return {"refreshed": False, "error": f"{type(exc).__name__}: {exc}"}
    vendored_last = Sp500Membership.vendored().last_date
    if rows[-1][0] < vendored_last:
        return {"refreshed": False, "error": f"downloaded history ends {rows[-1][0]} before vendored {vendored_last}"}
    hist.store(r_hist.content, url=SP500_HISTORICAL_URL, fetched_at=r_hist.fetched_at,
               summary={"rows": len(rows), "first_date": rows[0][0].isoformat(), "last_date": rows[-1][0].isoformat()})
    cur.store(r_cur.content, url=SP500_CURRENT_URL, fetched_at=r_cur.fetched_at, summary={"rows": len(current)})
    return {"refreshed": True, "rows": len(rows), "last_date": rows[-1][0].isoformat(),
            "vendored_last_date": vendored_last.isoformat()}


def membership_changes(membership: Sp500Membership, start: date, end: date) -> list[dict[str, Any]]:
    """Additions/removals in ``[start, end]`` (for cross-checks against SEC delisting filings)."""
    out = []
    previous = membership.members_on(max(start - timedelta(days=1), membership.first_date))
    for day, members in membership.rows:
        if start <= day <= end:
            out.append({"date": day.isoformat(), "added": sorted(members - previous),
                        "removed": sorted(previous - members)})
        if day <= end:
            previous = members
    return out
