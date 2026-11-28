"""Per-market runtime callbacks wired by :func:`trading_system.app.factory.assemble`."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.core.models import Instrument, Market, OrderStatus, Side
from trading_system.oms.statement import plan_date_of
from trading_system.ops.config import Settings
from trading_system.strategies.instruments import default_instrument

from .completion import latest_plan_skips
from .corporate_actions import HoldingsGuard, guard_prices
from .data import RunCachedProvider, SafePriceSource
from .execution import OPEN as OPEN_ORDER_STATUSES

EXCHANGE_TZ = {Market.IN: ZoneInfo("Asia/Kolkata"), Market.US: ZoneInfo("America/New_York")}
DEFAULT_OPEN = {Market.IN: time(9, 15), Market.US: time(9, 30)}
UNFILLED_TERMINAL = frozenset({OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.EXPIRED})


class RecordingPriceSource:
    """Session closes; frozen holdings without a current close are valued at their last mark."""

    def __init__(self, prices: SafePriceSource, guard: HoldingsGuard) -> None:
        self._prices = prices
        self._guard = guard
        self._last: dict[str, Decimal] = {}

    def prices(self, market: Market, session_date: date, instruments: Any) -> dict[str, Decimal]:
        listed = list(instruments)
        value = guard_prices(self._prices.prices(market, session_date, listed), listed, self._guard)
        self._last = value
        return value

    def last_prices(self) -> dict[str, Decimal]:
        return dict(self._last)


class MarketRuntime:
    """Holds per-market run collaborators and provides linear, testable callbacks for pipeline steps."""

    def __init__(self, *, market: Market, broker: Any, settings: Settings, calendars: Any,
                 clock: Callable[[], datetime]) -> None:
        self.market = market
        self.broker = broker
        self.settings = settings
        self.calendars = calendars
        self.clock = clock
        self.tz = EXCHANGE_TZ[market]
        self.guard: HoldingsGuard | None = None
        self.required_symbols: set[str] = set()
        self.gated: RunCachedProvider | None = None
        self.oms: Any = None
        self.prices: SafePriceSource | None = None
        self._important: set[str] | None = None

    def held(self) -> set[str]:
        # Frozen holdings (stale/delisted) are not incumbents: strategies neither keep nor trade them.
        frozen = self.guard.frozen() if self.guard is not None else set()
        return {p.instrument.symbol for p in self.broker.get_account().positions
                if p.quantity and p.instrument.market is self.market} - frozen

    def changes(self) -> Sequence[Any]:
        return self.guard.changes() if self.guard is not None else ()

    def instrument(self, symbol: str) -> Instrument:
        return default_instrument(symbol, self.market)

    def required(self) -> list[Instrument]:
        out = {s: default_instrument(s, self.market) for s in sorted(self.required_symbols)}
        for pos in self.broker.get_account().positions:
            if pos.quantity and pos.instrument.market is self.market:
                out[pos.instrument.symbol] = pos.instrument
        return list(out.values())

    def important(self) -> set[str]:
        # Evaluated once, when the strategies first read data (after the settle step booked fills).
        if self._important is None:
            self._important = {i.symbol for i in self.required()}
        return self._important

    def session_open(self, d: date) -> datetime:
        cal = self.calendars.get(self.market) if isinstance(self.calendars, dict) else None
        if cal is not None:
            with contextlib.suppress(Exception):  # fall back to the regular session open
                return cal.session_open(d)
        return datetime.combine(d, DEFAULT_OPEN[self.market], self.tz)

    def previous_session(self, d: date) -> date:
        if self.gated is None:
            raise RuntimeError("MarketRuntime.gated is not attached")
        sessions = self.gated.trading_calendar(self.market, d - timedelta(days=20), d - timedelta(days=1))
        if not sessions:
            raise ValueError(f"no {self.market.value} session in the 20 days before {d}")
        return max(sessions)

    def marks(self, session_date: date) -> dict[str, Decimal]:
        if self.prices is None or self.guard is None:
            raise RuntimeError("MarketRuntime.prices/guard are not attached")
        # Held positions plus instruments with pending orders (EOD statement estimates their notional).
        insts = {p.instrument.symbol: p.instrument for p in self.broker.get_account().positions
                 if p.instrument.market is self.market}
        for record in self.oms.store.orders(OPEN_ORDER_STATUSES):
            insts.setdefault(record.order.instrument.symbol, record.order.instrument)
        listed = list(insts.values())
        return guard_prices(self.prices.prices(self.market, session_date, listed), listed, self.guard)

    def frozen_reasons(self) -> dict[str, str]:
        if self.guard is None:
            raise RuntimeError("MarketRuntime.guard is not attached")
        entries = self.guard.registry.entries()
        return {s: str(entries.get(s, {}).get("reason", "frozen")) for s in self.guard.frozen()}

    def plan_skips(self, as_of: date) -> Any:
        from trading_system.ops.state import StateStore

        state_db = self.settings.paths.state_db
        if not Path(state_db).exists():
            return None
        return latest_plan_skips(StateStore(state_db, read_only=True), self.market, self.broker.mode.value, as_of)

    def failed_since(self, plan_date: date) -> dict[str, str]:
        # Buys planned after the skipping plan that ended without any fill (rejected/cancelled/expired).
        out: dict[str, str] = {}
        for record in self.oms.store.orders():
            planned = plan_date_of(record.client_order_id)
            if (planned is not None and planned > plan_date and record.order.side is Side.BUY
                    and record.status in UNFILLED_TERMINAL and not record.filled_quantity):
                out[record.order.instrument.symbol] = record.status.value
        return out
