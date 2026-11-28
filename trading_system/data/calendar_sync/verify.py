"""NSE past-session verification against the official bhavcopy archive."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.models import Market

from ..calendars import IST, NSECalendar
from ..errors import AccessDeniedError, CalendarCoverageError, DataUnavailableError, SchemaError, TransientSourceError
from ..providers.nse import BHAVCOPY_URL
from .common import DISCOVERED_SESSION_HOURS, NSE, VERIFY_DAYS, SyncReport, _utc_iso
from .store import CalendarStore, nse_calendar_from_snapshot


def bhavcopy_dates(text: str) -> set[date]:
    """Distinct ``DATE1`` values embedded in a bhavcopy CSV (raises ``SchemaError`` for non-CSV files)."""
    if text.startswith("PK\x03\x04") or "<html" in text[:300].lower():
        raise SchemaError("Archive file is not a CSV bhavcopy.")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = [cell.strip() for cell in next(reader, [])]
    if "DATE1" not in header:
        raise SchemaError("Bhavcopy has no DATE1 column.")
    column = header.index("DATE1")
    values = {row[column].strip() for row in reader if len(row) > column and row[column].strip()}
    if not values:
        raise SchemaError("Bhavcopy has no rows.")
    try:
        return {datetime.strptime(v, "%d-%b-%Y").replace(tzinfo=UTC).date() for v in values}
    except ValueError as exc:
        raise SchemaError(f"Unparseable DATE1 values {sorted(values)[:3]}") from exc


@dataclass
class _BhavcopyWindow:
    file_dates: dict[date, set[date]]
    outcome: dict[date, str]
    evidence: dict[date, str]


def _fetch_bhavcopy_window(start: date, today: date, http: Any, documents: Any) -> _BhavcopyWindow:
    file_dates: dict[date, set[date]] = {}
    outcome: dict[date, str] = {}
    evidence: dict[date, str] = {}
    day = start
    while day <= today:
        url = BHAVCOPY_URL.format(d=day)
        cached = (documents.get_document("nse_bhavcopy", f"sec_bhavdata_full/{day.isoformat()}")
                  if documents is not None else None)
        try:
            if cached is not None:
                text, digest, url = cached.text, cached.sha256, cached.url
            else:
                response = http.get(url)
                text, digest = response.text, response.sha256
            file_dates[day] = bhavcopy_dates(text)
            outcome[day] = "file"
            for embedded in file_dates[day]:
                evidence.setdefault(embedded, f"{url} sha256={digest[:16]} DATE1={embedded.isoformat()}")
        except AccessDeniedError:
            raise
        except DataUnavailableError:
            outcome[day] = "missing"
        except (SchemaError, TransientSourceError) as exc:
            outcome[day] = "error"
            evidence[day] = f"{url}: {exc}"
        day += timedelta(days=1)
    return _BhavcopyWindow(file_dates, outcome, evidence)


def _reconcile_window(window: _BhavcopyWindow, *, start: date, end: date, calendar: NSECalendar,
                      new: dict[str, Any], stamp: str) -> tuple[int, list[str], list[str], list[str]]:
    observed = set().union(*window.file_dates.values()) if window.file_dates else set()
    latest = max(observed, default=None)
    verified = new.setdefault("verified", {})
    found_sessions = new.setdefault("discovered_sessions", {})
    found_holidays = new.setdefault("discovered_holidays", {})
    sessions_found: list[str] = []
    holidays_found: list[str] = []
    inconclusive: list[str] = []
    checked = 0
    day = start
    while day <= end:
        iso = day.isoformat()
        try:
            expected: bool | None = calendar.is_session(day)
        except CalendarCoverageError:
            expected = None
        if day in observed:
            checked += 1
            verified[iso] = {"session": True, "evidence": window.evidence.get(day, ""), "verified_at": stamp}
            # In a year without an official list only weekend sessions are recorded as special; weekday
            # evidence is kept in ``verified`` and the year still fails closed until the list is synced.
            if expected is False or (expected is None and day.weekday() >= 5):
                sessions_found.append(iso)
                found_holidays.pop(iso, None)
                open_, close = DISCOVERED_SESSION_HOURS
                found_sessions[iso] = {
                    "open": open_.isoformat("minutes"), "close": close.isoformat("minutes"),
                    "description": "Session found in the NSE bhavcopy archive (DATE1); hours not published there",
                    "source": window.evidence.get(day, BHAVCOPY_URL), "recorded_at": stamp}
        else:
            own_file = window.outcome.get(day) == "file"
            next_ok = window.outcome.get(day + timedelta(days=1)) != "error"
            definitive = own_file and next_ok and latest is not None and latest > day
            if not definitive:
                if expected and latest is not None and latest > day:
                    inconclusive.append(iso)
                day += timedelta(days=1)
                continue
            checked += 1
            served = sorted(window.file_dates.get(day, set()))
            proof = (f"{BHAVCOPY_URL.format(d=day)} served DATE1={[d.isoformat() for d in served]}; "
                     f"later session {latest.isoformat() if latest else '?'} exists")
            if day.weekday() < 5 or expected:
                verified[iso] = {"session": False, "evidence": proof, "verified_at": stamp}
            if expected:
                holidays_found.append(iso)
                found_sessions.pop(iso, None)
                found_holidays[iso] = {"description": "Unannounced closure (no NSE bhavcopy for this date)",
                                       "source": proof, "recorded_at": stamp}
        day += timedelta(days=1)
    return checked, sessions_found, holidays_found, inconclusive


def verify_nse_sessions(state_dir: str | Path, http: Any, *, now: datetime, days: int = VERIFY_DAYS,
                        documents: Any = None, store: CalendarStore | None = None) -> SyncReport:
    """Check the last ``days`` calendar days against the bhavcopy archive (ground truth for past dates).

    A date is a session iff an archive file embeds it in ``DATE1`` (files under the date's own name or
    the next day's - the archive's Muhurat quirk). A date is concluded closed only when the archive
    served its holiday behaviour (HTTP 200 with an earlier session's file) and a later session exists;
    404s and unparseable files are inconclusive and alerted, never turned into holidays.
    """
    store = store or CalendarStore(state_dir)
    report = SyncReport("nse_bhavcopy_verify", Market.IN.value, "unchanged")
    content = store.load(NSE)
    calendar = nse_calendar_from_snapshot(content)
    today = now.astimezone(IST).date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=max(1, days) - 1)
    report.details["window"] = [start.isoformat(), end.isoformat()]
    try:
        window = _fetch_bhavcopy_window(start, today, http, documents)
    except AccessDeniedError as exc:
        report.status = "refused"
        report.alert("WARNING", "NSE bhavcopy verification: source refused",
                     f"{exc} Calendar verification skipped; nothing changed.")
        return report

    new = json.loads(json.dumps(content))
    checked, sessions_found, holidays_found, inconclusive = _reconcile_window(
        window, start=start, end=end, calendar=calendar, new=new, stamp=_utc_iso(now))
    new["verified_through"] = end.isoformat()
    report.details.update(checked=checked, discovered_sessions=sessions_found, discovered_holidays=holidays_found,
                          inconclusive=inconclusive)
    if sessions_found:
        report.alert("WARNING", "NSE sessions found that the calendar did not know",
                     f"Bhavcopy archive shows trading on {sessions_found} (special/weekend sessions). Recorded as "
                     "special sessions.", dates=sessions_found)
    if holidays_found:
        report.alert("WARNING", "NSE unannounced holidays found",
                     f"No bhavcopy exists for expected sessions {holidays_found}. Recorded as closures.",
                     dates=holidays_found)
    if inconclusive:
        report.alert("WARNING", "NSE calendar verification inconclusive",
                     f"Expected sessions {inconclusive} have no readable archive file although later sessions "
                     "exist (404/unreadable). Not changed; check manually if it persists.", dates=inconclusive)
    if new != content:
        store.save(NSE, new, now=now)
        report.status = "updated"
    return report
