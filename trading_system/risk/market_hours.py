"""Exchange session checks (weekday, holiday, regular hours, MOO submission window)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.core.models import Market, OrderType

from .config import FeeConfig, MarketConfig

TradingDayFn = Callable[[Market, date], bool]
SessionHoursFn = Callable[[Market, date], "tuple[time, time] | None"]
MAX_CALENDAR_SCAN_DAYS = 15


def calendar_from_provider(provider: Any) -> TradingDayFn:
    """Adapt a ``MarketDataProvider`` (``trading_calendar(market, start, end)``) to a trading-day hook."""

    @lru_cache(maxsize=4096)
    def _is_trading_day(market: Market, d: date) -> bool:
        return d in set(provider.trading_calendar(market, d, d))

    return _is_trading_day


def session_hours_from_calendars(calendars: Any) -> SessionHoursFn:
    """Adapt exchange calendars (``{Market: ExchangeCalendar}``) to a session-hours hook.

    Special sessions (Muhurat, weekend Budget sessions) and early closes get their real hours; ``None``
    (closed, unknown market or calendar error) makes the clock fall back to the configured hours.
    """

    def _hours(market: Market, d: date) -> tuple[time, time] | None:
        cal = calendars.get(market) if isinstance(calendars, Mapping) else None
        if cal is None:
            return None
        try:
            hours = cal.session_hours(d)
        except Exception:
            return None
        return None if hours is None else (hours.open, hours.close)

    return _hours


class MarketClock:
    """Session clock of one market.

    With an exchange-calendar hook (``trading_day``) the calendar is authoritative for weekends too, so a
    weekend special session (e.g. a Budget-day Saturday/Sunday) is a trading day exactly as the scheduler
    and the paper replay see it; configured ``holidays`` still close a day. ``session_hours`` supplies the
    real hours of special sessions and early closes.
    """

    def __init__(self, market: Market, config: MarketConfig, trading_day: TradingDayFn | None = None,
                 session_hours: SessionHoursFn | None = None) -> None:
        self.market = market
        self.config = config
        self.tz = ZoneInfo(config.timezone)
        self._trading_day = trading_day
        self._session_hours = session_hours

    def is_trading_day(self, d: date) -> bool:
        if d in self.config.holidays:
            return False
        if d.weekday() not in self.config.weekdays and (self._trading_day is None or d.weekday() < 5):
            return False
        if self._trading_day is not None:
            return bool(self._trading_day(self.market, d))
        return True

    def has_calendar_for(self, d: date) -> bool:
        """True when holidays are knowable for ``d``: a calendar hook, or configured holidays that year."""
        return self._trading_day is not None or any(h.year == d.year for h in self.config.holidays)

    def session(self, d: date) -> tuple[datetime, datetime]:
        hours = self._session_hours(self.market, d) if self._session_hours is not None else None
        open_, close = hours if hours is not None else (self.config.session_open, self.config.session_close)
        return datetime.combine(d, open_, self.tz), datetime.combine(d, close, self.tz)

    def in_session(self, now: datetime) -> bool:
        local = now.astimezone(self.tz)
        if not self.is_trading_day(local.date()):
            return False
        start, end = self.session(local.date())
        return start <= local < end

    def next_open(self, now: datetime) -> datetime | None:
        local = now.astimezone(self.tz)
        for offset in range(MAX_CALENDAR_SCAN_DAYS):
            d = local.date() + timedelta(days=offset)
            if self.is_trading_day(d):
                start, _ = self.session(d)
                if start > local:
                    return start
        return None

    def order_time_violation(self, order_type: OrderType, now: datetime) -> str | None:
        if not self.config.enforce_hours:
            return None
        local = now.astimezone(self.tz)
        stamp = local.strftime("%Y-%m-%d %H:%M %Z")
        in_session = self.in_session(now)
        if order_type is not OrderType.MOO:
            if in_session:
                return None
            if not self.is_trading_day(local.date()):
                return f"market hours: {self.market.value} is closed on {local.date()} (non-trading day)"
            return (f"market hours: {order_type.value} order at {stamp} is outside the "
                    f"{self.config.session_open:%H:%M}-{self.config.session_close:%H:%M} session")
        if in_session:
            if self.config.allow_moo_during_session:
                return None
            return f"market hours: MOO order at {stamp} not accepted while {self.market.value} session is open"
        nxt = self.next_open(now)
        if nxt is None:
            return f"market hours: no {self.market.value} trading session within {MAX_CALENDAR_SCAN_DAYS} days"
        # Subtract in UTC: same-zone aware subtraction is wall-clock and is off by an hour across DST.
        lead = nxt.astimezone(UTC) - now.astimezone(UTC)
        if lead < timedelta(minutes=self.config.moo_cutoff_minutes):
            return (f"market hours: MOO cutoff passed ({self.config.moo_cutoff_minutes} min before "
                    f"{nxt:%Y-%m-%d %H:%M %Z})")
        if lead > timedelta(hours=float(self.config.moo_max_lead_hours)):
            return (f"market hours: MOO order is {lead} before next open {nxt:%Y-%m-%d %H:%M %Z}, "
                    f"more than {self.config.moo_max_lead_hours}h lead")
        return None


def estimate_fees(fees: FeeConfig, buy: bool, notional: Decimal) -> Decimal:
    bps = fees.buy_bps if buy else fees.sell_bps
    fixed = fees.buy_fixed if buy else fees.sell_fixed
    return max(fees.min_per_order, fixed + notional * bps / Decimal(10000))
