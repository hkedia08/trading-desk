"""Exchange trading calendars for NSE (India, IST) and NYSE/Nasdaq (US, ET).

* ``NSECalendar`` uses the official NSE cash-market holiday list (bundled
  snapshot, refreshable from the NSE holiday-master endpoint) plus explicit
  special sessions (Muhurat, Budget-day weekend sessions, DR drills). Years with
  no verified holiday list raise ``CalendarCoverageError`` - nothing is guessed.
* ``USCalendar`` is rule-based (NYSE holiday rules, 13:00 early closes) plus a
  list of known ad-hoc closures. Future ad-hoc closures cannot be predicted.

``calendar_sync`` keeps both up to date automatically (official NSE holiday list,
NYSE hours-calendars page, NSE bhavcopy archive as ground truth for past dates);
production code obtains calendars via ``calendar_sync.load_calendars(state_dir)``.

Session completeness compares an aware ``now`` with the exchange-local close
plus a settlement buffer, so IST/ET conversions never depend on the host clock.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from importlib import resources
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.core.models import Market

from .errors import CalendarCoverageError, SchemaError

IST = ZoneInfo("Asia/Kolkata")
ET = ZoneInfo("America/New_York")
NSE_HOLIDAY_MASTER_URL = "https://www.nseindia.com/api/holiday-master?type=trading"


@dataclass(frozen=True)
class SessionHours:
    open: time
    close: time
    kind: str = "regular"  # regular | early_close | special
    description: str = ""


class ExchangeCalendar(ABC):
    market: Market
    tz: ZoneInfo
    completion_buffer: timedelta

    @abstractmethod
    def session_hours(self, d: date) -> SessionHours | None:
        """Hours for a trading session on ``d``; ``None`` when the exchange is closed."""

    def is_session(self, d: date) -> bool:
        return self.session_hours(d) is not None

    def sessions(self, start: date, end: date) -> list[date]:
        return [d for d in _days(start, end) if self.is_session(d)]

    def next_session(self, d: date, *, max_days: int = 20) -> date:
        for offset in range(1, max_days + 1):
            candidate = d + timedelta(days=offset)
            if self.is_session(candidate):
                return candidate
        raise CalendarCoverageError(f"No {self.market.value} session within {max_days} days after {d}.")

    def previous_session(self, d: date, *, max_days: int = 20) -> date:
        for offset in range(1, max_days + 1):
            candidate = d - timedelta(days=offset)
            if self.is_session(candidate):
                return candidate
        raise CalendarCoverageError(f"No {self.market.value} session within {max_days} days before {d}.")

    def session_close(self, d: date) -> datetime:
        hours = self.session_hours(d)
        if hours is None:
            raise ValueError(f"{d} is not a {self.market.value} trading session.")
        return datetime.combine(d, hours.close, tzinfo=self.tz)

    def session_open(self, d: date) -> datetime:
        hours = self.session_hours(d)
        if hours is None:
            raise ValueError(f"{d} is not a {self.market.value} trading session.")
        return datetime.combine(d, hours.open, tzinfo=self.tz)

    def is_session_complete(self, d: date, now: datetime | None = None) -> bool:
        """True once ``d`` was a session and its close (+ buffer) is in the past."""
        now = _aware(now)
        if not self.is_session(d):
            return False
        return now >= self.session_close(d) + self.completion_buffer

    def last_completed_session(self, now: datetime | None = None) -> date:
        now = _aware(now)
        local_day = now.astimezone(self.tz).date()
        candidate = local_day if self.is_session(local_day) else self.previous_session(local_day)
        if self.is_session_complete(candidate, now):
            return candidate
        return self.previous_session(candidate)

    def local_date(self, now: datetime | None = None) -> date:
        return _aware(now).astimezone(self.tz).date()

    def is_open(self, now: datetime | None = None) -> bool:
        now = _aware(now)
        day = now.astimezone(self.tz).date()
        if not self.is_session(day):
            return False
        return self.session_open(day) <= now < self.session_close(day)


def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Calendar 'now' must be timezone-aware.")
    return now


def _days(start: date, end: date) -> Iterator[date]:
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# ---------------------------------------------------------------------------- NSE


@dataclass(frozen=True)
class SpecialSession:
    day: date
    hours: SessionHours
    source: str = ""


@dataclass
class NSECalendar(ExchangeCalendar):
    """NSE cash-market (CM segment) calendar from official holiday lists."""

    holidays: dict[date, str]
    covered_years: frozenset[int]
    special_sessions: dict[date, SpecialSession] = field(default_factory=dict)
    regular: SessionHours = SessionHours(time(9, 15), time(15, 30))
    completion_buffer: timedelta = timedelta(minutes=30)
    provenance: dict[str, Any] = field(default_factory=dict)

    market = Market.IN
    tz = IST

    def session_hours(self, d: date) -> SessionHours | None:
        special = self.special_sessions.get(d)
        if special is not None:
            return special.hours
        if d.year not in self.covered_years:
            raise CalendarCoverageError(
                f"No verified NSE holiday list for {d.year}; refusing to guess the calendar."
            )
        if d.weekday() >= 5 or d in self.holidays:
            return None
        return self.regular

    def holiday_name(self, d: date) -> str | None:
        return self.holidays.get(d)

    @classmethod
    def bundled(cls) -> NSECalendar:
        return _bundled_nse()

    @classmethod
    def from_resource(cls, payload: Mapping[str, Any]) -> NSECalendar:
        try:
            regular = payload.get("regular_hours", {"open": "09:15", "close": "15:30"})
            holidays: dict[date, str] = {}
            years: set[int] = set()
            for year, entry in payload["years"].items():
                years.add(int(year))
                for iso, name in entry["holidays"].items():
                    holidays[date.fromisoformat(iso)] = name
            specials = {}
            for row in payload.get("special_sessions", []):
                day = date.fromisoformat(row["date"])
                specials[day] = SpecialSession(
                    day,
                    SessionHours(time.fromisoformat(row["open"]), time.fromisoformat(row["close"]),
                                 "special", row.get("description", "")),
                    row.get("source", ""),
                )
        except (KeyError, TypeError, ValueError) as exc:
            raise SchemaError(f"Invalid NSE calendar resource: {exc}") from exc
        return cls(
            holidays=holidays,
            covered_years=frozenset(years),
            special_sessions=specials,
            regular=SessionHours(time.fromisoformat(regular["open"]), time.fromisoformat(regular["close"])),
            provenance={"years": {y: {k: v for k, v in e.items() if k != "holidays"}
                                  for y, e in payload["years"].items()}},
        )

    def with_holiday_master(self, payload: Mapping[str, Any], *, source: str = NSE_HOLIDAY_MASTER_URL,
                            segment: str = "CM") -> NSECalendar:
        """Return a calendar that also trusts an official holiday-master payload's years."""
        holidays = parse_nse_holiday_master(payload, segment=segment)
        if not holidays:
            raise SchemaError("NSE holiday-master payload has no cash-market holidays.")
        years = {d.year for d in holidays}
        merged = {d: n for d, n in self.holidays.items() if d.year not in years}
        merged.update(holidays)
        provenance = dict(self.provenance)
        provenance.setdefault("overrides", []).append({"source": source, "years": sorted(years)})
        return NSECalendar(merged, self.covered_years | frozenset(years), dict(self.special_sessions),
                           self.regular, self.completion_buffer, provenance)

    def with_special_session(self, day: date, open_: time, close: time, *, description: str = "",
                             source: str = "") -> NSECalendar:
        specials = dict(self.special_sessions)
        specials[day] = SpecialSession(day, SessionHours(open_, close, "special", description), source)
        return NSECalendar(dict(self.holidays), self.covered_years, specials, self.regular,
                           self.completion_buffer, dict(self.provenance))


