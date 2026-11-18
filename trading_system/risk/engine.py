"""Default :class:`~trading_system.core.interfaces.RiskEngine` implementation.

``DefaultRiskEngine.check`` is fail-closed: any internal error, unreadable or missing
state, a broken audit chain, missing price/FX or an audit failure yields a rejection.
Approved orders are recorded (duplicate detection, daily counters, cash/position
reservations) and every decision is appended to the hash-chained audit log.

Integration contract for the OMS (see docs/risk.md):
* call :meth:`check` once per order immediately before submission;
* submit ``decision.adjusted_quantity`` when it is not ``None``;
* call :meth:`on_fill` for each fill and :meth:`on_order_closed` when an order reaches
  a terminal status. Orders left open longer than ``paths.stale_order_hours`` block all
  new orders until reconciled — reservations are never released on a timer.
"""

from __future__ import annotations

import contextlib
import hashlib
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Order,
    OrderStatus,
    OrderType,
    RiskDecision,
    Side,
    TradingMode,
)
from trading_system.core.quantity import Quantity, as_quantity, step_of

from ._io import ProcessLock
from .audit import RiskAuditLog, iter_audit_log, verify_records
from .config import RiskConfig
from .kill_switch import KillSwitch, KillSwitchStatus
from .market_hours import MarketClock, SessionHoursFn, TradingDayFn
from .portfolio import PortfolioRiskStatus, evaluate_controls
from .rules import GATE_RULES, SIZING_RULES, CheckContext, min_notional_violation
from .state import AccountState, OrderRecord, RiskState, RiskStateError, RiskStateStore

ZERO = Decimal("0")
ONE = Decimal("1")
FxRateFn = Callable[[str, str], Decimal | None]
TERMINAL_STATUSES = frozenset({OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED,
                               OrderStatus.EXPIRED})
Valuation = tuple[dict[str, Decimal], dict[str, Quantity], dict[str, Instrument], tuple[str, ...]]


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


