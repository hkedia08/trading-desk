"""In-memory fakes and the ``--demo`` components factory.

Used by the test-suite and for smoke-testing deployments end to end without
real data, broker or risk packages. The demo is PAPER/BACKTEST only.
"""

from __future__ import annotations

import json
import math
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Position,
    RiskDecision,
    Side,
    TargetWeight,
    TradingMode,
)

from .components import Components, ExecutionReport, QualityResult, ReconcileResult

DEMO_UNIVERSE = {
    Market.IN: [Instrument("NIFTYBEES", Market.IN, "NSE", "INR"), Instrument("GOLDBEES", Market.IN, "NSE", "INR"),
                Instrument("BANKBEES", Market.IN, "NSE", "INR")],
    Market.US: [Instrument("SPY", Market.US, "NYSE Arca", "USD"), Instrument("QQQ", Market.US, "NASDAQ", "USD"),
                Instrument("IEF", Market.US, "NASDAQ", "USD")],
}
DEMO_BENCHMARK = {Market.IN: "NIFTYBEES", Market.US: "SPY"}
DEMO_CAPITAL = {Market.IN: Decimal("1000000"), Market.US: Decimal("10000")}


def synthetic_price(symbol: str, d: date) -> Decimal:
    """Deterministic smooth price path (no randomness across runs)."""
    seed = zlib.crc32(symbol.encode()) % 1000
    base = 50 + seed / 5
    o = d.toordinal() - 738000
    value = base * (1 + 0.08 * math.sin(o / 23 + seed) + 0.03 * math.sin(o / 7 + seed / 3) + 0.0004 * o)
    return Decimal(str(round(value, 2)))


class FakeDataProvider:
    def __init__(self, missing: set[str] | None = None) -> None:
        self.missing = missing or set()

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> Any:  # pragma: no cover - unused
        raise NotImplementedError("demo strategies do not read bars")

    def is_session_complete(self, market: Market, d: date) -> bool:
        return True

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        from datetime import timedelta

        return [start + timedelta(days=i) for i in range((end - start).days + 1)
                if (start + timedelta(days=i)).weekday() < 5]


class StaticWeightsStrategy:
    def __init__(self, strategy_id: str, weights: Mapping[Instrument, Decimal]) -> None:
        self.strategy_id = strategy_id
        self.weights = dict(weights)

    def target_weights(self, as_of: date, data: Any) -> list[TargetWeight]:
        return [TargetWeight(self.strategy_id, inst, w, as_of, "static") for inst, w in self.weights.items()]


class FakeQualityGate:
    def __init__(self, passed: bool = True, issues: Sequence[str] = ()) -> None:
        self.passed, self.issues = passed, tuple(issues)
        self.calls: list[tuple[Market, date]] = []

    def evaluate(self, market: Market, session_date: date) -> QualityResult:
        self.calls.append((market, session_date))
        return QualityResult(self.passed, self.issues, {"checked": "fake"})


class SyntheticPriceSource:
    def prices(self, market: Market, session_date: date, instruments: Sequence[Instrument]) -> dict[str, Decimal]:
        return {i.symbol: synthetic_price(i.symbol, session_date) for i in instruments}


