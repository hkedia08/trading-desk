"""Official NSE trading-holiday list parsing, validation and synchronisation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from trading_system.core.models import Market

from ..calendars import IST, NSE_HOLIDAY_MASTER_URL, NSECalendar, SessionHours, SpecialSession
from ..errors import AccessDeniedError, DataUnavailableError, SchemaError, TransientSourceError
from .common import (
    BUNDLED_NSE_VERIFIED_THROUGH,
    NSE,
    NSE_HOLIDAY_COUNT,
    NSE_HOME_URL,
    PARSER_VERSION,
    CalendarValidationError,
    SyncReport,
    _clock,
    _strip_volatile,
    _utc_iso,
    log,
)
from .store import CalendarStore, nse_calendar_from_snapshot


@dataclass(frozen=True)
class NseHolidayList:
    holidays: dict[int, dict[date, str]]
    special_sessions: dict[date, SpecialSession]
    unparsed_sessions: dict[date, str]
    rows: int


_SESSION_RE = re.compile(
    r"(\d{1,2})[:.](\d{2})\s*([ap]\.?\s*m\.?)?\s*(?:-|\u2013|to)\s*(\d{1,2})[:.](\d{2})\s*([ap]\.?\s*m\.?)?", re.I)


def parse_session_window(text: str) -> tuple[time, time] | None:
    """``"18:15-19:15"`` / ``"6:15 PM - 7:15 PM"`` -> (open, close); ``None`` if not unambiguous."""
    match = _SESSION_RE.search(text)
    if not match:
        return None
    try:
        open_ = _clock(int(match[1]), int(match[2]), match[3] or match[6])
        close = _clock(int(match[4]), int(match[5]), match[6] or match[3])
    except ValueError:
        return None
    return (open_, close) if open_ < close else None


def parse_nse_holiday_rows(payload: Any, *, segment: str = "CM") -> NseHolidayList:
    """Strict parse of the holiday-master payload (schema, duplicates, weekday labels, session windows)."""
    if not isinstance(payload, Mapping):
        raise CalendarValidationError("NSE holiday-master payload is not a JSON object.")
    rows = payload.get(segment)
    if not isinstance(rows, list) or not rows:
        raise CalendarValidationError(f"NSE holiday-master payload has no '{segment}' rows.")
    holidays: dict[int, dict[date, str]] = {}
    specials: dict[date, SpecialSession] = {}
    unparsed: dict[date, str] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping) or not isinstance(row.get("tradingDate"), str):
            raise CalendarValidationError(f"NSE holiday row {index} has no tradingDate.")
        try:
            day = datetime.strptime(row["tradingDate"].strip(), "%d-%b-%Y").replace(tzinfo=UTC).date()
        except ValueError as exc:
            raise CalendarValidationError(f"NSE holiday row {index}: bad tradingDate {row['tradingDate']!r}") from exc
        if any(day in days for days in holidays.values()):
            raise CalendarValidationError(f"Duplicate NSE holiday date {day}.")
        label = row.get("weekDay")
        if isinstance(label, str) and label.strip() and label.strip().lower() != day.strftime("%A").lower():
            raise CalendarValidationError(f"NSE holiday {day} is a {day:%A}, payload says {label!r}.")
        description = row.get("description")
        if not isinstance(description, str):
            raise CalendarValidationError(f"NSE holiday {day} has no description.")
        holidays.setdefault(day.year, {})[day] = description.strip()
        windows = [str(row[key]).strip() for key in ("morning_session", "evening_session")
                   if row.get(key) not in (None, "", "-")]
        if windows:
            parsed = [parse_session_window(w) for w in windows]
            if all(p is not None for p in parsed):
                opens = [p[0] for p in parsed if p is not None]
                closes = [p[1] for p in parsed if p is not None]
                specials[day] = SpecialSession(
                    day, SessionHours(min(opens), max(closes), "special", f"{description.strip()} (special session)"),
                    NSE_HOLIDAY_MASTER_URL)
            else:
                unparsed[day] = "; ".join(windows)
    return NseHolidayList(holidays, specials, unparsed, len(rows))


def _verified_status(day: date, verified: Mapping[str, Any]) -> bool | None:
    entry = verified.get(day.isoformat())
    if isinstance(entry, Mapping) and "session" in entry:
        return bool(entry["session"])
    bundled = NSECalendar.bundled()
    if day <= BUNDLED_NSE_VERIFIED_THROUGH and day.year in bundled.covered_years:
        return bundled.is_session(day)
    return None


def validate_nse_list(parsed: NseHolidayList, *, now: datetime, current: NSECalendar,
                      verified: Mapping[str, Any], discovered: Mapping[str, Any] | None = None,
                      ) -> dict[int, dict[str, list[str]]]:
    """Reject implausible lists; return per-year ``{"added": [...], "removed": [...]}`` vs ``current``.

    ``discovered`` holidays (bhavcopy-proven closures) stay in force whatever the official list says, so
    they are excluded from the comparison.
    """
    today = now.astimezone(IST).date()
    bad_years = [y for y in parsed.holidays if not today.year - 1 <= y <= today.year + 1]
    if bad_years:
        raise CalendarValidationError(f"Implausible NSE holiday year(s) {sorted(bad_years)} fetched on {today}.")
    lo, hi = NSE_HOLIDAY_COUNT
    proven_closed = {date.fromisoformat(iso) for iso in (discovered or {})}
    changes: dict[int, dict[str, list[str]]] = {}
    for year, days in sorted(parsed.holidays.items()):
        if not lo <= len(days) <= hi:
            raise CalendarValidationError(f"NSE {year} list has {len(days)} holidays (expected {lo}-{hi}).")
        old = ({d for d in current.holidays if d.year == year} - proven_closed
               if year in current.covered_years else set())
        added, removed = sorted(set(days) - old), sorted(old - set(days))
        for day in sorted(set(added) | set(removed)):
            if day >= today or day.weekday() >= 5 or day in current.special_sessions or day in proven_closed:
                continue
            known = _verified_status(day, verified)
            becomes_session = day not in days
            if known is not None and known != becomes_session:
                state = "session" if known else "holiday"
                raise CalendarValidationError(
                    f"NSE list would change verified past {state} {day}; rejected (bhavcopy archive is ground truth).")
        if added or removed or year not in current.covered_years:
            changes[year] = {"added": [d.isoformat() for d in added], "removed": [d.isoformat() for d in removed]}
    return changes


def fetch_nse_holiday_master_response(http: Any) -> Any:
    """GET the public homepage (ordinary cookies), then the holiday-master API. Denials propagate."""
    try:
        http.get(NSE_HOME_URL, headers={"Accept": "text/html,application/xhtml+xml"})
    except (DataUnavailableError, TransientSourceError) as exc:
        log.info("NSE homepage unavailable (%s); requesting the holiday list directly", exc)
    return http.get(NSE_HOLIDAY_MASTER_URL)


def sync_nse_holidays(state_dir: str | Path, http: Any, *, now: datetime,
                      store: CalendarStore | None = None) -> SyncReport:
    """Fetch, validate and persist the official NSE trading-holiday list (keeps last good on any failure)."""
    store = store or CalendarStore(state_dir)
    report = SyncReport("nse_holiday_master", Market.IN.value)
    content = store.load(NSE)
    current = nse_calendar_from_snapshot(content)
    try:
        response = fetch_nse_holiday_master_response(http)
    except AccessDeniedError as exc:
        report.status = "refused"
        report.alert("WARNING", "NSE holiday list: source refused",
                     f"{exc} The last good calendar is kept; no bypass is attempted. The next scheduled sync retries.",
                     source=NSE_HOLIDAY_MASTER_URL)
        return report
    except (TransientSourceError, DataUnavailableError) as exc:
        report.status = "unavailable"
        report.alert("WARNING", "NSE holiday list unavailable", f"{exc} The last good calendar is kept.",
                     source=NSE_HOLIDAY_MASTER_URL)
        return report
    fetched_at = _utc_iso(getattr(response, "fetched_at", now))
    report.details.update(payload_sha256=response.sha256, fetched_at=fetched_at)
    try:
        parsed = parse_nse_holiday_rows(response.json())
        changes = validate_nse_list(parsed, now=now, current=current, verified=dict(content.get("verified", {})),
                                    discovered=dict(content.get("discovered_holidays", {})))
    except (ValueError, SchemaError) as exc:
        report.status = "rejected"
        store.save_raw("nse-holiday-master-rejected", response.content, now=now, ext="json")
        report.alert("ERROR", "NSE holiday list rejected",
                     f"{exc} The previous calendar is kept.", payload_sha256=response.sha256)
        return report
    report.details["years"] = sorted(parsed.holidays)
    provenance = {"source": NSE_HOLIDAY_MASTER_URL, "fetched_at": fetched_at, "payload_sha256": response.sha256,
                  "parser_version": PARSER_VERSION, "years": sorted(parsed.holidays)}
    new = json.loads(json.dumps(content))
    years = new.setdefault("years", {})
    for year, days in parsed.holidays.items():
        years[str(year)] = {"holidays": {d.isoformat(): n for d, n in sorted(days.items())},
                            **{k: v for k, v in provenance.items() if k != "years"}, "rows": len(days)}
    specials = new.setdefault("special_sessions", {})
    new_specials = []
    for day, special in parsed.special_sessions.items():
        entry = {"open": special.hours.open.isoformat("minutes"), "close": special.hours.close.isoformat("minutes"),
                 "description": special.hours.description, "source": NSE_HOLIDAY_MASTER_URL,
                 "recorded_at": fetched_at}
        old_entry = specials.get(day.isoformat(), {})
        if (old_entry.get("open"), old_entry.get("close")) != (entry["open"], entry["close"]):
            new_specials.append(day.isoformat())
            specials[day.isoformat()] = entry
    changed = _strip_volatile(new) != _strip_volatile(content)
    new["last_fetch"] = provenance
    store.save_raw("nse-holiday-master", response.content, now=now, ext="json")
    if not changed:
        report.status = "unchanged"
        return report
    store.save(NSE, new, now=now)
    report.status = "updated"
    for year, diff in sorted(changes.items()):
        if year not in current.covered_years:
            report.alert("INFO", f"NSE {year} holiday list synced",
                         f"{len(parsed.holidays[year])} official holidays for {year} recorded; {year} sessions are "
                         "now resolvable.", year=year, payload_sha256=response.sha256)
        else:
            report.alert("WARNING", f"NSE {year} holiday list changed",
                         f"Added {diff['added'] or 'none'}; removed {diff['removed'] or 'none'} (official list).",
                         year=year, **diff)
    if new_specials:
        report.alert("INFO", "NSE special sessions recorded", f"From the holiday-master payload: {new_specials}",
                     dates=new_specials)
    if parsed.unparsed_sessions:
        report.alert("WARNING", "NSE special-session timings not understood",
                     f"Ignored (not guessed): { {d.isoformat(): t for d, t in parsed.unparsed_sessions.items()} }")
    report.details["changes"] = {str(y): c for y, c in changes.items()}
    return report
