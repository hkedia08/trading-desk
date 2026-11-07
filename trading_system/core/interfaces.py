"""Structural integration protocols with no runtime pandas dependency."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol

from .models import (
    AccountSnapshot, Fill, Instrument, Market, Order, OrderStatus,
    RiskDecision, TargetWeight, TradingMode,
)

if TYPE_CHECKING:
    import pandas


class MarketDataProvider(Protocol):
    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pandas.DataFrame:
        """Date index; open, high, low, close, adj_close, volume columns."""
        ...

    def is_session_complete(self, market: Market, d: date) -> bool: ...

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]: ...


class Broker(Protocol):
    mode: TradingMode

    def get_account(self) -> AccountSnapshot: ...

    def submit(self, order: Order) -> str: ...

    def cancel(self, client_order_id: str) -> None: ...

    def get_order_status(self, client_order_id: str) -> OrderStatus: ...

    def get_fills(self, since: datetime) -> list[Fill]: ...


class RiskEngine(Protocol):
    def check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision: ...

    def kill_switch_active(self) -> bool: ...


class Strategy(Protocol):
    strategy_id: str

    def target_weights(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]: ...


class Notifier(Protocol):
    def send(self, level: str, title: str, body: str) -> None: ...
