"""Dependency-injected pipeline components.

Other packages (data, broker/OMS, risk) plug in here at integration time via a
``components_factory(settings, market) -> Components`` configured as
``pipeline.components_factory``. Every field is optional; the pipeline enforces
safety invariants (no orders without a quality gate and a risk engine).
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

from trading_system.core.interfaces import Broker, MarketDataProvider, RiskEngine, Strategy
from trading_system.core.models import AccountSnapshot, Instrument, Market, Order, TargetWeight, TradingMode

from .schedule import TradingCalendar


@dataclass(frozen=True)
class QualityResult:
    passed: bool
    issues: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


class ComponentsUnavailableError(RuntimeError):
    """Raised by a components factory when a run cannot be wired for an *expected*, non-error reason
    (e.g. an optional external service is not configured). The orchestrator records the run as
    ``skipped`` with this message instead of ``failed``."""


@dataclass(frozen=True)
class ExecutionReport:
    client_order_id: str
    accepted: bool
    broker_order_id: str | None = None
    message: str = ""


@dataclass(frozen=True)
class ReconcileResult:
    ok: bool
    breaks: tuple[str, ...] = ()
    account: AccountSnapshot | None = None
    prices: Mapping[str, Decimal] = field(default_factory=dict)
    # The books already include fills booked after ``session_date`` (an older session re-reconciled):
    # ``account`` is today's state and must not be recorded as that session's snapshot.
    books_after_session: bool = False

class DataRefresher(Protocol):
    def refresh(self, market: Market, session_date: date) -> Mapping[str, Any]: ...


class QualityGate(Protocol):
    def evaluate(self, market: Market, session_date: date) -> QualityResult: ...


class PriceSource(Protocol):
    def prices(self, market: Market, session_date: date, instruments: Sequence[Instrument]) -> dict[str, Decimal]: ...


class OrderPlanner(Protocol):
    def plan(self, targets: Sequence[TargetWeight], account: AccountSnapshot, prices: Mapping[str, Decimal],
             *, as_of: datetime, mode: TradingMode) -> list[Order]: ...


class OrderExecutor(Protocol):
    def execute(self, orders: Sequence[Order]) -> list[ExecutionReport]: ...


class Reconciler(Protocol):
    def reconcile(self, market: Market, session_date: date) -> ReconcileResult: ...


class BenchmarkSource(Protocol):
    def benchmark_values(self, market: Market, session_date: date) -> Mapping[str, float]: ...


class Settler(Protocol):
    """Brings broker/OMS/risk state up to ``session_date`` before new targets are planned:
    pins start-of-day equity, books fills of earlier orders (paper: simulates the session open),
    expires missed orders and forwards fills/closures to the risk engine."""

    def settle(self, market: Market, session_date: date) -> Mapping[str, Any]: ...


class KillSwitchEnforcer(Protocol):
    """Cancels every open order (called while the kill switch is active)."""

    def enforce_kill_switch(self) -> Mapping[str, Any]: ...


class BrokerExecutor:
    """Default executor: submit each order to a core ``Broker``; isolate per-order errors."""

    def __init__(self, broker: Broker) -> None:
        self.broker = broker

    def execute(self, orders: Sequence[Order]) -> list[ExecutionReport]:
        reports = []
        for order in orders:
            try:
                broker_id = self.broker.submit(order)
                reports.append(ExecutionReport(order.client_order_id, True, broker_id))
            except Exception as exc:
                reports.append(ExecutionReport(order.client_order_id, False, None, f"{type(exc).__name__}: {exc}"))
        return reports


class DataProviderPriceSource:
    """Last close from ``MarketDataProvider.get_daily_bars`` (DataFrame with a ``close`` column)."""

    def __init__(self, provider: MarketDataProvider, lookback_days: int = 10) -> None:
        self.provider, self.lookback_days = provider, lookback_days

    def prices(self, market: Market, session_date: date, instruments: Sequence[Instrument]) -> dict[str, Decimal]:
        from datetime import timedelta

        out: dict[str, Decimal] = {}
        for inst in instruments:
            frame = self.provider.get_daily_bars(inst, session_date - timedelta(days=self.lookback_days), session_date)
            if len(frame) == 0:
                continue
            out[inst.symbol] = Decimal(str(frame["close"].iloc[-1]))
        return out


@dataclass
class Components:
    data_refresher: DataRefresher | None = None
    quality_gate: QualityGate | None = None
    data_provider: MarketDataProvider | None = None
    strategies: Sequence[Strategy] = ()
    price_source: PriceSource | None = None
    order_planner: OrderPlanner | None = None
    risk_engine: RiskEngine | None = None
    broker: Broker | None = None
    executor: OrderExecutor | None = None
    reconciler: Reconciler | None = None
    benchmark_source: BenchmarkSource | None = None
    calendar: TradingCalendar | None = None
    settler: Settler | None = None
    kill_switch_enforcer: KillSwitchEnforcer | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    # Objects with close() (stores, broker connections, the risk engine's single-writer lock) released
    # by the orchestrator when the run ends.
    closeables: list[Any] = field(default_factory=list)

    def close(self) -> None:
        for obj in reversed(self.closeables):
            with contextlib.suppress(Exception):  # best effort at teardown
                obj.close()

    def resolved_executor(self) -> OrderExecutor | None:
        if self.executor is not None:
            return self.executor
        return BrokerExecutor(self.broker) if self.broker is not None else None

    def resolved_price_source(self) -> PriceSource | None:
        if self.price_source is not None:
            return self.price_source
        return DataProviderPriceSource(self.data_provider) if self.data_provider is not None else None
