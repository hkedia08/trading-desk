"""Convert target weights into lot-rounded order intents (position diff, min notional, cash buffer).

Whole-share instruments are rounded down to whole lots. With ``PlannerConfig.fractional_shares`` (U.S.
paper accounts) every instrument is planned as fractionable: quantities are rounded down to
``qty_step`` (default 0.000001 share) and fractional trades must also clear
``fractional_min_notional`` (default 1 unit of account currency, Alpaca's minimum).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_FLOOR, Decimal

from trading_system.core.models import AccountSnapshot, Instrument, Side, TargetWeight
from trading_system.core.quantity import DEFAULT_QTY_STEP, Quantity, as_quantity, floor_quantity

from ..broker.rounding import floor_to_lot, money
from ..broker.serialization import canonical_json

BPS = Decimal("10000")


@dataclass(frozen=True)
class PlannerConfig:
    cash_buffer: Decimal = Decimal("0.02")        # fraction of equity never allocated
    min_notional: Decimal = Decimal("0")          # skip smaller trades (in account currency)
    max_gross_weight: Decimal = Decimal("1")      # long-only, no leverage by default
    liquidate_unlisted: bool = True               # sell holdings that have no target
    full_exit_ignores_min_notional: bool = True   # always allow closing a position completely
    cost_reserve_bps: Decimal = Decimal("50")     # buy-side reserve for fees + slippage
    fractional_shares: bool = False               # plan fractional quantities (instrument qty_step)
    qty_step: Decimal = DEFAULT_QTY_STEP          # fractional increment when fractional_shares
    fractional_min_notional: Decimal = Decimal("1")  # extra floor for fractional trades (Alpaca: $1)

    def __post_init__(self) -> None:
        if not Decimal("0") <= self.cash_buffer < Decimal("1"):
            raise ValueError("cash_buffer must be in [0, 1)")
        if self.min_notional < 0 or self.cost_reserve_bps < 0 or self.max_gross_weight <= 0:
            raise ValueError("min_notional/cost_reserve_bps must be >= 0 and max_gross_weight > 0")
        if not Decimal("0") < self.qty_step <= Decimal("1") or self.fractional_min_notional < 0:
            raise ValueError("qty_step must be in (0, 1] and fractional_min_notional >= 0")

    def instrument(self, instrument: Instrument) -> Instrument:
        """The instrument as planned: fractionable (with ``qty_step``) when fractional shares are on."""
        if not self.fractional_shares or instrument.lot_size != 1:
            return instrument
        if instrument.fractionable and instrument.qty_step == self.qty_step:
            return instrument
        return replace(instrument, fractionable=True, qty_step=self.qty_step)

    def min_trade_notional(self, instrument: Instrument) -> Decimal:
        if instrument.fractionable:
            return max(self.min_notional, self.fractional_min_notional)
        return self.min_notional


@dataclass(frozen=True)
class OrderIntent:
    strategy_id: str
    instrument: Instrument
    side: Side
    quantity: Quantity
    reference_price: Decimal
    current_quantity: Quantity
    target_quantity: Quantity
    reason: str

    @property
    def notional(self) -> Decimal:
        return Decimal(self.quantity) * self.reference_price


@dataclass(frozen=True)
class SkippedTarget:
    symbol: str
    reason: str


@dataclass(frozen=True)
class RebalancePlan:
    strategy_id: str
    as_of: date
    intents: tuple[OrderIntent, ...]
    skipped: tuple[SkippedTarget, ...]
    equity: Decimal
    investable: Decimal
    estimated_cash_after: Decimal

    @property
    def plan_hash(self) -> str:
        key = [(i.instrument.symbol, i.side.value, i.quantity) for i in self.intents]
        return hashlib.sha256(canonical_json([self.strategy_id, self.as_of, key]).encode()).hexdigest()


def make_client_order_id(strategy_id: str, as_of: date, symbol: str, side: Side, quantity: Quantity,
                         run_tag: str = "") -> str:
    """Deterministic id: re-running the same plan yields the same ids (broker-side idempotency)."""
    digest = hashlib.sha256(
        f"{strategy_id}|{as_of.isoformat()}|{symbol}|{side.value}|{quantity}|{run_tag}".encode()
    ).hexdigest()[:10]
    return (f"{_alnum(strategy_id, 16)}-{as_of:%Y%m%d}-{side.value[0]}-{_alnum(symbol, 16)}-"
            f"{digest}")


def _alnum(text: str, limit: int) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", text)[:limit] or "X"


def plan_rebalance(targets: Sequence[TargetWeight], account: AccountSnapshot,
                   prices: Mapping[str, Decimal], *, config: PlannerConfig | None = None,
                   strategy_id: str | None = None, as_of: date | None = None) -> RebalancePlan:
    cfg = config or PlannerConfig()
    ids = {t.strategy_id for t in targets}
    if strategy_id is None:
        if len(ids) != 1:
            raise ValueError("Targets must share one strategy_id (or pass strategy_id explicitly)")
        strategy_id = next(iter(ids))
    elif ids - {strategy_id}:
        raise ValueError(f"Targets contain strategies other than {strategy_id}: {sorted(ids)}")
    dates = {t.as_of for t in targets}
    if as_of is None:
        if len(dates) != 1:
            raise ValueError("Targets must share one as_of date (or pass as_of explicitly)")
        as_of = next(iter(dates))
    symbols = [t.instrument.symbol for t in targets]
    if len(symbols) != len(set(symbols)):
        raise ValueError("Duplicate instrument in targets")
    for target in targets:
        if target.weight < 0:
            raise ValueError(f"Negative weight for {target.instrument.symbol}; long-only planner")
        if target.instrument.currency != account.currency:
            raise ValueError(f"{target.instrument.symbol} currency differs from account currency")
    gross = sum((t.weight for t in targets), Decimal("0"))
    if gross > cfg.max_gross_weight:
        raise ValueError(f"Gross weight {gross} exceeds max {cfg.max_gross_weight}")
    if account.equity <= 0:
        raise ValueError("Account equity must be positive to rebalance")

    investable = account.equity * (1 - cfg.cash_buffer)
    held = {p.instrument.symbol: p for p in account.positions if p.quantity != 0}
    desired: dict[str, tuple[Instrument, Quantity, str]] = {}
    skipped: list[SkippedTarget] = []
    for target in sorted(targets, key=lambda t: t.instrument.symbol):
        inst = cfg.instrument(target.instrument)
        price = prices.get(inst.symbol)
        if price is None or price <= 0:
            skipped.append(SkippedTarget(inst.symbol, "no valid reference price; holding unchanged"))
            continue
        if inst.fractionable:
            lots = floor_quantity(investable * target.weight / price, inst)
        else:
            raw = (investable * target.weight / price).to_integral_value(rounding=ROUND_FLOOR)
            lots = floor_to_lot(int(raw), inst.lot_size)
        if lots == 0 and target.weight > 0 and inst.symbol not in held:
            value = money(investable * target.weight)
            why = (f"target {value} is below {inst.qty_step} share at {price}" if inst.fractionable
                   else f"target {value} is below one lot at {price}; whole shares only")
            skipped.append(SkippedTarget(inst.symbol, why))
        desired[inst.symbol] = (inst, lots, target.reason)
    if cfg.liquidate_unlisted:
        listed = {t.instrument.symbol for t in targets}
        for symbol, position in sorted(held.items()):
            if symbol in listed:
                continue
            if prices.get(symbol, Decimal("0")) <= 0:
                skipped.append(SkippedTarget(symbol, "unlisted holding has no price; not liquidated"))
                continue
            desired[symbol] = (cfg.instrument(position.instrument), 0, "not in targets: liquidate")

    sells: list[OrderIntent] = []
    buys: list[OrderIntent] = []
    for symbol in sorted(desired):
        inst, target_qty, reason = desired[symbol]
        current: Quantity = held[symbol].quantity if symbol in held else 0
        price = prices[symbol]
        diff = as_quantity(target_qty - current)
        if diff < 0 and target_qty != 0:
            diff = -floor_quantity(-diff, inst)
        elif diff > 0 and inst.fractionable:
            diff = floor_quantity(diff, inst)
        if diff == 0:
            continue
        notional = (diff if diff > 0 else -diff) * price
        full_exit = target_qty == 0 and cfg.full_exit_ignores_min_notional
        if notional < cfg.min_trade_notional(inst) and not full_exit:
            skipped.append(SkippedTarget(symbol, f"trade notional {money(notional)} below minimum"))
            continue
        side = Side.BUY if diff > 0 else Side.SELL
        intent = OrderIntent(strategy_id, inst, side, as_quantity(abs(diff)), price, current, target_qty, reason)
        (buys if side is Side.BUY else sells).append(intent)

    reserve = cfg.cost_reserve_bps / BPS
    available = account.cash + sum((i.notional * (1 - reserve) for i in sells), Decimal("0"))
    buy_cost = sum((i.notional * (1 + reserve) for i in buys), Decimal("0"))
    if buys and buy_cost > available:
        factor = max(available, Decimal("0")) / buy_cost
        scaled: list[OrderIntent] = []
        for intent in buys:
            qty = floor_quantity(intent.quantity * factor, intent.instrument)
            if qty <= 0 or qty * intent.reference_price < cfg.min_trade_notional(intent.instrument):
                skipped.append(SkippedTarget(intent.instrument.symbol, "insufficient cash after scaling"))
                continue
            scaled.append(OrderIntent(intent.strategy_id, intent.instrument, Side.BUY, qty,
                                      intent.reference_price, intent.current_quantity,
                                      as_quantity(intent.current_quantity + qty),
                                      f"{intent.reason} (scaled for cash)"))
        buys = scaled
    spent = sum((i.notional * (1 + reserve) for i in buys), Decimal("0"))
    return RebalancePlan(strategy_id, as_of, tuple(sells + buys), tuple(skipped), account.equity,
                         money(investable), money(available - spent))
