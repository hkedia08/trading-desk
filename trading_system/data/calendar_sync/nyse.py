"""Official NYSE hours-calendars page parsing, rule comparison and synchronisation."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from trading_system.core.models import Market

from ..calendars import US_SPECIAL_CLOSURES, USCalendar, us_early_closes, us_holidays
from ..errors import AccessDeniedError, DataUnavailableError, SchemaError, TransientSourceError
from .common import (
    NYSE,
    NYSE_CALENDAR_URL,
    NYSE_HOLIDAY_COUNT,
    NYSE_MAX_RULE_DISAGREEMENTS,
    PARSER_VERSION,
    CalendarValidationError,
    SyncReport,
    _clock,
    _strip_volatile,
    _utc_iso,
)
from .store import CalendarStore

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
_MONTH_RE = "|".join(_MONTHS)
_WEEKDAY_RE = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
_CELL_DATE = re.compile(rf"(?:\b({_WEEKDAY_RE}),?\s+)?\b({_MONTH_RE})\s+(\d{{1,2}})(?!\d)", re.I)
_FULL_DATE = re.compile(rf"(?:\b({_WEEKDAY_RE}),?\s+)?\b({_MONTH_RE})\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I)
_EARLY_RE = re.compile(r"close[sd]?\s+early\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b\.?", re.I)


class _TableRows(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[int, list[str]]] = []
        self.table = -1
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "table":
            self.table += 1
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append((self.table, self._row))
            self._row = None


@dataclass(frozen=True)
class NyseCalendarPage:
    years: tuple[int, ...]
    holidays: dict[int, dict[date, str]]
    early_closes: dict[date, tuple[time, str]]


def _make_date(year: int, month: str, day: str, weekday: str | None) -> date:
    try:
        value = date(year, [m.lower() for m in _MONTHS].index(month.lower()) + 1, int(day))
    except ValueError as exc:
        raise CalendarValidationError(f"Invalid NYSE date {month} {day} {year}.") from exc
    if weekday and weekday.lower() != value.strftime("%A").lower():
        raise CalendarValidationError(f"NYSE page says {month} {day}, {year} is a {weekday}; it is a {value:%A}.")
    return value


def parse_nyse_hours_calendar(page_html: str) -> NyseCalendarPage:
    """Parse NYSE's holiday table (``Holiday | 2026 | 2027 | ...``) and its early-close footnotes."""
    parser = _TableRows()
    parser.feed(page_html)
    parser.close()
    years: list[int] = []
    table = -2
    holidays: dict[int, dict[date, str]] = {}
    for index, row in parser.rows:
        if row and re.fullmatch(r"holidays?", row[0].strip(), re.I) and len(row) > 1 \
                and all(re.fullmatch(r"\d{4}", c.strip()) for c in row[1:]):
            years, table = [int(c) for c in row[1:]], index
            for year in years:
                holidays.setdefault(year, {})
            continue
        if not years or index != table or len(row) != len(years) + 1:
            continue
        name = row[0].replace("\ufffd", "'").strip()
        for year, cell in zip(years, row[1:], strict=True):
            match = _CELL_DATE.search(cell)
            if not match:
                continue
            day = _make_date(year, match[2], match[3], match[1])
            if day in holidays[year]:
                raise CalendarValidationError(f"Duplicate NYSE holiday {day}.")
            holidays[year][day] = name
    if not holidays or not any(holidays.values()):
        raise CalendarValidationError("NYSE holiday table not found on the hours-calendars page.")
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())
    early: dict[date, tuple[time, str]] = {}
    matches = list(_EARLY_RE.finditer(text))
    for i, match in enumerate(matches):
        stop = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        segment = text[match.end():min(stop, match.end() + 600)]
        segment = segment.split("All times")[0].split("*")[0]
        hour, minute = int(match[1]), int(match[2] or 0)
        try:
            close = _clock(hour, minute, match[3] + "m")
        except ValueError as exc:
            raise CalendarValidationError(f"Invalid NYSE early-close time {match[0]!r}.") from exc
        for found in _FULL_DATE.finditer(segment):
            day = _make_date(int(found[4]), found[2], found[3], found[1])
            early[day] = (close, "Early close (NYSE published)")
    return NyseCalendarPage(tuple(sorted(holidays)), holidays, early)


