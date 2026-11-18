"""Pre-trade rules.

Two kinds of rule keep the engine simple and provably consistent:

* gate rules ``(ctx) -> list[str]`` do not depend on quantity (mode, hours, collar...);
* sizing rules ``(ctx, qty) -> str | None`` are monotone in quantity: if ``qty`` fails,
  every larger quantity fails too. The engine can therefore binary-search the largest
  lot-multiple that satisfies all of them when downsizing is enabled.

All money values in the context are in the account currency unless suffixed ``_local``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from trading_system.core.models import AccountSnapshot, Order, OrderType, Side, TradingMode
from trading_system.core.quantity import Quantity, is_valid_quantity

from .config import MarketConfig, RiskConfig
from .market_hours import MarketClock, estimate_fees
from .portfolio import PortfolioRiskStatus, _pct

ZERO = Decimal("0")


@dataclass(frozen=True)
class CheckContext:
    order: Order
    account: AccountSnapshot
    config: RiskConfig
    now: datetime
    today: date
    market: MarketConfig | None
    clock: MarketClock | None
    key: str
    ref_price_local: Decimal | None
    fx: Decimal | None
    unit_price_local: Decimal | None
    unit_price: Decimal | None
    equity: Decimal
    cash: Decimal
    held_qty: Quantity
    instrument_mv: Decimal
    gross_mv: Decimal
    pending_buy_total: Decimal
    pending_buy_instrument: Decimal
    pending_buy_strategy: Decimal
    pending_buy_sector: Decimal
    pending_sell_qty: Quantity
    reserved_cash: Decimal
    orders_today: int
    turnover_today: Decimal
    turnover_base: Decimal
    strategy_mv: Decimal
    sector: str | None
    sector_mv: Decimal
    position_count: int
    pending_new_instruments: int
    status: PortfolioRiskStatus
    duplicate_reason: str | None
    stale_orders: tuple[str, ...] = ()
    missing_prices: tuple[str, ...] = ()
    unattributed: tuple[str, ...] = ()
    strategy_book_qty: Quantity = 0
    pending_sell_qty_strategy: Quantity = 0
    sod_source: str | None = None
    market_day: date | None = None
    durable_missing: tuple[str, ...] = ()
    # ``limits.credit_pending_sells``: conservative proceeds / value of same-open MOO sells (0 otherwise).
    pending_sell_credit: Decimal = ZERO
    pending_sell_value: Decimal = ZERO

    @property
    def is_buy(self) -> bool:
        return self.order.side is Side.BUY

    def notional(self, qty: Quantity) -> Decimal:
        if self.unit_price is None:
            raise RuntimeError("notional requested before the unit price was resolved")
        return self.unit_price * qty

    def fees(self, qty: Quantity) -> Decimal:
        if self.market is None or self.unit_price_local is None or self.fx is None:
            raise RuntimeError("fees requested before market, local price and FX were resolved")
        return estimate_fees(self.market.fees, self.is_buy, self.unit_price_local * qty) * self.fx


GateRule = Callable[[CheckContext], list[str]]
SizingRule = Callable[[CheckContext, Quantity], str | None]


def _matches(entries: tuple[str, ...], ctx: CheckContext) -> bool:
    symbol = ctx.order.instrument.symbol.upper()
    return symbol in entries or ctx.key.upper() in entries


# ---------------------------------------------------------------- gate rules

def rule_mode(ctx: CheckContext) -> list[str]:
    out = []
    if ctx.order.mode not in ctx.config.allowed_modes:
        allowed = ", ".join(m.value for m in ctx.config.allowed_modes)
        out.append(f"mode: {ctx.order.mode.value} orders are not allowed (allowed: {allowed})")
    if ctx.order.mode is not ctx.account.mode:
        out.append(f"mode: order mode {ctx.order.mode.value} != account mode {ctx.account.mode.value}")
    return out


def rule_order_sanity(ctx: CheckContext) -> list[str]:
    o, out = ctx.order, []
    if not o.client_order_id.strip():
        out.append("order: client_order_id is empty")
    if not o.strategy_id.strip():
        out.append("order: strategy_id is empty")
    if o.quantity <= 0:
        out.append(f"order: quantity must be positive, got {o.quantity}")
    elif o.instrument.fractionable:
        if not is_valid_quantity(o.quantity, o.instrument):
            out.append(f"order: quantity {o.quantity} is not a multiple of qty step {o.instrument.qty_step}")
    elif o.instrument.lot_size <= 0 or not isinstance(o.quantity, int) or o.quantity % o.instrument.lot_size:
        out.append(f"order: quantity {o.quantity} is not a multiple of lot size {o.instrument.lot_size}")
    if o.order_type is OrderType.LIMIT:
        if o.limit_price is None or o.limit_price <= 0:
            out.append("order: LIMIT order needs a positive limit_price")
        elif o.instrument.tick_size > 0 and o.limit_price % o.instrument.tick_size != 0:
            out.append(f"order: limit {o.limit_price} is not on tick size {o.instrument.tick_size}")
    elif o.limit_price is not None:
        out.append(f"order: {o.order_type.value} order must not carry a limit_price")
    if ctx.market is None:
        out.append(f"config: no market configuration for {o.instrument.market.value}")
    return out


def rule_restricted(ctx: CheckContext) -> list[str]:
    cfg = ctx.config.restricted
    reducing = not ctx.is_buy and cfg.allow_reducing_sells
    if reducing:
        return []
    if _matches(cfg.blocked, ctx):
        return [f"restricted: {ctx.key} is on the blocked list"]
    if cfg.allowed is not None and not _matches(cfg.allowed, ctx):
        return [f"restricted: {ctx.key} is not on the allowed list"]
    return []


def rule_market_hours(ctx: CheckContext) -> list[str]:
    if ctx.clock is None:
        return []
    out = []
    if ctx.order.mode in ctx.config.require_calendar_in and ctx.clock.config.enforce_hours:
        days = {ctx.now.astimezone(ctx.clock.tz).date()}
        if ctx.market_day is not None:
            days.add(ctx.market_day)  # MOO target session may fall in the next year
        for day in sorted(days):
            if not ctx.clock.has_calendar_for(day):
                out.append(f"calendar: no {ctx.clock.market.value} holiday calendar for {day.year}; inject "
                           "trading_day or configure holidays (weekday-only fallback is not trusted)")
                break
    violation = ctx.clock.order_time_violation(ctx.order.order_type, ctx.now)
    if violation:
        out.append(violation)
    return out


def rule_order_age(ctx: CheckContext) -> list[str]:
    if ctx.order.mode is TradingMode.BACKTEST and ctx.config.use_order_time_in_backtest:
        return []
    limits = ctx.config.limits
    out = []
    age = ctx.now - ctx.order.created_at
    if age > timedelta(seconds=limits.max_order_age_seconds):
        out.append(f"stale order: created {int(age.total_seconds())}s ago (max {limits.max_order_age_seconds}s)")
    elif -age > timedelta(seconds=limits.max_clock_skew_seconds):
        out.append(f"clock skew: order created {int(-age.total_seconds())}s in the future")
    as_of = ctx.account.as_of
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        out.append("account snapshot: as_of must be timezone-aware")
        return out
    snap_age = ctx.now - as_of
    if snap_age > timedelta(seconds=limits.max_account_age_seconds):
        out.append(f"account snapshot: {int(snap_age.total_seconds())}s old "
                   f"(max {limits.max_account_age_seconds}s)")
    elif -snap_age > timedelta(seconds=limits.max_clock_skew_seconds):
        out.append(f"account snapshot: as_of {int(-snap_age.total_seconds())}s in the future")
    return out


def rule_reconciliation(ctx: CheckContext) -> list[str]:
    if not ctx.stale_orders:
        return []
    shown = ", ".join(ctx.stale_orders[:3]) + (" ..." if len(ctx.stale_orders) > 3 else "")
    return [f"reconciliation required: {len(ctx.stale_orders)} order(s) open longer than "
            f"{ctx.config.paths.stale_order_hours}h ({shown}); report fills or call on_order_closed"]


def rule_valuation(ctx: CheckContext) -> list[str]:
    if not ctx.is_buy or not ctx.missing_prices:
        return []
    return [f"valuation: no price for held {', '.join(ctx.missing_prices)}; buys blocked until all holdings "
            "are priced"]


def rule_attribution(ctx: CheckContext) -> list[str]:
    if not ctx.is_buy or not ctx.config.strategies.allocations or not ctx.unattributed:
        return []
    return [f"strategy attribution: holdings not attributed to any strategy ({', '.join(ctx.unattributed[:3])}); "
            "call attribute_position before buying"]


def rule_start_of_day(ctx: CheckContext) -> list[str]:
    cfg = ctx.config.portfolio
    if not ctx.is_buy or ctx.order.mode is TradingMode.BACKTEST:
        return []
    if ctx.sod_source != "pinned" and not cfg.allow_inferred_start_of_day:
        return [f"daily loss baseline: start-of-day equity for {ctx.today} is inferred ({ctx.sod_source}); call "
                "set_start_of_day_equity with the broker's prior close before buying"]
    return []


def rule_durable(ctx: CheckContext) -> list[str]:
    if ctx.order.mode in ctx.config.require_durable_paths_in and ctx.durable_missing:
        return [f"persistence: {ctx.order.mode.value} trading requires durable "
                f"{', '.join(ctx.durable_missing)} (set them under paths:)"]
    return []


def rule_duplicate(ctx: CheckContext) -> list[str]:
    return [ctx.duplicate_reason] if ctx.duplicate_reason else []


def rule_price(ctx: CheckContext) -> list[str]:
    out: list[str] = []
    o = ctx.order
    if ctx.ref_price_local is None or ctx.ref_price_local <= 0:
        out.append(f"price: no positive reference price for {ctx.key}")
    if ctx.fx is None or ctx.fx <= 0:
        out.append(f"fx: no {o.instrument.currency}->{ctx.account.currency} rate")
    if (out or o.order_type is not OrderType.LIMIT or o.limit_price is None or o.limit_price <= 0
            or ctx.ref_price_local is None):
        return out
    deviation = abs(o.limit_price / ctx.ref_price_local - 1)
    collar = ctx.config.limits.price_collar_pct
    if deviation > collar:
        out.append(f"price collar: limit {o.limit_price} is {_pct(deviation)} from reference "
                   f"{ctx.ref_price_local} (max {_pct(collar)})")
    return out


def rule_account(ctx: CheckContext) -> list[str]:
    out = []
    if ctx.equity <= 0:
        out.append(f"account: non-positive equity {ctx.equity}")
    if ctx.cash < 0 and ctx.is_buy:
        out.append(f"account: negative cash {ctx.cash} implies borrowing; margin is not permitted")
    if ctx.account.currency != ctx.order.instrument.currency and ctx.fx is None:
        out.append("account: cross-currency order without FX conversion")
    return out


def rule_order_count(ctx: CheckContext) -> list[str]:
    cap = ctx.config.limits.max_orders_per_day
    if ctx.orders_today >= cap:
        return [f"order count: {ctx.orders_today} {ctx.order.instrument.market.value} orders approved on "
                f"{ctx.market_day} (max {cap}/day)"]
    return []


def rule_strategy_known(ctx: CheckContext) -> list[str]:
    cfg = ctx.config.strategies
    if cfg.allocations and cfg.require_known_strategy and ctx.order.strategy_id not in cfg.allocations:
        return [f"strategy: {ctx.order.strategy_id!r} has no capital allocation"]
    return []


def rule_portfolio_blocks(ctx: CheckContext) -> list[str]:
    return list(ctx.status.buy_block_reasons) if ctx.is_buy else []


def rule_max_positions(ctx: CheckContext) -> list[str]:
    cap = ctx.config.limits.max_positions
    if cap is None or not ctx.is_buy or ctx.held_qty > 0 or ctx.pending_buy_instrument > 0:
        return []
    count = ctx.position_count + ctx.pending_new_instruments
    if count >= cap:
        return [f"max positions: {count} holdings/pending (max {cap}); cannot open {ctx.key}"]
    return []


GATE_RULES: tuple[GateRule, ...] = (
    rule_mode, rule_order_sanity, rule_restricted, rule_market_hours, rule_order_age,
    rule_duplicate, rule_price, rule_account, rule_order_count, rule_strategy_known,
    rule_portfolio_blocks, rule_max_positions, rule_reconciliation, rule_valuation,
    rule_attribution, rule_start_of_day, rule_durable,
)


# -------------------------------------------------------------- sizing rules

def size_order_notional(ctx: CheckContext, qty: Quantity) -> str | None:
    limits = ctx.config.limits
    cap = limits.max_order_pct_equity * ctx.equity
    if ctx.market is not None and ctx.market.max_order_notional is not None and ctx.fx is not None:
        cap = min(cap, ctx.market.max_order_notional * ctx.fx)
    notional = ctx.notional(qty)
    if notional > cap:
        return f"order notional: {notional:.2f} exceeds cap {cap:.2f}"
    return None


def size_turnover(ctx: CheckContext, qty: Quantity) -> str | None:
    cap = ctx.config.limits.max_turnover_pct_per_day * ctx.turnover_base
    total = ctx.turnover_today + ctx.notional(qty)
    if total > cap:
        return (f"turnover: {total:.2f} today would exceed "
                f"{_pct(ctx.config.limits.max_turnover_pct_per_day)} of {ctx.turnover_base:.2f}")
    return None


def size_no_short(ctx: CheckContext, qty: Quantity) -> str | None:
    if ctx.is_buy:
        return None
    available = ctx.held_qty - ctx.pending_sell_qty
    if qty > available:
        return (f"no shorting: sell {qty} exceeds available {max(available, 0)} "
                f"(held {ctx.held_qty}, pending sells {ctx.pending_sell_qty})")
    if ctx.config.strategies.allocations:
        owned = min(ctx.held_qty, ctx.strategy_book_qty) - ctx.pending_sell_qty_strategy
        if qty > owned:
            return (f"strategy book: {ctx.order.strategy_id} can sell at most {max(owned, 0)} {ctx.key} "
                    f"(attributed {ctx.strategy_book_qty}, pending sells {ctx.pending_sell_qty_strategy})")
    return None


def size_position_weight(ctx: CheckContext, qty: Quantity) -> str | None:
    if not ctx.is_buy:
        return None
    cap = ctx.config.limits.position_cap(ctx.order.instrument.market.value, ctx.order.instrument.symbol)
    weight = (ctx.instrument_mv + ctx.pending_buy_instrument + ctx.notional(qty)) / ctx.equity
    if weight > cap:
        return f"position weight: {ctx.key} would be {_pct(weight)} of equity (max {_pct(cap)})"
    return None


def size_gross_exposure(ctx: CheckContext, qty: Quantity) -> str | None:
    if not ctx.is_buy:
        return None
    cap = ctx.status.effective_gross_cap
    gross = (ctx.gross_mv - ctx.pending_sell_value + ctx.pending_buy_total + ctx.notional(qty)) / ctx.equity
    if gross > cap:
        sold = f"; after same-open sells {ctx.pending_sell_value:.2f}" if ctx.pending_sell_value else ""
        return (f"gross exposure: would be {_pct(gross)} (cap {_pct(cap)}; drawdown cap "
                f"{_pct(ctx.status.drawdown_gross_cap)}, vol scale {ctx.status.vol_scale}{sold})")
    return None


def size_cash(ctx: CheckContext, qty: Quantity) -> str | None:
    if not ctx.is_buy:
        return None
    buffer = ctx.config.limits.cash_buffer_pct * ctx.equity
    available = ctx.cash + ctx.pending_sell_credit - ctx.reserved_cash - buffer
    needed = ctx.notional(qty) + ctx.fees(qty)
    if needed > available:
        credit = f", same-open sell proceeds {ctx.pending_sell_credit:.2f}" if ctx.pending_sell_credit else ""
        return (f"cash: needs {needed:.2f} incl. est. fees but only {available:.2f} available "
                f"(cash {ctx.cash:.2f}{credit}, reserved {ctx.reserved_cash:.2f}, buffer {buffer:.2f})")
    return None


def size_strategy_allocation(ctx: CheckContext, qty: Quantity) -> str | None:
    allocation = ctx.config.strategies.allocations.get(ctx.order.strategy_id)
    if not ctx.is_buy or allocation is None:
        return None
    used = ctx.strategy_mv + ctx.pending_buy_strategy + ctx.notional(qty)
    cap = allocation * ctx.equity
    if used > cap:
        return (f"strategy allocation: {ctx.order.strategy_id} would use {used:.2f} "
                f"of {cap:.2f} ({_pct(allocation)})")
    return None


def size_sector(ctx: CheckContext, qty: Quantity) -> str | None:
    cfg = ctx.config.portfolio.sectors
    if not ctx.is_buy:
        return None
    cap = cfg.max_sector_weight if ctx.sector is not None else cfg.max_unclassified_weight
    if cap is None:
        return None
    weight = (ctx.sector_mv + ctx.pending_buy_sector + ctx.notional(qty)) / ctx.equity
    if weight > cap:
        label = ctx.sector or "unclassified"
        return f"sector: {label} would be {_pct(weight)} of equity (max {_pct(cap)})"
    return None


SIZING_RULES: tuple[SizingRule, ...] = (
    size_order_notional, size_turnover, size_no_short, size_position_weight,
    size_gross_exposure, size_cash, size_strategy_allocation, size_sector,
)


def is_full_exit(ctx: CheckContext, qty: Quantity) -> bool:
    """A sell that (with sells already pending) closes the whole account position in the instrument."""
    return not ctx.is_buy and qty > 0 and ctx.held_qty > 0 and qty + ctx.pending_sell_qty >= ctx.held_qty


def min_notional_violation(ctx: CheckContext, qty: Quantity) -> str | None:
    if ctx.market is None or ctx.fx is None:
        return None
    if is_full_exit(ctx, qty):  # never strand a small residual position that could not be sold
        return None
    floor = ctx.market.min_order_notional * ctx.fx
    if floor > 0 and ctx.notional(qty) < floor:
        return f"min notional: {ctx.notional(qty):.2f} is below {floor:.2f}"
    return None
