"""Market-aware scheduling.

Each market's daily run fires at the first ``run_time`` (wall clock in ``run_timezone``) at or after
that session's exchange-local close. Defaults: IN 19:00 IST (NSE closes 15:30 IST; bhavcopy published;
Muhurat closes by 16:15), US 09:00 IST the morning after the U.S. session (it closed at 01:30 IST in
EDT / 02:30 IST in EST; the next open is 19:00 / 20:00 IST). Session close times are expressed in the
exchange zone and converted with the tz database, so U.S. DST needs no manual change. A session's
run is "due" once its run time has passed and it is within ``max_catchup`` (older sessions are not
traded on stale data; catch-up ends before the next open).

When the calendar also knows the session's actual close (:class:`ExchangeTradingCalendar`), the run
is never scheduled before it either (e.g. a Muhurat session closing after the nominal close).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Market

from .config import MarketSchedule

log = logging.getLogger("trading_system.ops.schedule")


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
                log.debug("provider calendar unavailable for %s %d; weekday fallback", market.value, d.year,
                          exc_info=True)
                return self.fallback.is_trading_day(market, d)
        return d in self._cache[key]


class ExchangeTradingCalendar:
    """``TradingCalendar`` backed by the data layer's verified exchange calendars.

    Knows holidays, special sessions (Muhurat, Budget-day weekends) and early closes. Years the
    exchange calendar does not cover (e.g. NSE before the official list is synced) fall back to
    ``fallback`` (weekday calendar) with a warning. Dates in ``extra_holidays`` (the optional
    ``schedule.<M>.holidays_file``) are always closed.
    """

    def __init__(self, calendars: Mapping[Market, Any] | None = None, *,
                 fallback: TradingCalendar | None = None,
                 extra_holidays: Mapping[Market, Iterable[date]] | None = None) -> None:
        if calendars is None:
            from trading_system.data.calendars import default_calendars

            calendars = default_calendars()
        self.calendars = dict(calendars)
        self.fallback = fallback or WeekdayCalendar()
        self.extra_holidays = {m: set(ds) for m, ds in (extra_holidays or {}).items()}
        self._warned: set[tuple[Market, int]] = set()

    @classmethod
    def from_schedules(cls, schedules: Mapping[Market, MarketSchedule],
                       calendars: Mapping[Market, Any] | None = None) -> ExchangeTradingCalendar:
        return cls(calendars, fallback=WeekdayCalendar.from_schedules(schedules),
                   extra_holidays={m: load_holidays(s.holidays_file) for m, s in schedules.items()
                                   if s.holidays_file})

    def _uncovered(self, market: Market, d: date, exc: Exception) -> None:
        if (market, d.year) not in self._warned:
            self._warned.add((market, d.year))
            log.warning("exchange calendar unavailable for %s %s (%s); using weekday fallback",
                        market.value, d.year, exc)

    def is_trading_day(self, market: Market, d: date) -> bool:
        if d in self.extra_holidays.get(market, ()):
            return False
        cal = self.calendars.get(market)
        if cal is None:
            return self.fallback.is_trading_day(market, d)
        try:
            return bool(cal.is_session(d))
        except Exception as exc:  # CalendarCoverageError: year not (yet) covered
            self._uncovered(market, d, exc)
            return self.fallback.is_trading_day(market, d)

    def session_close(self, market: Market, d: date) -> datetime | None:
        """Actual close of session ``d`` (aware), or ``None`` when unknown."""
        cal = self.calendars.get(market)
        if cal is None:
            return None
        try:
            close = cal.session_close(d)
        except Exception:
            return None
        return close if isinstance(close, datetime) else None


def trading_calendar(settings: Any) -> TradingCalendar:
    """Calendar used by the scheduler: exchange calendars (holidays, special sessions, actual closes)
    plus ``holidays_file`` overrides; weekday calendar if the data layer is unavailable."""
    try:
        from trading_system.data.calendar_sync import load_calendars

        calendars = load_calendars(settings.paths.state_dir)  # bundled + automatically synced snapshots
        return ExchangeTradingCalendar.from_schedules(settings.schedules, calendars)
    except Exception as exc:
        log.warning("exchange calendars unavailable (%s); scheduling on weekdays only", exc)
        return WeekdayCalendar.from_schedules(settings.schedules)


def load_holidays(path: Path | None) -> set[date]:
    if path is None:
        return set()
    out: set[date] = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        token = line.split("#", 1)[0].strip().split(",")[0].strip()
        if token:
            out.add(date.fromisoformat(token))
    return out


def scheduled_run_at(schedule: MarketSchedule, session_date: date, *, close: datetime | None = None) -> datetime:
    """Timezone-aware run time for a session.

    With ``session_close`` set: the first ``run_time`` in ``run_timezone`` (default: the exchange zone)
    at or after the exchange-local close of ``session_date``. ``close`` (the session's actual close
    from an exchange calendar) can only push the run later, never earlier. Without either: ``run_time``
    on the session date in the exchange zone (legacy behaviour).
    """
    nominal = (datetime.combine(session_date, schedule.session_close, tzinfo=schedule.timezone)
               if schedule.session_close is not None else None)
    closes = [c for c in (nominal, close) if c is not None]
    if not closes:
        return datetime.combine(session_date, schedule.run_time, tzinfo=schedule.timezone)
    latest_close = max(closes)
    run_tz = schedule.run_timezone or schedule.timezone
    local_day = latest_close.astimezone(run_tz).date()
    candidate = datetime.combine(local_day, schedule.run_time, tzinfo=run_tz)
    if candidate < latest_close:
        candidate = datetime.combine(local_day + timedelta(days=1), schedule.run_time, tzinfo=run_tz)
    return candidate


def session_run_at(schedule: MarketSchedule, calendar: TradingCalendar, session_date: date) -> datetime:
    """``scheduled_run_at`` using the calendar's actual session close when it provides one."""
    getter = getattr(calendar, "session_close", None)
    close = getter(schedule.market, session_date) if callable(getter) else None
    return scheduled_run_at(schedule, session_date, close=close if isinstance(close, datetime) else None)