def validate_nyse_page(page: NyseCalendarPage, *, now: datetime) -> NyseCalendarPage:
    """Plausibility checks; returns the page restricted to early closes inside its published years."""
    today = now.astimezone(USCalendar.tz).date()
    bad = [y for y in page.years if not today.year - 1 <= y <= today.year + 5]
    if bad or not any(y >= today.year for y in page.years):
        raise CalendarValidationError(f"Implausible NYSE calendar years {list(page.years)} on {today}.")
    lo, hi = NYSE_HOLIDAY_COUNT
    for year, days in page.holidays.items():
        if not lo <= len(days) <= hi:
            raise CalendarValidationError(f"NYSE {year} table has {len(days)} holidays (expected {lo}-{hi}).")
        weekend = [d.isoformat() for d in days if d.weekday() >= 5]
        if weekend:
            raise CalendarValidationError(f"NYSE {year} holidays fall on weekends: {weekend}.")
    early: dict[date, tuple[time, str]] = {}
    for day, (close, description) in page.early_closes.items():
        if day.year not in page.holidays:
            continue
        if day.weekday() >= 5 or day in page.holidays[day.year]:
            raise CalendarValidationError(f"NYSE early close {day} is not a weekday session.")
        if not time(10, 0) <= close < time(16, 0):
            raise CalendarValidationError(f"Implausible NYSE early close {close} on {day}.")
        early[day] = (close, description)
    return NyseCalendarPage(page.years, page.holidays, early)


def compare_nyse_with_rules(page: NyseCalendarPage) -> dict[int, dict[str, list[str]]]:
    """Per year: page-only holidays/early closes and rule-only ones (ad-hoc historic closures excluded)."""
    out: dict[int, dict[str, list[str]]] = {}
    for year in page.years:
        rule_h = {d for d in us_holidays(year) if d not in US_SPECIAL_CLOSURES}
        page_h = set(page.holidays[year])
        rule_e = {d: time(13, 0) for d in us_early_closes(year)}
        page_e = {d: c for d, (c, _) in page.early_closes.items() if d.year == year}
        out[year] = {
            "extra_closures": sorted(d.isoformat() for d in page_h - rule_h),
            "rule_only_holidays": sorted(d.isoformat() for d in rule_h - page_h),
            "extra_early_closes": sorted(d.isoformat() for d, c in page_e.items() if rule_e.get(d) != c),
            "rule_only_early_closes": sorted(d.isoformat() for d in set(rule_e) - set(page_e)),
        }
    return out


def _apply_nyse_snapshot(content: dict[str, Any], page: NyseCalendarPage, diff: dict[int, dict[str, list[str]]],
                         *, fetched_at: str, sha256: str) -> dict[str, Any]:
    footnotes_found = bool(page.early_closes)
    new: dict[str, Any] = json.loads(json.dumps(content))
    published = new.setdefault("published_years", {})
    closures = new.setdefault("extra_closures", {})
    early = new.setdefault("early_closes", {})
    for year in page.years:
        published[str(year)] = {
            "holidays": {d.isoformat(): n for d, n in sorted(page.holidays[year].items())},
            "early_closes": {d.isoformat(): c.isoformat("minutes")
                             for d, (c, _) in sorted(page.early_closes.items()) if d.year == year},
            "source": NYSE_CALENDAR_URL, "fetched_at": fetched_at, "payload_sha256": sha256,
            "parser_version": PARSER_VERSION}
        for iso in [k for k in closures if k.startswith(f"{year}-")]:
            del closures[iso]
        for iso in diff[year]["extra_closures"]:
            closures[iso] = {"description": page.holidays[year][date.fromisoformat(iso)], "source": NYSE_CALENDAR_URL,
                             "recorded_at": fetched_at}
        if not footnotes_found:
            continue
        for iso in [k for k in early if k.startswith(f"{year}-")]:
            del early[iso]
        for iso in diff[year]["extra_early_closes"]:
            close, description = page.early_closes[date.fromisoformat(iso)]
            early[iso] = {"close": close.isoformat("minutes"), "description": description,
                          "source": NYSE_CALENDAR_URL, "recorded_at": fetched_at}
        for iso in diff[year]["rule_only_early_closes"]:
            if iso not in closures:
                early[iso] = {"close": "16:00", "description": "Regular close: no early close published by NYSE",
                              "source": NYSE_CALENDAR_URL, "recorded_at": fetched_at}
    new["last_fetch"] = {"source": NYSE_CALENDAR_URL, "fetched_at": fetched_at, "payload_sha256": sha256,
                         "parser_version": PARSER_VERSION, "years": list(page.years)}
    return new