def _fill_key(fill: Fill) -> str:
    return f"{fill.broker_order_id}|{fill.quantity}|{fill.price}|{fill.filled_at.isoformat()}"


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
    """Rule-based, persistent, auditable risk engine satisfying the core ``RiskEngine`` protocol.

    With ``paths.state_path`` set, the engine holds an OS-level single-writer lock for its
    lifetime; a second engine on the same state rejects every order. Call :meth:`close`
    (or use it as a context manager) to release the lock.
    """

    def __init__(self, config: RiskConfig | None = None, *,
                 kill_switch: KillSwitch | None = None,
                 audit_log: RiskAuditLog | None = None,
                 state_store: RiskStateStore | None = None,
                 clock: Callable[[], datetime] | None = None,
                 trading_day: TradingDayFn | None = None,
                 session_hours: SessionHoursFn | None = None,
                 fx_rate: FxRateFn | None = None) -> None:
        self.config = config or RiskConfig()
        paths = self.config.paths
        self._clock = clock or (lambda: datetime.now(UTC))
        self.audit = audit_log or RiskAuditLog(paths.audit_log_path, clock=self._clock)
        self.kill_switch = kill_switch or KillSwitch(paths.kill_switch_state_path, paths.kill_switch_flag_path,
                                                     audit=self.audit, clock=self._clock)
        self.store = state_store or RiskStateStore(paths.state_path)
        self._fx_rate = fx_rate
        self._lock = threading.RLock()
        self._portfolio_tz = ZoneInfo(self.config.portfolio.timezone)
        self._clocks = {m: MarketClock(m, c, trading_day, session_hours) for m, c in self.config.markets.items()}
        self._config_fp = self.config.fingerprint()
        self._fatal: str | None = None
        self._no_sell_credit: set[str] = set()  # sells that failed to reach the broker: never fund buys
        self._process_lock: ProcessLock | None = None
        self.state = RiskState()
        self._startup()

    # ------------------------------------------------------------ lifecycle

    def _startup(self) -> None:
        if self.store.path is not None:
            lock = ProcessLock(f"{self.store.path}.engine.lock")
            if lock.acquire():
                self._process_lock = lock
            else:
                self._fatal = f"another risk engine process holds the lock on {self.store.path}"
        prior_run = self._verify_audit()
        if self.store.path is not None and not self.store.exists:
            if prior_run:
                self._fail(f"risk state file {self.store.path} is missing although the audit log shows prior "
                           "engine runs; restore it from backup or run `python -m trading_system.risk state init`")
            elif self._process_lock is not None:
                self.store.save(self.state)
        else:
            try:
                self.state = self.store.load()
            except RiskStateError as exc:
                self._fail(str(exc))
        if self.state.pending:
            self._fail(f"risk state has an incomplete transaction ({self.state.pending}); the audit log may "
                       "not record it. Reconcile, then run `python -m trading_system.risk state clear-pending`")
        if self.audit.path is not None and self.state.audit_seq > self.audit.last_seq:
            self._fail(f"audit log ends at seq {self.audit.last_seq} but state recorded seq "
                       f"{self.state.audit_seq}; the audit log was truncated")
        try:
            self.kill_switch.initialize(prior_run)
        except Exception as exc:
            self._fail(f"kill switch could not be initialised: {exc}")
        self.audit.append("engine_started", {"config_fingerprint": self._config_fp, "fatal": self._fatal})

    def _verify_audit(self) -> bool:
        """Verify the whole chain; return True when an earlier engine run is recorded."""
        if self.audit.path is None:
            return False
        if not self.config.paths.verify_audit_on_start:
            return self.audit.last_seq > 0
        try:
            records = list(iter_audit_log(self.audit.path))
        except Exception as exc:
            self._fail(f"audit log unreadable: {exc}")
            return True
        result = verify_records(records)
        if not result.ok:
            self._fail(f"audit log failed verification: {result.problems[0]}")
        return any(r.get("event") == "engine_started" for r in records)

    def _fail(self, reason: str) -> None:
        if self._fatal is None:
            self._fatal = reason

    def close(self) -> None:
        if self._process_lock is not None:
            self._process_lock.release()
            self._process_lock = None

    def __enter__(self) -> DefaultRiskEngine:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def fatal_reason(self) -> str | None:
        return self._fatal

    # ------------------------------------------------------------ protocol

    def kill_switch_active(self) -> bool:
        try:
            return self.kill_switch.is_active()
        except Exception:  # fail closed
            return True

    def check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        with self._lock:
            try:
                return self._check(order, account, prices)
            except Exception as exc:  # every failure must become a rejection
                decision = RiskDecision(False, order, (f"risk engine error: {type(exc).__name__}: {exc}",))
                self._safe_audit_decision(decision, account, {}, ())
                return decision

    # ------------------------------------------------------------ public helpers

    def activate_kill_switch(self, reason: str, actor: str = "system") -> KillSwitchStatus:
        return self.kill_switch.activate(reason, actor=actor)

    def reset_kill_switch(self, reason: str, actor: str) -> KillSwitchStatus:
        return self.kill_switch.reset(reason, actor)

    def set_start_of_day_equity(self, account_id: str, equity: Decimal, day: date) -> None:
        """Pin the daily-loss baseline (e.g. the broker's prior-close equity) for ``day``."""
        if equity <= 0:
            raise ValueError("start-of-day equity must be positive")
        with self._lock:
            acct = self.state.account(account_id)
            acct.sod_day, acct.sod_equity, acct.sod_source = day, equity, "pinned"
            if acct.loss_breached_day != day:
                acct.loss_breached_day = None
            self._commit("sod_equity_set", {"account_id": account_id, "equity": equity, "day": day})

    def attribute_position(self, account_id: str, strategy_id: str, key: str, quantity: Quantity,
                           reason: str, actor: str) -> None:
        """Seed or correct a strategy's attributed quantity for ``key`` ('MARKET:SYMBOL')."""
        if quantity < 0 or not strategy_id.strip() or ":" not in key or not reason.strip() or not actor.strip():
            raise ValueError("attribute_position needs strategy_id, MARKET:SYMBOL key, quantity >= 0, reason, actor")
        with self._lock:
            book = self.state.account(account_id).strategy_books.setdefault(strategy_id, {})
            previous = book.get(key, 0)
            if quantity:
                book[key] = quantity
            else:
                book.pop(key, None)
            self._commit("position_attributed", {"account_id": account_id, "strategy_id": strategy_id,
                                                 "key": key, "quantity": quantity, "previous": previous,
                                                 "reason": reason.strip(), "actor": actor.strip()})

    def portfolio_status(self, account: AccountSnapshot, prices: dict[str, Decimal]) -> PortfolioRiskStatus:
        with self._lock:
            status, _ = self._observe(account, prices, self._clock())
            self._save()
            return status

    def on_fill(self, fill: Fill) -> None:
        """Apply a broker fill; duplicates are ignored, inconsistent fills trip the kill switch.

        Raises :class:`RiskStateError` while the engine is latched; replay the fill after recovery
        (duplicates are ignored).
        """
        with self._lock:
            self._require_healthy()
            found = self._find_record(fill.client_order_id)
            if found is None:
                self._reconciliation_failure(fill.client_order_id, "fill for an order this engine never approved")
                self.audit.append("fill_unknown_order", {"client_order_id": fill.client_order_id,
                                                         "quantity": fill.quantity, "price": fill.price})
                return
            acct, record = found
            key = _fill_key(fill)
            if key in record.fill_keys:
                self.audit.append("fill_duplicate", {"client_order_id": fill.client_order_id, "fill_key": key})
                return
            problems = []
            if fill.quantity <= 0:
                problems.append(f"non-positive quantity {fill.quantity}")
            if fill.side.value != record.side:
                problems.append(f"side {fill.side.value} != approved {record.side}")
            if instrument_key(fill.instrument) != record.instrument_key:
                problems.append(f"instrument {instrument_key(fill.instrument)} != approved {record.instrument_key}")
            if record.filled_quantity + fill.quantity > record.quantity:
                problems.append(f"overfill: {record.filled_quantity} + {fill.quantity} > approved {record.quantity}")
            if problems:
                text = "; ".join(problems)
                self._reconciliation_failure(fill.client_order_id, text)
                self.audit.append("fill_inconsistent", {"client_order_id": fill.client_order_id, "problems": text})
                return
            late = not record.open
            record.fill_keys.append(key)
            record.filled_quantity += fill.quantity
            if record.filled_quantity >= record.quantity:
                record.open = False
            book = acct.strategy_books.setdefault(record.strategy_id, {})
            delta = fill.quantity if fill.side is Side.BUY else -fill.quantity
            book[record.instrument_key] = max(0, book.get(record.instrument_key, 0) + delta)
            if book[record.instrument_key] == 0:
                del book[record.instrument_key]
            self._commit("fill", {"client_order_id": fill.client_order_id, "quantity": fill.quantity,
                                  "price": fill.price, "fees": fill.fees, "side": fill.side.value,
                                  "filled_quantity": record.filled_quantity, "open": record.open, "late": late})
            if late:
                # Its reservation was already released and may have been reused by later approvals.
                self._reconciliation_failure(fill.client_order_id, "fill arrived after the order was closed")

    def _require_healthy(self) -> None:
        if self._fatal:
            raise RiskStateError(f"risk engine latched: {self._fatal}")

    def _reconciliation_failure(self, client_order_id: str, text: str) -> None:
        try:
            self._activate_reconciliation(client_order_id, text)
        except Exception as exc:
            self._fail(f"reconciliation failure on {client_order_id} ({text}) and kill switch unavailable: {exc}")
            raise

    def _activate_reconciliation(self, client_order_id: str, text: str) -> None:
        self.kill_switch.activate(f"reconciliation failure on {client_order_id}: {text}; reconcile with the "
                                  "broker before resetting", actor="risk_engine", source="reconciliation")

    def on_order_closed(self, client_order_id: str, status: OrderStatus = OrderStatus.CANCELLED) -> None:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"{status.value} is not a terminal order status")
        with self._lock:
            self._require_healthy()
            found = self._find_record(client_order_id)
            if found is None or not found[1].open:
                return
            found[1].open = False
            self._commit("order_closed", {"client_order_id": client_order_id, "status": status.value})

    def revoke_sell_credit(self, client_order_id: str) -> None:
        """A sell was not accepted by the broker (its approval may stay open if the outcome is ambiguous):
        it must no longer fund buys under ``limits.credit_pending_sells``."""
        with self._lock:
            self._no_sell_credit.add(client_order_id)

    def withdraw_approval(self, client_order_id: str, reason: str) -> bool:
        """Forget an approval whose order was provably never sent to a broker.

        The caller guarantees the order never left the process (e.g. withheld by the kill switch,
        a dry run, or a lost run lock before submission). Its reservation, daily counters and
        duplicate fingerprint are released so a later run may submit the same deterministic
        ``client_order_id``. Approvals with fills, or already closed, are never withdrawn.
        Returns True if a record was removed (audited as ``approval_withdrawn``).
        """
        if not reason.strip():
            raise ValueError("withdraw_approval requires a reason")
        with self._lock:
            self._require_healthy()
            found = self._find_record(client_order_id)
            if found is None:
                return False
            acct, record = found
            if record.filled_quantity or record.fill_keys or not record.open:
                return False
            del acct.orders[client_order_id]
            self._commit("approval_withdrawn", {"client_order_id": client_order_id, "reason": reason.strip()})
            return True

    # ------------------------------------------------------------ internals

    def _save(self) -> None:
        last = self.audit.last_seq
        if last < self.state.audit_seq:
            self._fail(f"audit log shrank to seq {last} below checkpoint {self.state.audit_seq} at runtime")
            raise RiskStateError(self._fatal or "audit log truncated")
        self.state.audit_seq = last
        self.store.save(self.state)

    def _transact(self, event: str, payload: dict[str, Any]) -> None:
        """Write-ahead commit: persist mutation + pending marker, append audit, then clear the marker.

        A crash or failure between the steps leaves ``pending`` on disk, which blocks trading at the
        next start-up. The final save also checkpoints the audit ``seq`` including this record.
        """
        if self.state.pending:
            raise RiskStateError(f"transaction {self.state.pending!r} is still pending; reconcile first")
        self.state.pending = event
        self._save()
        self.audit.append(event, payload)
        self.state.pending = None
        self._save()

    def _commit(self, event: str, payload: dict[str, Any]) -> None:
        """Commit a lifecycle change; any failure latches the engine closed."""
        if self._fatal:
            raise RiskStateError(f"risk engine latched: {self._fatal}")
        try:
            self._transact(event, payload)
        except Exception as exc:
            self._fail(f"could not persist {event}: {exc}")
            raise

    def _find_record(self, client_order_id: str) -> tuple[AccountState, OrderRecord] | None:
        for acct in self.state.accounts.values():
            record = acct.orders.get(client_order_id)
            if record is not None:
                return acct, record
        return None

    def _risk_day(self, now: datetime) -> date:
        boundary = self.config.portfolio.day_boundary
        local = now.astimezone(self._portfolio_tz)
        return (local - timedelta(hours=boundary.hour, minutes=boundary.minute)).date()

    def _durable_missing(self) -> tuple[str, ...]:
        missing = []
        if self.store.path is None:
            missing.append("state_path")
        if self.audit.path is None:
            missing.append("audit_log_path")
        if self.kill_switch.state_path is None:
            missing.append("kill_switch_state_path")
        return tuple(missing)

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

    def _sector_of(self, key: str) -> str | None:
        sector_map = self.config.portfolio.sectors.sector_map
        return sector_map.get(key.upper(), sector_map.get(key.split(":", 1)[-1].upper()))

    def _valuation(self, account: AccountSnapshot, prices: dict[str, Decimal]) -> Valuation:
        values: dict[str, Decimal] = {}
        qty: dict[str, Quantity] = {}
        instruments: dict[str, Instrument] = {}
        missing: list[str] = []
        for pos in account.positions:
            key = instrument_key(pos.instrument)
            if pos.quantity < 0:
                raise ValueError(f"short position {key} ({pos.quantity}) in a long-only account")
            if pos.quantity == 0:
                continue
            price = lookup_price(prices, pos.instrument)
            if price is None or price <= 0:
                price = pos.avg_cost
                missing.append(key)
            fx = self._fx(pos.instrument.currency, account.currency)
            if fx is None:
                raise ValueError(f"no FX rate {pos.instrument.currency}->{account.currency} to value {key}")
            values[key] = values.get(key, ZERO) + price * pos.quantity * fx
            qty[key] = qty.get(key, 0) + pos.quantity
            instruments[key] = pos.instrument
        return values, qty, instruments, tuple(missing)

    def _observe(self, account: AccountSnapshot, prices: dict[str, Decimal], now: datetime
                 ) -> tuple[PortfolioRiskStatus, Valuation]:
        cfg = self.config.portfolio
        acct = self.state.account(account.account_id)
        today = self._risk_day(now)
        equity = account.equity
        if acct.sod_day != today:
            earlier = [d for d in acct.equity_history if d < today]
            if earlier:
                acct.sod_equity, acct.sod_source = acct.equity_history[max(earlier)], "previous_observation"
            else:
                acct.sod_equity, acct.sod_source = equity, "first_observation"
            acct.sod_day = today
        if equity > 0 and (acct.high_water_mark is None or equity > acct.high_water_mark):
            acct.high_water_mark, acct.high_water_mark_at = equity, now.isoformat()
        if equity > 0:
            acct.equity_history[today] = equity
            for old in sorted(acct.equity_history)[:-cfg.equity_history_days]:
                del acct.equity_history[old]
        self._prune_records(acct, now)
        valuation = self._valuation(account, prices)
        values, _, _, missing = valuation
        warnings = [f"valuation: no price for {k}; valued at avg cost" for k in missing]
        if acct.sod_source != "pinned":
            warnings.append(f"daily loss baseline inferred ({acct.sod_source}); pin the broker's prior close "
                            "with set_start_of_day_equity")
        gross = sum(values.values(), ZERO)
        sector_weights: dict[str, Decimal] = {}
        if equity > 0 and (cfg.sectors.sector_map or cfg.sectors.max_unclassified_weight is not None):
            for key, mv in values.items():
                label = self._sector_of(key) or "UNCLASSIFIED"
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
        return status, valuation

    def _prune_records(self, acct: AccountState, now: datetime) -> None:
        retention = timedelta(days=self.config.paths.order_record_retention_days)
        for cid, record in list(acct.orders.items()):
            if not record.open and now - record.approved_at > retention:
                del acct.orders[cid]

    def _reject_early(self, order: Order, account: AccountSnapshot, reason: str,
                      metrics: dict[str, Any] | None = None, warnings: tuple[str, ...] = ()) -> RiskDecision:
        decision = RiskDecision(False, order, (reason,))
        self._safe_audit_decision(decision, account, metrics or {}, warnings)
        return decision

    def _check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        if self._fatal:
            return self._reject_early(order, account, f"risk engine unavailable: {self._fatal}")
        ks: KillSwitchStatus | None
        try:
            ks = self.kill_switch.status()
        except Exception:  # fail closed
            ks = None
        if ks is None or ks.active:
            why = ks.reason if ks is not None else "status unavailable"
            return self._reject_early(order, account, f"kill switch active: {why}")

        now = self._now_for(order)
        status, valuation = self._observe(account, prices, now)
        if self.kill_switch_active():
            self._save()
            return self._reject_early(order, account, f"kill switch active: {self.kill_switch.status().reason}",
                                      self._status_metrics(status), status.warnings)
        ctx = self._context(order, account, prices, now, status, valuation)

        reasons = [r for rule in GATE_RULES for r in rule(ctx)]
        sizing_ready = ctx.unit_price is not None and ctx.fx is not None and ctx.equity > 0 and ctx.market is not None
        caps: list[str] = []
        if sizing_ready and order.quantity > 0:
            caps = [v for rule in SIZING_RULES if (v := rule(ctx, order.quantity)) is not None]
        elif not sizing_ready and not reasons:
            reasons.append("sizing: cannot evaluate quantity limits without price, FX, equity and market config")

        approved_qty: Quantity | None = None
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
        acct = self.state.account(account.account_id)
        self.state.pending = "decision"
        try:
            self._save()
        except Exception as exc:
            return self._rollback(decision, account, acct, metrics, status.warnings,
                                  f"risk state could not be persisted: {exc}", audit=True)
        try:
            self.audit.append("decision", self._decision_payload(decision, account, metrics, status.warnings))
        except Exception as exc:
            return self._rollback(decision, account, acct, metrics, status.warnings,
                                  f"risk audit log unavailable: {exc}", audit=False)
        self.state.pending = None
        try:
            self._save()
        except Exception as exc:
            # The decision is audited and its record is durable (with the pending marker), so it stands;
            # the engine stops approving until restart resolves the marker.
            self._fail(f"risk state could not be persisted after audit: {exc}")
        return decision

    def _rollback(self, decision: RiskDecision, account: AccountSnapshot, acct: AccountState,
                  metrics: dict[str, Any], warnings: tuple[str, ...], reason: str, audit: bool) -> RiskDecision:
        """Nothing was submitted: drop the reservation and turn the outcome into a rejection."""
        if decision.approved:
            acct.orders.pop(decision.order.client_order_id, None)
        self.state.pending = None
        try:
            self._save()
        except Exception:
            self._fail(reason)
        rejected = RiskDecision(False, decision.order, (reason,))
        if audit:
            self._safe_audit_decision(rejected, account, metrics, warnings)
        return rejected

    def _max_quantity(self, ctx: CheckContext) -> Quantity:
        # Binary search in tradeable units: lots for whole-share instruments, qty_step for fractional.
        unit = step_of(ctx.order.instrument)
        lo, hi = 0, int(Decimal(ctx.order.quantity) // unit)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if all(rule(ctx, as_quantity(mid * unit)) is None for rule in SIZING_RULES):
                lo = mid
            else:
                hi = mid - 1
        return as_quantity(lo * unit)

    def _context(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal], now: datetime,
                 status: PortfolioRiskStatus, valuation: Valuation) -> CheckContext:
        values, held, _, missing = valuation
        acct = self.state.account(account.account_id)
        inst = order.instrument
        key = instrument_key(inst)
        today = self._risk_day(now)
        clock = self._clocks.get(inst.market)
        market_day = now.astimezone(clock.tz).date() if clock is not None else today
        if clock is not None and order.order_type is OrderType.MOO and not clock.in_session(now):
            target = clock.next_open(now)  # MOO orders count against the session they will trade in
            if target is not None:
                market_day = target.date()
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
        sector = self._sector_of(key)
        open_records = [r for r in acct.orders.values() if r.remaining > 0]
        stale_after = timedelta(hours=self.config.paths.stale_order_hours)
        stale = tuple(r.client_order_id for r in open_records if now - r.approved_at > stale_after)

        def pending_value(r: OrderRecord) -> Decimal:
            return r.notional * r.remaining / r.quantity

        buys = [r for r in open_records if r.side == Side.BUY.value]
        sells = [r for r in open_records if r.side == Side.SELL.value and r.instrument_key == key]
        held_keys = {k for k, q in held.items() if q > 0}
        strategy_mv = ZERO
        for book_key, book_qty in acct.strategy_books.get(order.strategy_id, {}).items():
            if held.get(book_key):
                strategy_mv += values[book_key] * min(book_qty, held[book_key]) / held[book_key]
        unattributed: tuple[str, ...] = ()
        if self.config.strategies.allocations:
            unattributed = tuple(sorted(
                k for k in held_keys
                if held[k] > sum(book.get(k, 0) for book in acct.strategy_books.values())))
        market_records = [r for r in acct.orders.values()
                          if r.market == inst.market.value and r.trading_day == market_day]
        credit_value, credit_cash = self._same_open_sells(order, market_records, now)
        return CheckContext(
            order=order, account=account, config=self.config, now=now, today=today,
            market=market_cfg, clock=clock, key=key,
            ref_price_local=ref, fx=fx, unit_price_local=unit_local, unit_price=unit,
            equity=account.equity, cash=account.cash,
            held_qty=held.get(key, 0), instrument_mv=values.get(key, ZERO), gross_mv=sum(values.values(), ZERO),
            pending_buy_total=sum((pending_value(r) for r in buys), ZERO),
            pending_buy_instrument=sum((pending_value(r) for r in buys if r.instrument_key == key), ZERO),
            pending_buy_strategy=sum((pending_value(r) for r in buys if r.strategy_id == order.strategy_id), ZERO),
            pending_buy_sector=sum((pending_value(r) for r in buys if self._sector_of(r.instrument_key) == sector),
                                   ZERO),
            pending_sell_qty=sum(r.remaining for r in sells),
            reserved_cash=sum((r.est_cost * r.remaining / r.quantity for r in buys), ZERO),
            orders_today=len(market_records),
            turnover_today=sum((r.notional for r in market_records), ZERO),
            turnover_base=acct.sod_equity if acct.sod_equity and acct.sod_equity > 0 else account.equity,
            strategy_mv=strategy_mv, sector=sector,
            sector_mv=sum((mv for k, mv in values.items() if self._sector_of(k) == sector), ZERO),
            position_count=len(held_keys),
            pending_new_instruments=len({r.instrument_key for r in buys} - held_keys),
            status=status, duplicate_reason=self._duplicate_reason(acct, account.account_id, order, now),
            stale_orders=stale, missing_prices=missing, unattributed=unattributed,
            strategy_book_qty=acct.book_quantity(order.strategy_id, key),
            pending_sell_qty_strategy=sum(r.remaining for r in sells if r.strategy_id == order.strategy_id),
            sod_source=acct.sod_source, market_day=market_day, durable_missing=self._durable_missing(),
            pending_sell_value=credit_value, pending_sell_credit=credit_cash,
        )

    def _same_open_sells(self, order: Order, market_records: list[OrderRecord],
                         now: datetime) -> tuple[Decimal, Decimal]:
        """``limits.credit_pending_sells``: (value, net proceeds) of the MOO sells this buy may be funded by.

        Only for MOO buys; only open, unfilled-remainder MOO sells of the same market and trading day (the
        same opening auction) approved within ``max_order_age_seconds`` (the current planning run).
        Proceeds are haircut by ``market_order_price_buffer_pct`` and their estimated fees. Rejected sells
        were never recorded and withdrawn/closed ones are gone or closed, so they never fund a buy.
        """
        limits = self.config.limits
        if not limits.credit_pending_sells or order.side is not Side.BUY or order.order_type is not OrderType.MOO:
            return ZERO, ZERO
        window = timedelta(seconds=limits.max_order_age_seconds)
        value = cash = ZERO
        for r in market_records:
            if (r.side != Side.SELL.value or r.order_type != OrderType.MOO.value or r.remaining <= 0
                    or r.client_order_id in self._no_sell_credit
                    or not timedelta(0) <= now - r.approved_at <= window):
                continue
            share = Decimal(r.remaining) / Decimal(r.quantity)
            gross = r.notional * share * (ONE - limits.market_order_price_buffer_pct)
            value += gross
            cash += max(ZERO, gross - r.est_cost * share)
        return value, cash

    def _duplicate_reason(self, acct: AccountState, account_id: str, order: Order, now: datetime) -> str | None:
        if self._find_record(order.client_order_id) is not None:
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

    def _record_approval(self, ctx: CheckContext, qty: Quantity, now: datetime) -> None:
        order = ctx.order
        notional = ctx.notional(qty)
        fees = ctx.fees(qty)
        acct = self.state.account(ctx.account.account_id)
        acct.orders[order.client_order_id] = OrderRecord(
            client_order_id=order.client_order_id, strategy_id=order.strategy_id,
            market=order.instrument.market.value, symbol=order.instrument.symbol, side=order.side.value,
            quantity=qty, order_type=order.order_type.value, limit_price=order.limit_price,
            approved_at=now, trading_day=ctx.market_day or ctx.today, notional=notional,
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

    def _metrics(self, ctx: CheckContext, approved_qty: Quantity | None) -> dict[str, Any]:
        metrics = self._status_metrics(ctx.status)
        qty = approved_qty if approved_qty is not None else ctx.order.quantity
        sized = ctx.unit_price is not None and ctx.fx is not None and ctx.market is not None and qty > 0
        metrics.update({
            "now": ctx.now, "market_day": ctx.market_day, "reference_price": ctx.ref_price_local, "fx": ctx.fx,
            "unit_price": ctx.unit_price, "cash": ctx.cash, "reserved_cash": ctx.reserved_cash,
            "same_open_sell_credit": ctx.pending_sell_credit, "same_open_sell_value": ctx.pending_sell_value,
            "orders_today": ctx.orders_today, "turnover_today": ctx.turnover_today,
            "notional": ctx.notional(qty) if sized else None, "est_fees": ctx.fees(qty) if sized else None,
            "held_qty": ctx.held_qty, "pending_sell_qty": ctx.pending_sell_qty, "sector": ctx.sector,
            "account_as_of": ctx.account.as_of, "sod_source": ctx.sod_source,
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
        with contextlib.suppress(Exception):  # a rejection is already the safe outcome
            self.audit.append("decision", self._decision_payload(decision, account, metrics, warnings))


__all__ = ["DefaultRiskEngine", "instrument_key", "lookup_price"]
