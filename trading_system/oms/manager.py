"""OrderManager: risk-gated, idempotent, rate-limited, audited order submission and lifecycle."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal

from trading_system.core.clock import utc_now
from trading_system.core.interfaces import Broker, RiskEngine
from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Order,
    OrderStatus,
    OrderType,
    RiskDecision,
    TargetWeight,
)
from trading_system.core.quantity import Quantity, as_quantity, floor_quantity, split_quantity

from ..broker.audit import AuditLog
from ..broker.errors import BrokerError, TransientBrokerError, UnknownOrderError
from ..broker.ratelimit import RateLimiter
from ..broker.serialization import order_to_dict
from .planner import PlannerConfig, RebalancePlan, make_client_order_id, plan_rebalance
from .reconcile import ReconciliationReport, reconcile
from .state import InvalidTransitionError, is_terminal
from .statement import EodStatement, build_statement
from .store import OmsOrder, OmsStore, fill_key


class KillSwitchActiveError(Exception):
    """Raised when a rebalance is attempted while the risk kill switch is active."""


class RebalanceConflictError(Exception):
    """A different plan was already submitted for this strategy and date."""


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5
    multiplier: float = 2.0
    max_delay: float = 8.0

    def delay(self, attempt: int) -> float:
        return min(self.base_delay * self.multiplier ** (attempt - 1), self.max_delay)


@dataclass(frozen=True)
class RebalanceResult:
    plan: RebalancePlan
    orders: tuple[OmsOrder, ...]
    replayed: bool = False

    @property
    def submitted(self) -> tuple[OmsOrder, ...]:
        return tuple(o for o in self.orders if o.status not in (OrderStatus.NEW, OrderStatus.REJECTED))

    @property
    def rejected(self) -> tuple[OmsOrder, ...]:
        return tuple(o for o in self.orders if o.status is OrderStatus.REJECTED)


@dataclass(frozen=True)
class SyncResult:
    new_fills: tuple[Fill, ...]
    transitions: tuple[tuple[str, OrderStatus, OrderStatus], ...]
    unknown_fills: tuple[Fill, ...] = field(default_factory=tuple)
    errors: tuple[str, ...] = field(default_factory=tuple)


class OrderManager:
    """Single entry point between strategies and a Broker.

    Guarantees: every order passes ``RiskEngine.check`` (and the kill switch) before reaching the
    broker; client_order_ids are deterministic so replays never double-trade; every lifecycle
    change is persisted (SQLite) and appended to the audit log; submissions are rate limited
    below SEBI's 10 orders/second threshold.
    """

    def __init__(self, broker: Broker, risk: RiskEngine, store: OmsStore, audit: AuditLog, *,
                 rate_limiter: RateLimiter | None = None, retry: RetryPolicy | None = None,
                 planner_config: PlannerConfig | None = None, cash_tolerance: Decimal = Decimal("1.00"),
                 clock: Callable[[], datetime] = utc_now, sleep: Callable[[float], None] = time.sleep,
                 tag: str | None = None) -> None:
        self.broker = broker
        self.risk = risk
        self.store = store
        self.audit = audit
        self.rate_limiter = rate_limiter or RateLimiter()
        self.retry = retry or RetryPolicy()
        self.planner_config = planner_config or PlannerConfig()
        self.cash_tolerance = cash_tolerance
        self._clock = clock
        self._sleep = sleep
        self.tag = tag

    # ------------------------------------------------------------------ helpers
    def _log(self, event: str, client_order_id: str | None = None, **payload: object) -> None:
        self.audit.append(event, client_order_id=client_order_id, mode=self.broker.mode.value, **payload)

    def _transition(self, cid: str, status: OrderStatus, detail: str, *,
                    broker_order_id: str | None = None, reasons: tuple[str, ...] | None = None) -> bool:
        before = self.store.require(cid).status
        changed = self.store.transition(cid, status, detail=detail, broker_order_id=broker_order_id,
                                        reasons=reasons)
        if changed:
            self._log("order_status", cid, from_status=before.value, to_status=status.value, detail=detail)
        return changed

    def _probe_broker(self, cid: str) -> OrderStatus | None:
        """Broker-side status; NEW means the broker confirms it has no such order; None = unknown."""
        try:
            return self.broker.get_order_status(cid)
        except UnknownOrderError:
            return OrderStatus.NEW
        except BrokerError as exc:
            self._log("status_probe_error", cid, error=str(exc))
            return None

    def _adopt_broker_status(self, cid: str, status: OrderStatus, detail: str) -> None:
        """Move a NEW order to what the broker reports, via SUBMITTED when it is (or was) working."""
        if status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            self._transition(cid, status, detail)
            return
        self._transition(cid, OrderStatus.SUBMITTED, f"{detail}: order found at broker")
        if status is not OrderStatus.SUBMITTED:
            self._transition(cid, status, detail)

    def _withdraw(self, cid: str, absent_status: OrderStatus, detail: str,
                  reasons: tuple[str, ...] | None = None) -> OmsOrder:
        """Finalise a NEW order. If an earlier send may have reached the broker, cancel it there
        and only go terminal once the broker confirms the order is gone; otherwise keep tracking."""
        record = self.store.require(cid)
        if record.attempts == 0:
            self._transition(cid, absent_status, detail, reasons=reasons)
            return self.store.require(cid)
        # Persist the intent first so resume_pending() can never resend this order.
        self.store.request_withdrawal(cid, absent_status, detail)
        try:
            self.broker.cancel(cid)
            self._log("broker_cancel_ok", cid, detail=detail)
        except UnknownOrderError:
            self._transition(cid, absent_status, f"{detail}; broker has no such order", reasons=reasons)
            return self.store.require(cid)
        except BrokerError as exc:
            self._log("broker_cancel_failed", cid, detail=detail, error=str(exc))
        status = self._probe_broker(cid)
        if status is None:
            self.store.set_error(cid, f"{detail}: broker state unknown; order may be live")
            self._log("order_state_unresolved", cid, detail=detail)
        elif status is OrderStatus.NEW:
            self._transition(cid, absent_status, f"{detail}; broker has no such order", reasons=reasons)
        else:
            self._adopt_broker_status(cid, status, detail)
        return self.store.require(cid)

    def _refuse_kill_switch(self, cid: str, detail: str) -> OmsOrder:
        record = self._withdraw(cid, OrderStatus.REJECTED, detail, reasons=("kill switch active",))
        self._log("order_refused_kill_switch", cid, detail=detail, status=record.status.value)
        return record

    def initialize_ledger(self, *, force: bool = False) -> bool:
        """Seed the internal ledger from the broker once (or re-baseline with ``force``)."""
        if self.store.ledger_seeded() and not force:
            return False
        account = self.broker.get_account()
        self.store.seed_ledger(account)
        self._log("ledger_seeded" if not force else "ledger_rebaselined", account_id=account.account_id,
                  cash=account.cash, positions=[(p.instrument.symbol, p.quantity) for p in account.positions])
        return True

    # ------------------------------------------------------------------ order construction
    def orders_from_plan(self, plan: RebalancePlan, *, order_type: OrderType = OrderType.MOO,
                         run_tag: str = "") -> list[Order]:
        created = self._clock()
        orders = []
        for intent in plan.intents:
            cid = make_client_order_id(plan.strategy_id, plan.as_of, intent.instrument.symbol, intent.side,
                                       intent.quantity, run_tag)
            orders.append(Order(cid, plan.strategy_id, intent.instrument, intent.side, intent.quantity,
                                order_type, None, created, self.broker.mode, self.tag or plan.strategy_id))
        return orders

    # ------------------------------------------------------------------ submission
    def submit(self, order: Order, prices: Mapping[str, Decimal],
               account: AccountSnapshot | None = None, *,
               pre_approved: RiskDecision | None = None) -> OmsOrder:
        """Risk-check (unless ``pre_approved``) and send ``order``.

        ``pre_approved`` is an approving :class:`RiskDecision` already obtained from this OMS's
        risk engine for exactly this order (e.g. by the ops pipeline's risk step); the engine
        records approvals, so checking twice would reject the order as a duplicate. The kill
        switch is still checked before every send attempt.
        """
        if pre_approved is not None and (not pre_approved.approved
                                         or pre_approved.order.client_order_id != order.client_order_id):
            raise ValueError("pre_approved must be an approving decision for this exact order")
        existing = self.store.get(order.client_order_id)
        if existing is not None and existing.status is not OrderStatus.NEW:
            self._log("submit_idempotent_skip", order.client_order_id, status=existing.status.value)
            return existing
        if existing is None:
            self.initialize_ledger()
            self.store.insert(order)
            self._log("order_created", order.client_order_id, order=order_to_dict(order))
        else:
            order = existing.order  # resume a NEW order exactly as persisted
            pending = self.store.withdrawal(order.client_order_id)
            if pending is not None:
                target, detail = pending
                self._log("submit_blocked_withdrawal_pending", order.client_order_id, detail=detail)
                return self._withdraw(order.client_order_id, target, detail)
        cid = order.client_order_id

        if self.risk.kill_switch_active():
            return self._refuse_kill_switch(cid, "kill switch active")

        already_approved = existing is not None and bool(existing.reasons)
        if pre_approved is not None and not already_approved:
            self._log("risk_decision", cid, approved=True, reasons=list(pre_approved.reasons),
                      adjusted_quantity=pre_approved.adjusted_quantity, source="pre_approved")
            self.store.transition(cid, OrderStatus.NEW, reasons=pre_approved.reasons or ("approved",))
            already_approved = True
        if not already_approved:
            snapshot = account or self.broker.get_account()
            decision = self.risk.check(order, snapshot, dict(prices))
            self._log("risk_decision", cid, approved=decision.approved, reasons=list(decision.reasons),
                      adjusted_quantity=decision.adjusted_quantity)
            if not decision.approved:
                self._transition(cid, OrderStatus.REJECTED, "risk rejected", reasons=decision.reasons)
                return self.store.require(cid)
            adjusted = decision.adjusted_quantity
            if adjusted is not None and adjusted != order.quantity:
                qty = floor_quantity(min(adjusted, order.quantity), order.instrument)
                if qty <= 0:
                    self._transition(cid, OrderStatus.REJECTED, "risk adjusted quantity to zero",
                                     reasons=decision.reasons)
                    return self.store.require(cid)
                order = replace(order, quantity=qty)
                self.store.replace_order(order, f"risk adjusted quantity to {qty}")
                self._log("risk_adjusted", cid, quantity=qty)
            self.store.transition(cid, OrderStatus.NEW, reasons=decision.reasons or ("approved",))

        for attempt in range(1, self.retry.max_attempts + 1):
            if self.risk.kill_switch_active():
                return self._refuse_kill_switch(cid, "kill switch active before send")
            waited = self.rate_limiter.acquire()
            self._log("submit_attempt", cid, attempt=attempt, rate_limit_wait=round(waited, 6))
            # Durable *before* the broker call: if the process dies inside submit(), attempts > 0 tells
            # the kill switch / withdrawal path that the order may be live at the broker.
            self.store.record_attempt(cid, "send in progress")
            try:
                broker_id = self.broker.submit(order)
            except TransientBrokerError as exc:
                self.store.set_error(cid, str(exc))
                self._log("submit_transient_error", cid, attempt=attempt, error=str(exc))
                if attempt < self.retry.max_attempts:
                    self._sleep(self.retry.delay(attempt))
                continue
            except BrokerError as exc:
                self.store.set_error(cid, str(exc))
                sent_before = attempt > 1 or (existing is not None and existing.attempts > 0)
                if sent_before:
                    # An earlier attempt may have placed the order (e.g. Alpaca 422 duplicate whose
                    # lookup failed); never mark it REJECTED unless the broker confirms it is absent.
                    status = self._probe_broker(cid)
                    if status is None:
                        self._log("submit_ambiguous", cid, attempt=attempt, error=str(exc))
                        return self.store.require(cid)
                    if status is not OrderStatus.NEW:
                        self._adopt_broker_status(cid, status, f"broker error after earlier attempt: {exc}")
                        return self.store.require(cid)
                self._transition(cid, OrderStatus.REJECTED, f"broker rejected: {exc}",
                                 reasons=(f"broker: {exc}",))
                return self.store.require(cid)
            self.store.set_error(cid, None)
            self._transition(cid, OrderStatus.SUBMITTED, "accepted by broker", broker_order_id=broker_id)
            return self.store.require(cid)
        self._log("submit_gave_up", cid, attempts=self.retry.max_attempts)
        return self.store.require(cid)

    def resume_pending(self, prices: Mapping[str, Decimal]) -> list[OmsOrder]:
        """Retry NEW orders whose submission never completed (same client_order_id => safe)."""
        return [self.submit(r.order, prices) for r in self.store.orders(frozenset({OrderStatus.NEW}))]

    def rebalance(self, targets: Sequence[TargetWeight], prices: Mapping[str, Decimal], *,
                  strategy_id: str | None = None, as_of: date | None = None,
                  order_type: OrderType = OrderType.MOO, config: PlannerConfig | None = None,
                  run_tag: str = "") -> RebalanceResult:
        if self.risk.kill_switch_active():
            self._log("rebalance_refused_kill_switch", strategy_id=strategy_id)
            raise KillSwitchActiveError("Kill switch active: rebalance refused")
        self.initialize_ledger()
        account = self.broker.get_account()
        plan = plan_rebalance(targets, account, prices, config=config or self.planner_config,
                              strategy_id=strategy_id, as_of=as_of)
        key = plan.as_of.isoformat() + (f"#{run_tag}" if run_tag else "")
        previous = self.store.get_run(plan.strategy_id, key)
        if previous is not None and previous != plan.plan_hash:
            self._log("rebalance_conflict", strategy_id=plan.strategy_id, as_of=key)
            raise RebalanceConflictError(
                f"A different plan was already submitted for {plan.strategy_id} on {key}; "
                "use a new run_tag after reviewing open orders")
        self.store.save_run(plan.strategy_id, key, plan.plan_hash)
        self._log("rebalance_planned", strategy_id=plan.strategy_id, as_of=key, plan_hash=plan.plan_hash,
                  intents=[(i.instrument.symbol, i.side.value, i.quantity, i.reason) for i in plan.intents],
                  skipped=[(s.symbol, s.reason) for s in plan.skipped], replay=previous is not None)
        records = tuple(self.submit(order, prices, account)
                        for order in self.orders_from_plan(plan, order_type=order_type, run_tag=run_tag))
        return RebalanceResult(plan, records, replayed=previous is not None)

    # ------------------------------------------------------------------ lifecycle sync
    def sync(self, since: datetime | None = None) -> SyncResult:
        """Pull fills and statuses from the broker and advance the persisted state machine."""
        open_orders = self.store.open_orders()
        cursor = self.store.meta("fill_cursor")
        if since is None:
            if cursor is not None:
                since = datetime.fromisoformat(cursor)
            elif open_orders:
                since = min(o.order.created_at for o in open_orders) - timedelta(days=1)
            else:
                since = datetime(1970, 1, 1, tzinfo=UTC)
        new_fills: list[Fill] = []
        unknown: list[Fill] = []
        errors: list[str] = []
        transitions: list[tuple[str, OrderStatus, OrderStatus]] = []
        latest = since
        seen: dict[str, int] = {}
        for fill in sorted(self.broker.get_fills(since), key=lambda f: (f.filled_at, f.client_order_id)):
            latest = max(latest, fill.filled_at)
            if self.store.get(fill.client_order_id) is None:
                unknown.append(fill)
                self._log("unknown_fill", fill.client_order_id, fill=fill)
                continue
            # Identical fills always arrive in the same batch (same filled_at >= cursor), so the
            # per-batch occurrence index is stable across repeated syncs.
            base = fill_key(fill)
            occurrence = seen.get(base, 0)
            seen[base] = occurrence + 1
            booked = self.store.apply_fill(fill, occurrence)
            if booked is not None:
                new_fills.append(fill)
                self._log("fill", fill.client_order_id, fill=fill, realized_pnl=booked.realized_pnl,
                          fill_key=booked.fill_key)
        self.store.set_meta("fill_cursor", latest.isoformat())
        for record in self.store.open_orders():
            cid = record.client_order_id
            try:
                status = self.broker.get_order_status(cid)
            except BrokerError as exc:
                errors.append(f"{cid}: {exc}")
                self._log("status_poll_error", cid, error=str(exc))
                continue
            current = self.store.require(cid)
            if status is OrderStatus.SUBMITTED and current.filled_quantity > 0:
                status = OrderStatus.PARTIALLY_FILLED
            try:
                if self._transition(cid, status, "broker status sync"):
                    transitions.append((cid, record.status, status))
            except InvalidTransitionError as exc:
                errors.append(f"{cid}: {exc}")
                self._log("invalid_transition", cid, error=str(exc))
            after = self.store.require(cid)
            if after.status is OrderStatus.FILLED and after.filled_quantity != after.order.quantity:
                self._log("fill_quantity_mismatch", cid, filled=after.filled_quantity,
                          ordered=after.order.quantity)
        errors.extend(self.forward_to_risk())
        return SyncResult(tuple(new_fills), tuple(transitions), tuple(unknown), tuple(errors))

    def forward_to_risk(self) -> list[str]:
        """Report booked fills and closed orders to the risk engine (``on_fill``/``on_order_closed``).

        Durable and idempotent: a ledger-fill cursor and per-order markers in the OMS store record
        what was delivered, so anything the engine could not accept (e.g. while latched) is
        replayed by the next call. The risk engine also de-duplicates fills itself.
        """
        on_fill = getattr(self.risk, "on_fill", None)
        on_closed = getattr(self.risk, "on_order_closed", None)
        errors: list[str] = []
        if on_fill is not None:
            fills = self.store.fills()
            cursor = int(self.store.meta("risk_fill_cursor") or 0)
            for index in range(cursor, len(fills)):
                booked = fills[index].fill
                try:
                    on_fill(booked)
                except Exception as exc:
                    errors.append(f"risk on_fill {booked.client_order_id}: {exc}")
                    self._log("risk_callback_failed", booked.client_order_id, hook="on_fill", error=str(exc))
                    break
                self.store.set_meta("risk_fill_cursor", str(index + 1))
        if on_closed is not None:
            closed = frozenset({OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED})
            for record in self.store.orders(closed):
                marker = f"risk_closed:{record.client_order_id}"
                if self.store.meta(marker):
                    continue
                try:
                    on_closed(record.client_order_id, record.status)
                except Exception as exc:
                    errors.append(f"risk on_order_closed {record.client_order_id}: {exc}")
                    self._log("risk_callback_failed", record.client_order_id, hook="on_order_closed",
                              error=str(exc))
                    break
                self.store.set_meta(marker, record.status.value)
        return errors

    def cancel(self, client_order_id: str, reason: str = "cancel requested") -> OmsOrder:
        record = self.store.require(client_order_id)
        if is_terminal(record.status):
            return record
        if record.status is OrderStatus.NEW:
            return self._withdraw(client_order_id, OrderStatus.CANCELLED, reason)
        self.rate_limiter.acquire()
        self._log("cancel_requested", client_order_id, reason=reason)
        self.broker.cancel(client_order_id)
        status = self.broker.get_order_status(client_order_id)
        self._transition(client_order_id, status, reason)
        return self.store.require(client_order_id)

    def cancel_all_open(self, reason: str = "cancel all") -> list[OmsOrder]:
        results = []
        for record in self.store.orders(frozenset({OrderStatus.NEW, OrderStatus.SUBMITTED,
                                                   OrderStatus.PARTIALLY_FILLED})):
            try:
                results.append(self.cancel(record.client_order_id, reason))
            except BrokerError as exc:
                self._log("cancel_error", record.client_order_id, error=str(exc))
        self.forward_to_risk()
        return results

    def enforce_kill_switch(self) -> list[OmsOrder]:
        """If the kill switch is active, cancel every open order; return what was cancelled."""
        if not self.risk.kill_switch_active():
            return []
        self._log("kill_switch_enforced")
        return self.cancel_all_open("kill switch active")

    # ------------------------------------------------------------------ corporate actions
    def apply_split(self, key: str, instrument: Instrument, ratio: Decimal,
                    price: Decimal) -> dict[str, object] | None:
        """Mirror a split/bonus already applied at the broker in the ledger and the risk books.

        Idempotent per ``key`` (ledger) and per ``key``/strategy (risk books), so a crash between
        the steps is completed by the next call.
        """
        result = self.store.apply_split(key, instrument.symbol, ratio, price)
        if result is not None:
            self._log("ledger_corporate_action", None, adjustment=result)
        self._adjust_risk_books(key, f"{instrument.market.value}:{instrument.symbol}",
                                lambda q: split_quantity(q, ratio, instrument))
        return result

    def apply_cash_dividend(self, key: str, instrument: Instrument,
                            amount_per_share: Decimal) -> dict[str, object] | None:
        result = self.store.apply_cash_credit(key, instrument.symbol, amount_per_share)
        if result is not None:
            self._log("ledger_corporate_action", None, adjustment=result)
        return result

    def apply_symbol_change(self, key: str, old: Instrument, new: Instrument) -> dict[str, object] | None:
        result = self.store.rename_position(key, old.symbol, new)
        if result is not None:
            self._log("ledger_corporate_action", None, adjustment=result)
        self._adjust_risk_books(key, f"{old.market.value}:{old.symbol}", lambda q: q,
                                new_key=f"{new.market.value}:{new.symbol}")
        return result

    def _adjust_risk_books(self, key: str, book_key: str, scale: Callable[[Quantity], Quantity], *,
                           new_key: str | None = None) -> list[str]:
        """Keep the risk engine's per-strategy attributed quantities consistent with the position.

        Uses the engine's audited ``attribute_position``; a failure (e.g. latched engine) is logged
        and retried on the next call (per-strategy markers make the scaling apply exactly once).
        """
        attribute = getattr(self.risk, "attribute_position", None)
        state = getattr(self.risk, "state", None)
        if attribute is None or state is None:
            return []
        errors: list[str] = []
        account_id = self.broker.get_account().account_id
        books = state.account(account_id).strategy_books
        for strategy_id in sorted(books):
            marker = f"risk_adjustment:{key}:{strategy_id}"
            if self.store.meta(marker):
                continue
            book = books[strategy_id]
            qty = as_quantity(book.get(book_key, 0))
            reason = f"corporate action {key}"
            try:
                if qty and new_key is None:
                    attribute(account_id, strategy_id, book_key, max(0, scale(qty)), reason, "corporate_actions")
                elif qty and new_key is not None:
                    attribute(account_id, strategy_id, new_key, as_quantity(book.get(new_key, 0) + qty), reason,
                              "corporate_actions")
                    attribute(account_id, strategy_id, book_key, 0, reason, "corporate_actions")
            except Exception as exc:
                errors.append(f"risk book {strategy_id} {book_key}: {exc}")
                self._log("risk_book_adjustment_failed", key=key, strategy_id=strategy_id, error=str(exc))
                continue
            self.store.set_meta(marker, "done")
        return errors

    # ------------------------------------------------------------------ reporting
    def sync_ledger_cash(self, *, max_fraction: Decimal = Decimal("0.05")) -> dict[str, object] | None:
        """Adopt the broker's cash into the ledger for brokers whose cash moves without fills.

        Opt-in per broker (``ledger_cash_sync = True``; IBKR paper): an INR-base account reported in USD
        (``fx_mode = convert_base``) revalues every day with USD/INR, and dividends, withholding and interest are
        booked by the broker, not by fills. Only when every position agrees *exactly* (so no fill is missing) and
        the difference is at most ``max_fraction`` of equity; larger differences stay for reconciliation to flag.
        Audited as a ``cash_sync`` ledger adjustment."""
        if not getattr(self.broker, "ledger_cash_sync", False) or not self.store.ledger_seeded():
            return None
        account = self.broker.get_account()
        diff = account.cash - self.store.ledger_cash()
        if abs(diff) < Decimal("0.01"):
            return None
        ledger = {p.instrument.symbol: Decimal(p.quantity) for p in self.store.ledger_positions() if p.quantity}
        broker = {p.instrument.symbol: Decimal(p.quantity) for p in account.positions if p.quantity}
        if ledger != broker:
            self._log("ledger_cash_sync_skipped", reason="positions differ", cash_difference=str(diff))
            return None
        if abs(diff) > abs(account.equity) * max_fraction:
            self._log("ledger_cash_sync_skipped", reason=f"difference above {max_fraction:%} of equity",
                      cash_difference=str(diff))
            return None
        fx = getattr(self.broker, "last_fx", None)
        detail: dict[str, object] = {"broker_cash": str(account.cash), "as_of": account.as_of.isoformat()}
        if fx is not None:
            detail["fx"] = (f"{getattr(fx, 'rate', '?')} from {getattr(fx, 'source', '?')} "
                            f"dated {getattr(fx, 'as_of', '?')}")
        result = self.store.apply_cash_adjustment(
            f"cash_sync:{account.as_of.isoformat()}:{diff}", diff, detail=detail,
            reason="broker cash moved without fills (FX revaluation of non-USD base cash, dividends, interest)")
        if result is not None:
            self._log("ledger_cash_synced", None, adjustment=result)
        return result

    def reconcile(self) -> ReconciliationReport:
        account = self.broker.get_account()
        notes = []
        open_count = len(self.store.open_orders())
        if open_count:
            notes.append(f"{open_count} order(s) still open; positions may legitimately differ after fills")
        report = reconcile(account, self.store.ledger_positions(), self.store.ledger_cash(),
                           cash_tolerance=self.cash_tolerance, as_of=self._clock(), notes=notes)
        self.store.save_reconciliation(report.as_of, report.ok, report.to_dict())
        self._log("reconciliation", ok=report.ok, report=report.to_dict())
        return report

    def end_of_day_statement(self, session_date: date, *, tz: tzinfo = UTC,
                             marks: Mapping[str, Decimal] | None = None,
                             skipped_targets: Sequence[Mapping[str, object]] = ()) -> EodStatement:
        report = self.reconcile()
        statement = build_statement(self.store, session_date, tz=tz, marks=marks or {},
                                    reconciliation=report, mode=self.broker.mode,
                                    generated_at=self._clock(), skipped_targets=skipped_targets)
        self._log("eod_statement", session_date=session_date, summary=statement.summary())
        return statement