class TargetWeightPlanner:
    """Simple rebalance planner: target notional / price, rounded down to lot size, MOO orders.

    Client order ids are deterministic per day/symbol/side so a broker can reject duplicates.
    """

    def __init__(self, min_trade_value: Decimal = Decimal("0")) -> None:
        self.min_trade_value = min_trade_value

    def plan(self, targets: Sequence[TargetWeight], account: AccountSnapshot, prices: Mapping[str, Decimal],
             *, as_of: datetime, mode: TradingMode) -> list[Order]:
        held = {p.instrument.symbol: p for p in account.positions}
        weights: dict[str, Decimal] = {}
        insts: dict[str, Instrument] = {}
        for t in targets:
            weights[t.instrument.symbol] = weights.get(t.instrument.symbol, Decimal(0)) + t.weight
            insts[t.instrument.symbol] = t.instrument
        for sym, p in held.items():
            weights.setdefault(sym, Decimal(0))
            insts.setdefault(sym, p.instrument)
        orders = []
        for sym in sorted(weights):
            price = prices.get(sym)
            if price is None or price <= 0:
                continue
            inst = insts[sym]
            target_qty = int((account.equity * weights[sym] / price / inst.lot_size).to_integral_value(ROUND_DOWN))
            target_qty *= inst.lot_size
            delta = int(target_qty - (held[sym].quantity if sym in held else 0))
            if delta == 0 or abs(delta) * price < self.min_trade_value:
                continue
            orders.append(Order(f"{as_of:%Y%m%d}-{sym}-{'B' if delta > 0 else 'S'}", "planner", inst,
                                Side.BUY if delta > 0 else Side.SELL, abs(delta), OrderType.MOO, None, as_of, mode))
        return orders


class FakeRiskEngine:
    def __init__(self, max_order_value: Decimal | None = None, kill: bool = False,
                 reject_symbols: Sequence[str] = ()) -> None:
        self.max_order_value, self.kill = max_order_value, kill
        self.reject_symbols = set(reject_symbols)

    def check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        if order.instrument.symbol in self.reject_symbols:
            return RiskDecision(False, order, ("symbol blocked",))
        price = prices.get(order.instrument.symbol, Decimal(0))
        if self.max_order_value is not None and price * order.quantity > self.max_order_value:
            capped = int(self.max_order_value / price) if price > 0 else 0
            return RiskDecision(True, order, ("capped to max order value",), capped)
        return RiskDecision(True, order, ("ok",))

    def kill_switch_active(self) -> bool:
        return self.kill


@dataclass
class PaperBroker:
    """Instant-fill paper broker at a supplied price source; optional JSON persistence."""

    market: Market
    mode: TradingMode = TradingMode.PAPER
    cash: Decimal = Decimal("1000000")
    currency: str = "INR"
    fee_bps: Decimal = Decimal("5")
    price_on: date | None = None
    persist_path: Path | None = None
    positions: dict[str, Position] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    submitted: list[Order] = field(default_factory=list)
    fail_symbols: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.mode is TradingMode.LIVE:
            raise ValueError("PaperBroker can never run in LIVE mode")
        if self.persist_path and self.persist_path.exists():
            data = json.loads(self.persist_path.read_text(encoding="utf-8"))
            self.cash = Decimal(data["cash"])
            insts = {i.symbol: i for i in DEMO_UNIVERSE.get(self.market, [])}
            for sym, (qty, cost) in data["positions"].items():
                inst = insts.get(sym) or Instrument(sym, self.market, "SIM", self.currency)
                self.positions[sym] = Position(inst, int(qty), Decimal(cost))

    def _price(self, inst: Instrument) -> Decimal:
        return synthetic_price(inst.symbol, self.price_on or datetime.now(UTC).date())

    def get_account(self) -> AccountSnapshot:
        mv = sum((self._price(p.instrument) * p.quantity for p in self.positions.values()), Decimal(0))
        return AccountSnapshot(f"paper-{self.market.value}", self.mode, self.currency, self.cash,
                               tuple(self.positions.values()), self.cash + mv, datetime.now(UTC))

    def submit(self, order: Order) -> str:
        if order.instrument.symbol in self.fail_symbols:
            raise RuntimeError(f"broker rejected {order.instrument.symbol}")
        price = self._price(order.instrument)
        notional = price * order.quantity
        fees = (notional * self.fee_bps / Decimal(10000)).quantize(Decimal("0.01"))
        sign = 1 if order.side is Side.BUY else -1
        cur = self.positions.get(order.instrument.symbol)
        qty = (cur.quantity if cur else 0) + sign * order.quantity
        if qty < 0:
            raise RuntimeError("short selling not allowed in paper broker")
        cost = cur.avg_cost if cur else price
        if sign > 0:
            cost = ((cost * (qty - order.quantity)) + notional) / qty
        self.cash -= sign * notional + fees
        if qty == 0:
            self.positions.pop(order.instrument.symbol, None)
        else:
            self.positions[order.instrument.symbol] = Position(order.instrument, qty, cost.quantize(Decimal("0.0001")))
        broker_id = f"paper-{len(self.fills) + 1}"
        self.fills.append(Fill(order.client_order_id, broker_id, order.instrument, order.side, order.quantity,
                               price, fees, datetime.now(UTC)))
        self.submitted.append(order)
        self._save()
        return broker_id

    def cancel(self, client_order_id: str) -> None:
        return None

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        return OrderStatus.FILLED if any(f.client_order_id == client_order_id for f in self.fills) \
            else OrderStatus.NEW

    def get_fills(self, since: datetime) -> list[Fill]:
        return [f for f in self.fills if f.filled_at >= since]

    def _save(self) -> None:
        if self.persist_path is None:
            return
        self.persist_path.parent.mkdir(parents=True, exist_ok=True)
        self.persist_path.write_text(json.dumps({
            "cash": str(self.cash),
            "positions": {s: [p.quantity, str(p.avg_cost)] for s, p in self.positions.items()},
        }, indent=2), encoding="utf-8")