def parse_nse_holiday_master(payload: Mapping[str, Any], *, segment: str = "CM") -> dict[date, str]:
    """Parse ``/api/holiday-master?type=trading`` (``{"CM": [{"tradingDate": "26-Jan-2026", ...}]}``)."""
    try:
        rows = payload[segment]
        return {datetime.strptime(row["tradingDate"], "%d-%b-%Y").replace(tzinfo=UTC).date():
                str(row.get("description", "")).strip()
                for row in rows}
    except (KeyError, TypeError, ValueError) as exc:
        raise SchemaError(f"Invalid NSE holiday-master payload: {exc}") from exc


@lru_cache(maxsize=1)
def _bundled_nse() -> NSECalendar:
    text = resources.files("trading_system.data.resources").joinpath("nse_calendar.json").read_text("utf-8")
    return NSECalendar.from_resource(json.loads(text))


# ----------------------------------------------------------------------------- US


def _easter(year: int) -> date:
    """Anonymous Gregorian computus."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = ((h + l_ - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


# Known unscheduled full-day NYSE closures (weather, national days of mourning, 9/11).
US_SPECIAL_CLOSURES: dict[date, str] = {
    date(2001, 9, 11): "September 11 attacks", date(2001, 9, 12): "September 11 attacks",
    date(2001, 9, 13): "September 11 attacks", date(2001, 9, 14): "September 11 attacks",
    date(2004, 6, 11): "National Day of Mourning (Reagan)",
    date(2007, 1, 2): "National Day of Mourning (Ford)",
    date(2012, 10, 29): "Hurricane Sandy", date(2012, 10, 30): "Hurricane Sandy",
    date(2018, 12, 5): "National Day of Mourning (G.H.W. Bush)",
    date(2025, 1, 9): "National Day of Mourning (Carter)",
}


@lru_cache(maxsize=256)
def us_holidays(year: int) -> dict[date, str]:
    """NYSE full-day holidays for ``year`` (rules effective since 2000)."""
    out: dict[date, str] = {}
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # Saturday New Year's Day is not observed on Dec 31.
        out[_observed(new_year)] = "New Year's Day"
    out[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    out[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    out[_easter(year) - timedelta(days=2)] = "Good Friday"
    out[_last_weekday(year, 5, 0)] = "Memorial Day"
    if year >= 2022:
        out[_observed(date(year, 6, 19))] = "Juneteenth National Independence Day"
    out[_observed(date(year, 7, 4))] = "Independence Day"
    out[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    out[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    out[_observed(date(year, 12, 25))] = "Christmas Day"
    for d, name in US_SPECIAL_CLOSURES.items():
        if d.year == year:
            out[d] = name
    return out


@lru_cache(maxsize=256)
def us_early_closes(year: int) -> dict[date, str]:
    """13:00 ET early closes: Jul 3, day after Thanksgiving, Christmas Eve (when weekdays)."""
    out: dict[date, str] = {}
    holidays = us_holidays(year)
    july3 = date(year, 7, 3)
    if july3.weekday() < 5 and july3 not in holidays:
        out[july3] = "Independence Day eve"
    out[_nth_weekday(year, 11, 3, 4) + timedelta(days=1)] = "Day after Thanksgiving"
    eve = date(year, 12, 24)
    if eve.weekday() < 5 and eve not in holidays:
        out[eve] = "Christmas Eve"
    return out


@dataclass
class USCalendar(ExchangeCalendar):
    """NYSE/Nasdaq regular-hours calendar (09:30-16:00 ET; 13:00 early closes)."""

    first_year: int = 2000
    last_year: int = 2100
    completion_buffer: timedelta = timedelta(minutes=15)
    extra_closures: dict[date, str] = field(default_factory=dict)
    # Officially published early closes beyond the rules: {day: (close time ET, description)}.
    extra_early_closes: dict[date, tuple[time, str]] = field(default_factory=dict)
    # Years for which NYSE's published holiday table was synced (see ``calendar_sync``).
    published_years: frozenset[int] = frozenset()
    provenance: dict[str, Any] = field(default_factory=dict)

    market = Market.US
    tz = ET

    def session_hours(self, d: date) -> SessionHours | None:
        if not self.first_year <= d.year <= self.last_year:
            raise CalendarCoverageError(f"US calendar rules are not validated for {d.year}.")
        if d.weekday() >= 5 or d in us_holidays(d.year) or d in self.extra_closures:
            return None
        published = self.extra_early_closes.get(d)
        if published is not None:
            # A published 16:00 close cancels a rule-based early close for that day.
            kind = "regular" if published[0] >= time(16, 0) else "early_close"
            return SessionHours(time(9, 30), published[0], kind, published[1])
        early = us_early_closes(d.year).get(d)
        if early:
            return SessionHours(time(9, 30), time(13, 0), "early_close", early)
        return SessionHours(time(9, 30), time(16, 0))

    def holiday_name(self, d: date) -> str | None:
        return self.extra_closures.get(d) or us_holidays(d.year).get(d)


# ----------------------------------------------------------------------- registry

CalendarRegistry = Mapping[Market, ExchangeCalendar]


def default_calendars() -> dict[Market, ExchangeCalendar]:
    return {Market.IN: NSECalendar.bundled(), Market.US: USCalendar()}


def fetch_nse_holiday_master(http: Any) -> tuple[dict[str, Any], str]:
    """Fetch the official holiday list. Returns (payload, sha256). May be denied without cookies."""
    response = http.get(NSE_HOLIDAY_MASTER_URL)
    try:
        payload = response.json()
    except ValueError as exc:
        raise SchemaError("NSE holiday-master did not return JSON.") from exc
    parse_nse_holiday_master(payload)
    return payload, response.sha256


class CalendarMixin:
    """Implements the calendar half of ``MarketDataProvider`` from a registry."""

    calendars: CalendarRegistry
    now_fn: Callable[[], datetime]

    def calendar(self, market: Market) -> ExchangeCalendar:
        try:
            return self.calendars[market]
        except KeyError as exc:
            raise CalendarCoverageError(f"No calendar configured for {market.value}.") from exc

    def is_session_complete(self, market: Market, d: date) -> bool:
        return self.calendar(market).is_session_complete(d, self.now_fn())

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        return self.calendar(market).sessions(start, end)
