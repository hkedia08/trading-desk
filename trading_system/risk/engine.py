"""Default :class:`~trading_system.core.interfaces.RiskEngine` implementation.

``DefaultRiskEngine.check`` is fail-closed: any internal error, unreadable state,
missing price/FX or audit failure yields a rejection. Approved orders are recorded
(for duplicate detection, daily counters and cash/position reservations) and every
decision is appended to the hash-chained audit log.

Integration contract for the OMS (see docs/risk.md):
* call :meth:`check` once per order immediately before submission;
* submit ``decision.adjusted_quantity`` when it is not ``None``;
* call :meth:`on_fill` for each fill and :meth:`on_order_closed` when an order reaches
  a terminal status, so reservations are released (otherwise they expire after
  ``paths.reservation_ttl_hours``, which is conservative).
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Order,
    OrderStatus,
    RiskDecision,
    Side,
    TradingMode,
)

from .audit import RiskAuditLog
from .config import RiskConfig
from .kill_switch import KillSwitch, KillSwitchStatus
from .market_hours import MarketClock, TradingDayFn
from .portfolio import PortfolioRiskStatus, evaluate_controls
from .rules import GATE_RULES, SIZING_RULES, CheckContext, min_notional_violation
from .state import AccountState, OrderRecord, RiskState, RiskStateError, RiskStateStore

ZERO = Decimal("0")
ONE = Decimal("1")
FxRateFn = Callable[[str, str], Decimal | None]
TERMINAL_STATUSES = frozenset({OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED,
                               OrderStatus.EXPIRED})


def instrument_key(instrument: Instrument) -> str:
    return f"{instrument.market.value}:{instrument.symbol}"


def lookup_price(prices: dict[str, Decimal], instrument: Instrument) -> Decimal | None:
    """Prices are keyed by ``symbol``; ``MARKET:SYMBOL`` keys take precedence when present."""
    value = prices.get(instrument_key(instrument), prices.get(instrument.symbol))
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _fingerprint(account_id: str, order: Order) -> str:
    raw = "|".join([account_id, order.strategy_id, instrument_key(order.instrument), order.side.value,
                    str(order.quantity), order.order_type.value, str(order.limit_price)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _order_payload(order: Order) -> dict[str, Any]:
    return {
        "client_order_id": order.client_order_id, "strategy_id": order.strategy_id,
        "market": order.instrument.market.value, "symbol": order.instrument.symbol,
        "exchange": order.instrument.exchange, "currency": order.instrument.currency,
        "side": order.side.value, "quantity": order.quantity, "order_type": order.order_type.value,
        "limit_price": order.limit_price, "created_at": order.created_at, "mode": order.mode.value,
        "tag": order.tag,
    }


class DefaultRiskEngine:
    """Rule-based, persistent, auditable risk engine satisfying the core ``RiskEngine`` protocol."""

    def __init__(self, config: RiskConfig | None = None, *,
                 kill_switch: KillSwitch | None = None,
                 audit_log: RiskAuditLog | None = None,
                 state_store: RiskStateStore | None = None,
                 clock: Callable[[], datetime] | None = None,
                 trading_day: TradingDayFn | None = None,
                 fx_rate: FxRateFn | None = None) -> None:
        self.config = config or RiskConfig()
        paths = self.config.paths
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.audit = audit_log or RiskAuditLog(paths.audit_log_path, clock=self._clock)
        self.kill_switch = kill_switch or KillSwitch(paths.kill_switch_state_path, paths.kill_switch_flag_path,
                                                     audit=self.audit, clock=self._clock)
        self.store = state_store or RiskStateStore(paths.state_path)
        self._fx_rate = fx_rate
        self._lock = threading.RLock()
        self._portfolio_tz = ZoneInfo(self.config.portfolio.timezone)
        self._clocks = {m: MarketClock(m, c, trading_day) for m, c in self.config.markets.items()}
        self._config_fp = self.config.fingerprint()
        self._fatal: str | None = None
        try:
            self.state = self.store.load()
        except RiskStateError as exc:
            self.state = RiskState()
            self._fatal = str(exc)
        self.audit.append("engine_started", {"config_fingerprint": self._config_fp, "fatal": self._fatal})

    # ------------------------------------------------------------ protocol

    def kill_switch_active(self) -> bool:
        try:
            return self.kill_switch.is_active()
        except Exception:  # noqa: BLE001 - fail closed
            return True

    def check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        with self._lock:
            try:
                return self._check(order, account, prices)
            except Exception as exc:  # noqa: BLE001 - every failure must become a rejection
                decision = RiskDecision(False, order, (f"risk engine error: {type(exc).__name__}: {exc}",))
                self._safe_audit_decision(decision, account, {}, ())
                return decision

    # ------------------------------------------------------------ public helpers

    def activate_kill_switch(self, reason: str, actor: str = "system") -> KillSwitchStatus:
        return self.kill_switch.activate(reason, actor=actor)

    def reset_kill_switch(self, reason: str, actor: str) -> KillSwitchStatus:
        return self.kill_switch.reset(reason, actor)

    def set_start_of_day_equity(self, account_id: str, equity: Decimal, day: date) -> None:
        """Pin the daily-loss baseline (e.g. from the broker's prior close) instead of first observation."""
        with self._lock:
            acct = self.state.account(account_id)
            acct.sod_day, acct.sod_equity = day, equity
            if acct.loss_breached_day != day:
                acct.loss_breached_day = None
            self.store.save(self.state)
            self.audit.append("sod_equity_set", {"account_id": account_id, "equity": equity, "day": day})

    def portfolio_status(self, account: AccountSnapshot, prices: dict[str, Decimal]) -> PortfolioRiskStatus:
        with self._lock:
            now = self._clock()
            status, _ = self._observe(account, prices, now)
            self.store.save(self.state)
            return status

    def on_fill(self, fill: Fill) -> None:
        with self._lock:
            found = self._find_record(fill.client_order_id)
            if found is None:
                self.audit.append("fill_unknown_order", {"client_order_id": fill.client_order_id,
                                                         "quantity": fill.quantity, "price": fill.price})
                return
            acct, record = found
            record.filled_quantity = min(record.quantity, record.filled_quantity + fill.quantity)
            if record.filled_quantity >= record.quantity:
                record.open = False
            book = acct.strategy_books.setdefault(record.strategy_id, {})
            delta = fill.quantity if fill.side is Side.BUY else -fill.quantity
            book[record.instrument_key] = max(0, book.get(record.instrument_key, 0) + delta)
            if book[record.instrument_key] == 0:
                del book[record.instrument_key]
            self.store.save(self.state)
            self.audit.append("fill", {"client_order_id": fill.client_order_id, "quantity": fill.quantity,
                                       "price": fill.price, "fees": fill.fees, "side": fill.side.value,
                                       "filled_quantity": record.filled_quantity, "open": record.open})

    def on_order_closed(self, client_order_id: str, status: OrderStatus = OrderStatus.CANCELLED) -> None:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"{status.value} is not a terminal order status")
        with self._lock:
            found = self._find_record(client_order_id)
            if found is None:
                return
            found[1].open = False
            self.store.save(self.state)
            self.audit.append("order_closed", {"client_order_id": client_order_id, "status": status.value})

    # ------------------------------------------------------------ internals

    def _find_record(self, client_order_id: str) -> tuple[AccountState, OrderRecord] | None:
        for acct in self.state.accounts.values():
            record = acct.orders.get(client_order_id)
            if record is not None:
                return acct, record
        return None

    def _now_for(self, order: Order) -> datetime:
        if order.mode is TradingMode.BACKTEST and self.config.use_order_time_in_backtest:
            return order.created_at
        return self._clock()

    def _fx(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        if from_ccy == to_ccy:
            return ONE
        if self._fx_rate is None:
            return None
        rate = self._fx_rate(from_ccy, to_ccy)
        return rate if rate is not None and rate > 0 else None

    def _sector(self, instrument: Instrument) -> str | None:
        sector_map = self.config.portfolio.sectors.sector_map
        return sector_map.get(instrument_key(instrument).upper(), sector_map.get(instrument.symbol.upper()))

    def _valuation(self, account: AccountSnapshot, prices: dict[str, Decimal]
                   ) -> tuple[dict[str, Decimal], dict[str, int], dict[str, Instrument], list[str]]:
        values: dict[str, Decimal] = {}
        qty: dict[str, int] = {}
        instruments: dict[str, Instrument] = {}
        warnings: list[str] = []
        for pos in account.positions:
            key = instrument_key(pos.instrument)
            if pos.quantity < 0:
                raise ValueError(f"short position {key} ({pos.quantity}) in a long-only account")
            price = lookup_price(prices, pos.instrument)
            if price is None or price <= 0:
                price = pos.avg_cost
                warnings.append(f"valuation: no price for {key}; using avg cost {pos.avg_cost}")
            fx = self._fx(pos.instrument.currency, account.currency)
            if fx is None:
                raise ValueError(f"no FX rate {pos.instrument.currency}->{account.currency} to value {key}")
            values[key] = values.get(key, ZERO) + price * pos.quantity * fx
            qty[key] = qty.get(key, 0) + pos.quantity
            instruments[key] = pos.instrument
        return values, qty, instruments, warnings

    def _observe(self, account: AccountSnapshot, prices: dict[str, Decimal], now: datetime
                 ) -> tuple[PortfolioRiskStatus, tuple[dict[str, Decimal], dict[str, int], dict[str, Instrument]]]:
        cfg = self.config.portfolio
        acct = self.state.account(account.account_id)
        today = now.astimezone(self._portfolio_tz).date()
        equity = account.equity
        if acct.sod_day != today:
            acct.sod_day, acct.sod_equity = today, equity
        if equity > 0 and (acct.high_water_mark is None or equity > acct.high_water_mark):
            acct.high_water_mark, acct.high_water_mark_at = equity, now.isoformat()
        if equity > 0:
            acct.equity_history[today] = equity
            for old in sorted(acct.equity_history)[:-cfg.equity_history_days]:
                del acct.equity_history[old]
        self._expire_records(acct, now)
        values, qty, instruments, warnings = self._valuation(account, prices)
        gross = sum(values.values(), ZERO)
        sector_weights: dict[str, Decimal] = {}
        if equity > 0 and (cfg.sectors.sector_map or cfg.sectors.max_unclassified_weight is not None):
            for key, mv in values.items():
                label = self._sector(instruments[key]) or "UNCLASSIFIED"
                sector_weights[label] = sector_weights.get(label, ZERO) + mv / equity
        status = evaluate_controls(
            account_id=account.account_id, equity=equity, high_water_mark=acct.high_water_mark,
            sod_equity=acct.sod_equity, breached_today=acct.loss_breached_day == today,
            equity_history=acct.equity_history, gross_exposure=gross / equity if equity > 0 else ZERO,
            max_gross_exposure=self.config.limits.max_gross_exposure, cfg=cfg,
            sector_weights=sector_weights, warnings=warnings,
        )
        if status.daily_loss_breached and acct.loss_breached_day != today:
            acct.loss_breached_day = today
            self.audit.append("daily_loss_breach", {"account_id": account.account_id,
                                                    "daily_return": status.daily_return, "day": today})
        if status.kill_switch_required and not self.kill_switch_active():
            reason = "; ".join(status.buy_block_reasons) or "portfolio control breach"
            self.kill_switch.activate(f"auto: {reason}", actor="risk_engine", source="portfolio_control")
        return status, (values, qty, instruments)

    def _expire_records(self, acct: AccountState, now: datetime) -> None:
        paths = self.config.paths
        ttl = timedelta(hours=paths.reservation_ttl_hours)
        retention = timedelta(days=paths.order_record_retention_days)
        for cid, record in list(acct.orders.items()):
            age = now - record.approved_at
            if record.open and age > ttl:
                record.open = False
            if not record.open and age > retention:
                del acct.orders[cid]

    def _check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        if self._fatal:
            decision = RiskDecision(False, order, (f"risk state unavailable: {self._fatal}",))
            self._safe_audit_decision(decision, account, {}, ())
            return decision
        ks: KillSwitchStatus | None
        try:
            ks = self.kill_switch.status()
        except Exception:  # noqa: BLE001 - fail closed
            ks = None
        if ks is None or ks.active:
            why = ks.reason if ks is not None else "status unavailable"
            decision = RiskDecision(False, order, (f"kill switch active: {why}",))
            self._safe_audit_decision(decision, account, {}, ())
            return decision

        now = self._now_for(order)
        status, (values, held, instruments) = self._observe(account, prices, now)
        if self.kill_switch_active():
            decision = RiskDecision(False, order, (f"kill switch active: {self.kill_switch.status().reason}",))
            self.store.save(self.state)
            self._safe_audit_decision(decision, account, self._status_metrics(status), status.warnings)
            return decision
        ctx = self._context(order, account, prices, now, status, values, held, instruments)

        reasons = [r for rule in GATE_RULES for r in rule(ctx)]
        sizing_ready = ctx.unit_price is not None and ctx.fx is not None and ctx.equity > 0 and ctx.market is not None
        caps: list[str] = []
        if sizing_ready and order.quantity > 0:
            caps = [v for rule in SIZING_RULES if (v := rule(ctx, order.quantity)) is not None]
        elif not sizing_ready and not reasons:
            reasons.append("sizing: cannot evaluate quantity limits without price, FX, equity and market config")

        approved_qty: int | None = None
        notes: list[str] = []
        if not reasons and not caps:
            approved_qty = order.quantity
        elif not reasons and self.config.limits.allow_downsize:
            best = self._max_quantity(ctx)
            if best > 0:
                approved_qty = best
                notes = [f"downsized {order.quantity} -> {best}: " + "; ".join(caps)]
        if approved_qty is not None and (floor := min_notional_violation(ctx, approved_qty)):
            reasons.append(floor)
            approved_qty = None
        if approved_qty is None:
            decision = RiskDecision(False, order, tuple(reasons + caps) or ("rejected",))
        else:
            adjusted = approved_qty if approved_qty != order.quantity else None
            text = notes or [f"approved: {len(GATE_RULES)} gate and {len(SIZING_RULES)} sizing checks passed"]
            decision = RiskDecision(True, order, tuple(text + list(status.warnings)), adjusted)
            self._record_approval(ctx, approved_qty, now)
        metrics = self._metrics(ctx, approved_qty)
        try:
            self.store.save(self.state)
        except Exception as exc:  # noqa: BLE001
            if decision.approved:
                self.state.account(account.account_id).orders.pop(order.client_order_id, None)
            decision = RiskDecision(False, order, (f"risk state could not be persisted: {exc}",))
        try:
            self.audit.append("decision", self._decision_payload(decision, account, metrics, status.warnings))
        except Exception as exc:  # noqa: BLE001
            if decision.approved:
                self.state.account(account.account_id).orders.pop(order.client_order_id, None)
                try:
                    self.store.save(self.state)
                except Exception:  # noqa: BLE001
                    self._fatal = "state save failed after audit failure"
            decision = RiskDecision(False, order, (f"risk audit log unavailable: {exc}",))
        return decision

    def _max_quantity(self, ctx: CheckContext) -> int:
        lot = max(1, ctx.order.instrument.lot_size)
        lo, hi = 0, ctx.order.quantity // lot
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if all(rule(ctx, mid * lot) is None for rule in SIZING_RULES):
                lo = mid
            else:
                hi = mid - 1
        return lo * lot

    def _context(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal], now: datetime,
                 status: PortfolioRiskStatus, values: dict[str, Decimal], held: dict[str, int],
                 instruments: dict[str, Instrument]) -> CheckContext:
        acct = self.state.account(account.account_id)
        inst = order.instrument
        key = instrument_key(inst)
        today = now.astimezone(self._portfolio_tz).date()
        market_cfg = self.config.markets.get(inst.market)
        ref = lookup_price(prices, inst)
        fx = self._fx(inst.currency, account.currency)
        unit_local: Decimal | None = None
        if ref is not None and ref > 0:
            if order.limit_price is not None and order.limit_price > 0:
                unit_local = order.limit_price
            elif order.side is Side.BUY:
                unit_local = ref * (ONE + self.config.limits.market_order_price_buffer_pct)
            else:
                unit_local = ref
        unit = unit_local * fx if unit_local is not None and fx is not None else None
        sector = self._sector(inst)
        open_records = [r for r in acct.orders.values() if r.remaining > 0]

        def pending_value(r: OrderRecord) -> Decimal:
            return r.notional * r.remaining / r.quantity

        def record_sector(r: OrderRecord) -> str | None:
            sector_map = self.config.portfolio.sectors.sector_map
            return sector_map.get(r.instrument_key.upper(), sector_map.get(r.symbol.upper()))

        buys = [r for r in open_records if r.side == Side.BUY.value]
        held_keys = {k for k, q in held.items() if q > 0}
        strategy_mv = ZERO
        for book_key, book_qty in acct.strategy_books.get(order.strategy_id, {}).items():
            if held.get(book_key):
                strategy_mv += values[book_key] * min(book_qty, held[book_key]) / held[book_key]
        sector_mv = sum((mv for k, mv in values.items() if self._sector(instruments[k]) == sector), ZERO)
        today_records = [r for r in acct.orders.values() if r.trading_day == today]
        return CheckContext(
            order=order, account=account, config=self.config, now=now, today=today,
            market=market_cfg, clock=self._clocks.get(inst.market), key=key,
            ref_price_local=ref, fx=fx, unit_price_local=unit_local, unit_price=unit,
            equity=account.equity, cash=account.cash,
            held_qty=held.get(key, 0), instrument_mv=values.get(key, ZERO), gross_mv=sum(values.values(), ZERO),
            pending_buy_total=sum((pending_value(r) for r in buys), ZERO),
            pending_buy_instrument=sum((pending_value(r) for r in buys if r.instrument_key == key), ZERO),
            pending_buy_strategy=sum((pending_value(r) for r in buys if r.strategy_id == order.strategy_id), ZERO),
            pending_buy_sector=sum((pending_value(r) for r in buys if record_sector(r) == sector), ZERO),
            pending_sell_qty=sum(r.remaining for r in open_records
                                 if r.side == Side.SELL.value and r.instrument_key == key),
            reserved_cash=sum((r.est_cost * r.remaining / r.quantity for r in buys), ZERO),
            orders_today=len(today_records),
            turnover_today=sum((r.notional for r in today_records), ZERO),
            turnover_base=acct.sod_equity if acct.sod_equity and acct.sod_equity > 0 else account.equity,
            strategy_mv=strategy_mv, sector=sector, sector_mv=sector_mv,
            position_count=len(held_keys),
            pending_new_instruments=len({r.instrument_key for r in buys} - held_keys),
            status=status, duplicate_reason=self._duplicate_reason(acct, account.account_id, order, now),
        )

    def _duplicate_reason(self, acct: AccountState, account_id: str, order: Order, now: datetime) -> str | None:
        if order.client_order_id in acct.orders:
            return f"duplicate: client_order_id {order.client_order_id!r} was already approved"
        window = timedelta(seconds=self.config.limits.duplicate_window_seconds)
        if window <= timedelta(0):
            return None
        fp = _fingerprint(account_id, order)
        for record in acct.orders.values():
            if record.fingerprint == fp and timedelta(0) <= now - record.approved_at <= window:
                return (f"duplicate: identical order {record.client_order_id!r} approved "
                        f"{int((now - record.approved_at).total_seconds())}s ago")
        return None

    def _record_approval(self, ctx: CheckContext, qty: int, now: datetime) -> None:
        order = ctx.order
        notional = ctx.notional(qty)
        fees = ctx.fees(qty)
        acct = self.state.account(ctx.account.account_id)
        acct.orders[order.client_order_id] = OrderRecord(
            client_order_id=order.client_order_id, strategy_id=order.strategy_id,
            market=order.instrument.market.value, symbol=order.instrument.symbol, side=order.side.value,
            quantity=qty, order_type=order.order_type.value, limit_price=order.limit_price,
            approved_at=now, trading_day=ctx.today, notional=notional,
            est_cost=notional + fees if ctx.is_buy else fees,
            fingerprint=_fingerprint(ctx.account.account_id, order),
        )

    @staticmethod
    def _status_metrics(status: PortfolioRiskStatus) -> dict[str, Any]:
        return {
            "equity": status.equity, "high_water_mark": status.high_water_mark, "drawdown": status.drawdown,
            "drawdown_level": status.drawdown_level, "daily_return": status.daily_return,
            "vol_scale": status.vol_scale, "effective_gross_cap": status.effective_gross_cap,
            "gross_exposure": status.gross_exposure,
        }

    def _metrics(self, ctx: CheckContext, approved_qty: int | None) -> dict[str, Any]:
        metrics = self._status_metrics(ctx.status)
        qty = approved_qty if approved_qty is not None else ctx.order.quantity
        sized = ctx.unit_price is not None and ctx.fx is not None and ctx.market is not None and qty > 0
        metrics.update({
            "now": ctx.now, "trading_day": ctx.today, "reference_price": ctx.ref_price_local, "fx": ctx.fx,
            "unit_price": ctx.unit_price, "cash": ctx.cash, "reserved_cash": ctx.reserved_cash,
            "orders_today": ctx.orders_today, "turnover_today": ctx.turnover_today,
            "notional": ctx.notional(qty) if sized else None, "est_fees": ctx.fees(qty) if sized else None,
            "held_qty": ctx.held_qty, "pending_sell_qty": ctx.pending_sell_qty, "sector": ctx.sector,
        })
        return metrics

    def _decision_payload(self, decision: RiskDecision, account: AccountSnapshot, metrics: dict[str, Any],
                          warnings: tuple[str, ...]) -> dict[str, Any]:
        return {
            "account_id": account.account_id, "approved": decision.approved, "reasons": list(decision.reasons),
            "adjusted_quantity": decision.adjusted_quantity, "order": _order_payload(decision.order),
            "metrics": metrics, "warnings": list(warnings), "config_fingerprint": self._config_fp,
        }

    def _safe_audit_decision(self, decision: RiskDecision, account: AccountSnapshot,
                             metrics: dict[str, Any], warnings: tuple[str, ...]) -> None:
        try:
            self.audit.append("decision", self._decision_payload(decision, account, metrics, warnings))
        except Exception:  # noqa: BLE001 - a rejection is already the safe outcome
            pass


def build_engine(config: RiskConfig, **kwargs: Any) -> DefaultRiskEngine:
    return DefaultRiskEngine(config, **kwargs)


__all__ = ["DefaultRiskEngine", "build_engine", "instrument_key", "lookup_price"]