class BrokerReconciler:
    def __init__(self, broker: PaperBroker, breaks: Sequence[str] = ()) -> None:
        self.broker, self.breaks = broker, tuple(breaks)

    def reconcile(self, market: Market, session_date: date) -> ReconcileResult:
        account = self.broker.get_account()
        prices = {p.instrument.symbol: synthetic_price(p.instrument.symbol, session_date) for p in account.positions}
        return ReconcileResult(not self.breaks, self.breaks, account, prices)


class SyntheticBenchmark:
    def __init__(self, symbols: Sequence[str]) -> None:
        self.symbols = list(symbols)

    def benchmark_values(self, market: Market, session_date: date) -> dict[str, float]:
        return {s: float(synthetic_price(s, session_date)) for s in self.symbols}


class RecordingExecutor:
    def __init__(self) -> None:
        self.orders: list[Order] = []

    def execute(self, orders: Sequence[Order]) -> list[ExecutionReport]:
        self.orders.extend(orders)
        return [ExecutionReport(o.client_order_id, True, f"rec-{i}") for i, o in enumerate(orders)]


def demo_components(settings: Any, market: Market, session_date: date | None = None) -> Components:
    """Fully wired fake stack for ``--demo`` smoke tests (paper/backtest only)."""
    if settings.mode not in (TradingMode.PAPER, TradingMode.BACKTEST):
        raise ValueError("--demo components are only allowed in paper or backtest environments")
    universe = DEMO_UNIVERSE[market]
    n = len(universe)
    weights = {inst: (Decimal("0.9") / n).quantize(Decimal("0.0001")) for inst in universe}
    broker = PaperBroker(market, settings.mode, DEMO_CAPITAL[market],
                         "INR" if market is Market.IN else "USD",
                         persist_path=settings.paths.state_dir / f"demo-broker-{market.value}.json",
                         price_on=session_date)
    return Components(
        data_provider=FakeDataProvider(),
        quality_gate=FakeQualityGate(),
        strategies=[StaticWeightsStrategy(f"demo-equal-weight-{market.value}", weights)],
        price_source=SyntheticPriceSource(),
        order_planner=TargetWeightPlanner(),
        risk_engine=FakeRiskEngine(max_order_value=DEMO_CAPITAL[market] * Decimal("0.5")),
        broker=broker,
        reconciler=BrokerReconciler(broker),
        benchmark_source=SyntheticBenchmark([DEMO_BENCHMARK[market]]),
        calendar=None,
        extras={"demo": True},
    )
