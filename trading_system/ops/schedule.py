"""Market-aware scheduling.

Each market's daily run fires at the first ``run_time`` (wall clock in ``run_timezone``) at or after
that session's exchange-local close. Defaults: IN 19:00 IST (NSE closes 15:30 IST; bhavcopy published;
Muhurat closes by 16:15), US 09:00 IST the morning after the U.S. session (it closed at 01:30 IST in
EDT / 02:30 IST in EST; the next open is 19:00 / 20:00 IST). Session close times are expressed in the
exchange zone and converted with the tz database, so U.S. DST needs no manual change. A session's
run is "due" once its run time has passed and it is within ``max_catchup`` (older sessions are not
traded on stale data; catch-up ends before the next open).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Market

from .config import MarketSchedule


class TradingCalendar(Protocol):
    def is_trading_day(self, market: Market, d: date) -> bool: ...


class WeekdayCalendar:
    """Weekday-only calendar with optional explicit holiday lists (fallback)."""

    def __init__(self, holidays: Mapping[Market, Iterable[date]] | None = None,
                 weekdays: Mapping[Market, Iterable[int]] | None = None) -> None:
        self.holidays = {m: set(ds) for m, ds in (holidays or {}).items()}
        self.weekdays = {m: set(ws) for m, ws in (weekdays or {}).items()}

    def is_trading_day(self, market: Market, d: date) -> bool:
        if d.weekday() not in self.weekdays.get(market, {0, 1, 2, 3, 4}):
            return False
        return d not in self.holidays.get(market, set())

    @classmethod
    def from_schedules(cls, schedules: Mapping[Market, MarketSchedule]) -> WeekdayCalendar:
        hol = {m: load_holidays(s.holidays_file) for m, s in schedules.items() if s.holidays_file}
        return cls(hol, {m: s.weekdays for m, s in schedules.items()})


class ProviderCalendar:
    """Adapter: use a ``MarketDataProvider.trading_calendar`` (exchange calendar) when available."""

    def __init__(self, provider: MarketDataProvider, fallback: TradingCalendar | None = None) -> None:
        self.provider = provider
        self.fallback = fallback or WeekdayCalendar()
        self._cache: dict[tuple[Market, int], set[date]] = {}

    def is_trading_day(self, market: Market, d: date) -> bool:
        key = (market, d.year)
        if key not in self._cache:
            try:
                self._cache[key] = set(self.provider.trading_calendar(market, date(d.year, 1, 1),
                                                                      date(d.year, 12, 31)))
            except Exception:
                return self.fallback.is_trading_day(market, d)
        return d in self._cache[key]


def load_holidays(path: Path | None) -> set[date]:
    if path is None:
        return set()
    out: set[date] = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        token = line.split("#", 1)[0].strip().split(",")[0].strip()
        if token:
            out.add(date.fromisoformat(token))
    return out


def scheduled_run_at(schedule: MarketSchedule, session_date: date) -> datetime:
    """Timezone-aware run time for a session.

    With ``session_close`` set: the first ``run_time`` in ``run_timezone`` (default: the exchange zone)
    at or after the exchange-local close of ``session_date``. Otherwise: ``run_time`` on the session
    date in the exchange zone (legacy behaviour).
    """
    if schedule.session_close is None:
        return datetime.combine(session_date, schedule.run_time, tzinfo=schedule.timezone)
    run_tz = schedule.run_timezone or schedule.timezone
    close = datetime.combine(session_date, schedule.session_close, tzinfo=schedule.timezone)
    local_day = close.astimezone(run_tz).date()
    candidate = datetime.combine(local_day, schedule.run_time, tzinfo=run_tz)
    if candidate < close:
        candidate = datetime.combine(local_day + timedelta(days=1), schedule.run_time, tzinfo=run_tz)
    return candidate


@dataclass(frozen=True)
class DueDecision:
    market: Market
    session_date: date | None
    run_at: datetime | None
    due: bool
    reason: str


def latest_session(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime,
                   *, lookback_days: int = 14) -> date | None:
    """Most recent trading session whose scheduled run time is <= now."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local_today = now.astimezone(schedule.timezone).date()
    for back in range(lookback_days + 1):
        d = local_today - timedelta(days=back)
        if calendar.is_trading_day(schedule.market, d) and scheduled_run_at(schedule, d) <= now:
            return d
    return None


def next_run(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime,
             *, horizon_days: int = 30) -> tuple[date, datetime] | None:
    local_today = now.astimezone(schedule.timezone).date()
    for ahead in range(-1, horizon_days + 1):
        d = local_today + timedelta(days=ahead)
        if calendar.is_trading_day(schedule.market, d):
            at = scheduled_run_at(schedule, d)
            if at > now:
                return d, at
    return None


def due_decision(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime) -> DueDecision:
    session = latest_session(schedule, calendar, now)
    if session is None:
        return DueDecision(schedule.market, None, None, False, "no recent trading session")
    at = scheduled_run_at(schedule, session)
    if now - at > schedule.max_catchup:
        return DueDecision(schedule.market, session, at, False,
                           f"session {session} run window expired ({schedule.max_catchup} catch-up)")
    return DueDecision(schedule.market, session, at, True, "due")