@dataclass(frozen=True)
class DueDecision:
    market: Market
    session_date: date | None
    run_at: datetime | None
    due: bool
    reason: str


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")


def latest_session(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime,
                   *, lookback_days: int = 14) -> date | None:
    """Most recent trading session whose scheduled run time is <= now."""
    _require_aware(now)
    local_today = now.astimezone(schedule.timezone).date()
    for back in range(lookback_days + 1):
        d = local_today - timedelta(days=back)
        if calendar.is_trading_day(schedule.market, d) and session_run_at(schedule, calendar, d) <= now:
            return d
    return None


def next_run(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime,
             *, horizon_days: int = 30) -> tuple[date, datetime] | None:
    local_today = now.astimezone(schedule.timezone).date()
    for ahead in range(-1, horizon_days + 1):
        d = local_today + timedelta(days=ahead)
        if calendar.is_trading_day(schedule.market, d):
            at = session_run_at(schedule, calendar, d)
            if at > now:
                return d, at
    return None


def due_decision(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime) -> DueDecision:
    session = latest_session(schedule, calendar, now)
    if session is None:
        return DueDecision(schedule.market, None, None, False, "no recent trading session")
    at = session_run_at(schedule, calendar, session)
    if now - at > schedule.max_catchup:
        return DueDecision(schedule.market, session, at, False,
                           f"session {session} run window expired ({schedule.max_catchup} catch-up)")
    return DueDecision(schedule.market, session, at, True, "due")


def expired_sessions(schedule: MarketSchedule, calendar: TradingCalendar, now: datetime, *,
                     since: datetime | None = None, lookback_days: int = 14) -> list[tuple[date, datetime]]:
    """Sessions whose whole run window (``run_at`` .. ``run_at + max_catchup``) has passed.

    Oldest first; only sessions whose run time is at/after ``since`` (when given). Used to detect
    missed runs (machine asleep/off through the whole window).
    """
    _require_aware(now)
    local_today = now.astimezone(schedule.timezone).date()
    out: list[tuple[date, datetime]] = []
    for back in range(lookback_days, -1, -1):
        d = local_today - timedelta(days=back)
        if not calendar.is_trading_day(schedule.market, d):
            continue
        at = session_run_at(schedule, calendar, d)
        if (since is None or at >= since) and now - at > schedule.max_catchup:
            out.append((d, at))
    return out