def _emit_nyse_diff_alerts(report: SyncReport, diff: dict[int, dict[str, list[str]]],
                           *, footnotes_found: bool) -> None:
    for year, d in sorted(diff.items()):
        if d["extra_closures"]:
            report.alert("WARNING", f"NYSE {year}: closures beyond the holiday rules",
                         f"NYSE publishes closures on {d['extra_closures']}; recorded (market closed).", year=year,
                         dates=d["extra_closures"])
        if d["rule_only_holidays"]:
            report.alert("WARNING", f"NYSE {year}: rule holidays not in the published table",
                         f"Rules close the market on {d['rule_only_holidays']} but NYSE does not list them; kept "
                         "closed (conservative) until resolved.", year=year, dates=d["rule_only_holidays"])
        if footnotes_found and (d["extra_early_closes"] or d["rule_only_early_closes"]):
            report.alert("WARNING", f"NYSE {year}: early closes differ from the rules",
                         f"Published-only {d['extra_early_closes']}, rule-only {d['rule_only_early_closes']}; "
                         "the published schedule is used.", year=year, **{k: d[k] for k in
                                                                          ("extra_early_closes",
                                                                           "rule_only_early_closes")})
    if not footnotes_found:
        report.alert("WARNING", "NYSE early-close footnotes not found",
                     "The page's early-close notes could not be read; rule-based early closes are kept.")


def sync_nyse_calendar(state_dir: str | Path, http: Any, *, now: datetime,
                       store: CalendarStore | None = None) -> SyncReport:
    """Fetch NYSE's published calendar, validate it against the rules and persist officially published changes."""
    store = store or CalendarStore(state_dir)
    report = SyncReport("nyse_hours_calendar", Market.US.value)
    content = store.load(NYSE)
    try:
        response = http.get(NYSE_CALENDAR_URL)
    except AccessDeniedError as exc:
        report.status = "refused"
        report.alert("WARNING", "NYSE calendar: source refused",
                     f"{exc} Rule-based calendar and last good snapshot kept; no bypass attempted.")
        return report
    except (TransientSourceError, DataUnavailableError) as exc:
        report.status = "unavailable"
        report.alert("WARNING", "NYSE calendar page unavailable", f"{exc} Last good calendar kept.")
        return report
    fetched_at = _utc_iso(getattr(response, "fetched_at", now))
    report.details.update(payload_sha256=response.sha256, fetched_at=fetched_at)
    try:
        page = validate_nyse_page(parse_nyse_hours_calendar(response.text), now=now)
        diff = compare_nyse_with_rules(page)
        for year, d in diff.items():
            disagreements = len(d["extra_closures"]) + len(d["rule_only_holidays"])
            if disagreements > NYSE_MAX_RULE_DISAGREEMENTS:
                raise CalendarValidationError(
                    f"NYSE {year} table disagrees with the holiday rules on {disagreements} dates "
                    f"({d['extra_closures'] + d['rule_only_holidays']}); likely a misparse.")
    except SchemaError as exc:
        report.status = "rejected"
        store.save_raw("nyse-hours-calendars-rejected", response.content, now=now, ext="html")
        report.alert("ERROR", "NYSE calendar page rejected", f"{exc} The previous calendar is kept.",
                     payload_sha256=response.sha256)
        return report
    report.details["years"] = list(page.years)
    new = _apply_nyse_snapshot(content, page, diff, fetched_at=fetched_at, sha256=response.sha256)
    store.save_raw("nyse-hours-calendars", response.content, now=now, ext="html")
    previous_years = {int(y) for y in content.get("published_years", {})}
    _emit_nyse_diff_alerts(report, diff, footnotes_found=bool(page.early_closes))
    new_years = sorted(set(page.years) - previous_years)
    if _strip_volatile(new) == _strip_volatile(content):
        report.status = "unchanged"
        return report
    store.save(NYSE, new, now=now)
    report.status = "updated"
    if new_years:
        report.alert("INFO", "NYSE published calendar synced", f"Official NYSE holiday tables for {new_years} "
                     "recorded and checked against the rules.", years=new_years)
    report.details["comparison"] = {str(y): d for y, d in diff.items()}
    return report
