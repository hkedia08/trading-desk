"""Execution-side pipeline components built on the OMS: planner, executor, settler, reconciler."""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import prod
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    RiskDecision,
    Side,
    TargetWeight,
    TradingMode,
)
from trading_system.data.corporate_actions import SPLIT
from trading_system.data.frames import (
    BASIS_OFFICIAL_ADJUSTED,
    BASIS_PROVIDER_ADJUSTED,
    BASIS_TOTAL_RETURN,
    BASIS_TOTAL_RETURN_NO_EVENTS,
    BASIS_UNADJUSTED,
)
from trading_system.oms import OrderManager, PlannerConfig, plan_rebalance
from trading_system.oms.statement import plan_date_of
from trading_system.ops.components import ExecutionReport, ReconcileResult

from .completion import is_completion
from .corporate_actions import describe_frozen, frame_actions

log = logging.getLogger("trading_system.app.execution")
OPEN = frozenset({OrderStatus.NEW, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED})
SETTLED_META = "paper_settled_through"
MAX_CATCHUP_SESSIONS = 5  # replay at most a week of missed paper sessions; older orders are cancelled
# Bar bases whose past sessions are as traded when requested with that session as ``end`` vs. histories that a
# provider back-adjusts for every split known at fetch time (see trading_system.data.frames).
AS_TRADED_BASES = frozenset({BASIS_OFFICIAL_ADJUSTED, BASIS_UNADJUSTED})
SPLIT_ADJUSTED_BASES = frozenset({BASIS_TOTAL_RETURN, BASIS_PROVIDER_ADJUSTED, BASIS_TOTAL_RETURN_NO_EVENTS})


def _later_splits(frame: Any, day: date, latest: date) -> dict[date, float] | None:
    """Split ratios with ex-date in ``(day, latest]`` attached to ``frame``; ``None`` if its events are unknown."""
    if "corporate_actions" not in getattr(frame, "attrs", {}):
        return None
    actions = frame_actions(frame)
    if actions is None:
        return None
    return {a.ex_date: float(a.value) for a in actions
            if a.kind == SPLIT and day < a.ex_date <= latest and a.value > 0}


class PlanningError(RuntimeError):
    """Planning refused (fail closed)."""


class OmsPlanner:
    """``ops`` OrderPlanner: target weights -> deterministic MOO orders via the OMS planner.

    * One combined strategy per market (the sleeve allocator), so one plan per session.
    * Orders already known to the OMS (same deterministic ``client_order_id``) are not planned again:
      an idempotent re-run of a session sends nothing new.
    * Fails closed if open orders exist that are not part of this plan (e.g. a re-run after data
      changed): a second, different plan on top of pending orders could double-trade.
    """

    def __init__(self, oms: OrderManager, config: PlannerConfig, *, order_type: OrderType = OrderType.MOO,
                 frozen: Callable[[], Mapping[str, str]] | None = None) -> None:
        self.oms, self.config, self.order_type = oms, config, order_type
        self._frozen = frozen
        self.last: dict[str, Any] = {}

    def plan(self, targets: Sequence[TargetWeight], account: AccountSnapshot, prices: Mapping[str, Decimal],
             *, as_of: datetime, mode: TradingMode) -> list[Order]:
        if mode is not self.oms.broker.mode:
            raise PlanningError(f"run mode {mode.value} != broker mode {self.oms.broker.mode.value}")
        frozen = dict(self._frozen()) if self._frozen is not None else {}
        kwargs: dict[str, Any] = {}
        if frozen:
            # Frozen holdings (stale/delisted) are never traded: no target, no price for the planner
            # (so it neither buys nor liquidates them); their value stays in equity at the last mark.
            if targets:
                kwargs = {"strategy_id": targets[0].strategy_id, "as_of": targets[0].as_of}
            targets = [t for t in targets if t.instrument.symbol not in frozen]
            prices = {s: p for s, p in prices.items() if s not in frozen}
        completion = is_completion(targets)
        # Completion targets (see trading_system.app.completion) only finish buying what the latest
        # rebalance skipped: never liquidate or sell anything else.
        config = replace(self.config, liquidate_unlisted=False) if completion else self.config
        plan = plan_rebalance(targets, account, prices, config=config, **kwargs)
        orders = [o for o in self.oms.orders_from_plan(plan, order_type=self.order_type)
                  if o.instrument.symbol not in frozen and not (completion and o.side is not Side.BUY)]
        planned = {o.client_order_id for o in orders}
        stray = [r.client_order_id for r in self.oms.store.orders(OPEN) if r.client_order_id not in planned]
        if stray:
            raise PlanningError(f"{len(stray)} open order(s) from an earlier plan are unresolved ({stray[:3]}...); "
                                "reconcile before planning a new rebalance")
        fresh = [o for o in orders if self.oms.store.get(o.client_order_id) is None]
        known = sorted(planned - {o.client_order_id for o in fresh})
        key = plan.as_of.isoformat()
        previous_hash = self.oms.store.get_run(plan.strategy_id, key)
        if previous_hash is None:
            self.oms.store.save_run(plan.strategy_id, key, plan.plan_hash)
        # An identical retried plan (same persisted hash) whose earlier attempt stopped before sending: its
        # still-NEW orders are candidates for resumption. A fresh or changed plan has none.
        stranded = [] if previous_hash != plan.plan_hash else [
            cid for cid in known if (r := self.oms.store.get(cid)) is not None and r.status is OrderStatus.NEW]
        skipped = [(s.symbol, s.reason) for s in plan.skipped if s.symbol not in frozen]
        skipped += [(s, f"frozen holding, not traded: {r}") for s, r in sorted(frozen.items())]
        self.oms.audit.append("rebalance_planned", strategy_id=plan.strategy_id, as_of=key,
                              plan_hash=plan.plan_hash, mode=mode.value,
                              intents=[(i.instrument.symbol, i.side.value, i.quantity, i.reason) for i in plan.intents],
                              skipped=skipped, already_known=known)
        self.last = {"intents": len(plan.intents), "new_orders": len(fresh), "already_known": len(known),
                     "completion": completion, "stranded_approved": stranded,
                     "skipped": skipped, "estimated_cash_after": str(plan.estimated_cash_after)}
        if frozen:
            self.last["frozen"] = sorted(frozen)
        return fresh


class OmsExecutor:
    """``ops`` OrderExecutor: sends pipeline-approved orders through the OMS.

    The ops ``risk`` step already ran ``RiskEngine.check`` on exactly these orders (and the engine
    recorded the approvals), so they are passed as pre-approved; the OMS still re-checks the kill
    switch before every send, rate-limits, persists and audits. Also resumes NEW orders left by an
    interrupted earlier attempt (same id => broker-side idempotent).
    """

    def __init__(self, oms: OrderManager, prices: Callable[[], Mapping[str, Decimal]]) -> None:
        self.oms, self._prices = oms, prices

    def execute(self, orders: Sequence[Order]) -> list[ExecutionReport]:
        prices = dict(self._prices())
        reports: list[ExecutionReport] = []
        limits = getattr(getattr(self.oms.risk, "config", None), "limits", None)
        credit = bool(getattr(limits, "credit_pending_sells", False))
        sell_failed = False
        # Sells first (the planner already orders them so): with ``credit_pending_sells`` a buy may be funded
        # by them, so a sell the broker did not accept makes every later buy go through a fresh risk check.
        for order in sorted(orders, key=lambda o: o.side is not Side.SELL):
            if credit and sell_failed and order.side is Side.BUY:
                reports.append(self._recheck_buy(order, prices))
                continue
            try:
                record = self.oms.submit(order, prices,
                                         pre_approved=RiskDecision(True, order, ("approved by pipeline risk step",)))
            except Exception as exc:
                if self.oms.store.get(order.client_order_id) is None:
                    # Never recorded by the OMS, so never sent: release the risk approval.
                    withdraw = getattr(self.oms.risk, "withdraw_approval", None)
                    if withdraw is not None:
                        with contextlib.suppress(Exception):
                            withdraw(order.client_order_id, f"OMS submit failed before send: {exc}")
                reports.append(ExecutionReport(order.client_order_id, False, None, f"{type(exc).__name__}: {exc}"))
                sell_failed |= self._sell_not_accepted(order)
                continue
            accepted = record.status in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED)
            reports.append(ExecutionReport(order.client_order_id, accepted, record.broker_order_id,
                                           record.last_error or record.status.value))
            if not accepted:
                sell_failed |= self._sell_not_accepted(order)
        for record in self.oms.resume_pending(prices):
            log.info("resumed pending order %s -> %s", record.client_order_id, record.status.value)
        self.oms.forward_to_risk()
        return reports

    def stranded_approved(self, ids: Sequence[str], *, market: Market, session_date: date,
                          mode: TradingMode) -> list[str]:
        """Of ``ids`` (an identical retried plan's still-NEW orders), those safe to finish here: paper mode on the
        paper simulator only, this market and session, risk-approved, and provably never sent (no recorded
        attempt; an uncertain earlier send stays with the OMS probing path and is never resent)."""
        broker = self.oms.broker
        if mode is not TradingMode.PAPER or not isinstance(broker, PaperBroker) or broker.mode is not TradingMode.PAPER:
            return []
        eligible = []
        for cid in dict.fromkeys(ids):
            record = self.oms.store.get(cid)
            if (record is None or record.status is not OrderStatus.NEW or record.attempts or not record.reasons
                    or record.order.mode is not TradingMode.PAPER or record.order.instrument.market is not market
                    or plan_date_of(cid) != session_date):
                continue
            eligible.append(cid)
        return eligible

    def resume_stranded(self, ids: Sequence[str], *, market: Market, session_date: date,
                        mode: TradingMode) -> list[ExecutionReport]:
        """Send exactly the eligible :meth:`stranded_approved` orders, once, under their own client_order_id."""
        eligible = self.stranded_approved(ids, market=market, session_date=session_date, mode=mode)
        if not eligible:
            return []
        reports: list[ExecutionReport] = []
        for record in self.oms.resume_approved_unsent(dict(self._prices()), eligible):
            log.info("resumed stranded order %s -> %s", record.client_order_id, record.status.value)
            accepted = record.status in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED)
            reports.append(ExecutionReport(record.client_order_id, accepted, record.broker_order_id,
                                           record.last_error or record.status.value))
        self.oms.forward_to_risk()
        return reports

    def _sell_not_accepted(self, order: Order) -> bool:
        if order.side is not Side.SELL:
            return False
        revoke = getattr(self.oms.risk, "revoke_sell_credit", None)
        if revoke is not None:
            revoke(order.client_order_id)
        return True

    def _recheck_buy(self, order: Order, prices: Mapping[str, Decimal]) -> ExecutionReport:
        """A same-open sell was not accepted: re-check this (never sent) buy against the current account
        without that sell's proceeds, so it is trimmed or rejected rather than left unfunded."""
        cid = order.client_order_id
        self.oms.forward_to_risk()  # close rejected sells in the risk engine
        withdraw = getattr(self.oms.risk, "withdraw_approval", None)
        if self.oms.store.get(cid) is not None or withdraw is None or not withdraw(
                cid, "re-check: a same-open sell that may fund it was not accepted by the broker"):
            return ExecutionReport(cid, False, None, "not sent: a funding sell failed and the buy could not be "
                                                     "re-checked")
        try:
            record = self.oms.submit(order, prices)
        except Exception as exc:
            return ExecutionReport(cid, False, None, f"{type(exc).__name__}: {exc}")
        accepted = record.status in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED)
        return ExecutionReport(cid, accepted, record.broker_order_id,
                               f"re-checked after a failed sell: {record.last_error or record.status.value}")


def risk_day(now: datetime, timezone: str, boundary_hour: int, boundary_minute: int) -> date:
    local = now.astimezone(ZoneInfo(timezone))
    return (local - timedelta(hours=boundary_hour, minutes=boundary_minute)).date()


class Settler:
    """Bring broker, OMS ledger and risk state up to ``session_date`` (ops ``settle`` step).

    1. Pin the risk engine's start-of-day equity with the broker's prior-close equity (once per risk day).
    2. If the kill switch is active, cancel every open order first (as if it was engaged before the open).
    3. Holdings maintenance (``CorporateActionProcessor``): paper - migrate renamed symbols and apply
       splits/bonuses and cash dividends with ex-date on/before ``session_date`` (before the open, so
       a sale at the ex-date open still collects the dividend); real brokers - report only.
    4. Paper only: replay every session since the last settled one (bounded catch-up, e.g. after the
       machine slept) in order: simulate the open with real bars (MOO fill at the open + slippage +
       statutory costs), mark positions at the close and expire anything unfilled (MOO is a day order).
       Orders older than the catch-up horizon are cancelled as missed, never filled late. Replayed bars
       from split-adjusted histories are restored to as-traded prices (``_replay_factor``); orders whose
       replay price cannot be verified are cancelled instead of filled at a wrong price.
    5. ``oms.sync()``: book fills into the OMS ledger and forward fills/closures to the risk engine.
       Observe the final paper close in portfolio risk only when all held positions have a close.
    """

    def __init__(self, oms: OrderManager, risk: Any, provider: Any, *, market: Market, account_id: str,
                 session_open: Callable[[date], datetime], previous_session: Callable[[date], date],
                 clock: Callable[[], datetime], holdings: Any | None = None) -> None:
        self.oms, self.risk, self.provider = oms, risk, provider
        self.market, self.account_id = market, account_id
        self._session_open, self._previous_session, self._clock = session_open, previous_session, clock
        self.holdings = holdings

    def _pin_start_of_day(self, out: dict[str, Any]) -> None:
        cfg = self.risk.config.portfolio
        day = risk_day(self._clock(), cfg.timezone, cfg.day_boundary.hour, cfg.day_boundary.minute)
        acct = self.risk.state.account(self.account_id)
        if acct.sod_day == day and acct.sod_source == "pinned":
            out["start_of_day"] = {"day": str(day), "equity": str(acct.sod_equity), "pinned_earlier": True}
            return
        equity = self.oms.broker.get_account().equity
        self.risk.set_start_of_day_equity(self.account_id, equity, day)
        out["start_of_day"] = {"day": str(day), "equity": str(equity)}

    def _bars(self, symbols: set[str], session_date: date, latest: date | None = None,
              unverified: set[str] | None = None) -> dict[str, PriceBar]:
        """Bars of ``session_date`` per symbol, restored to as-traded prices when replaying a past session.

        ``latest``: the session being settled (catch-up replays earlier ones). Symbols whose replayed bar
        cannot be verified as as-traded are left out and added to ``unverified``.
        """
        bars: dict[str, PriceBar] = {}
        instruments: dict[str, Instrument] = {r.order.instrument.symbol: r.order.instrument
                                              for r in self.oms.store.orders(OPEN)}
        for pos in self.oms.broker.get_account().positions:
            instruments.setdefault(pos.instrument.symbol, pos.instrument)
        for symbol in sorted(symbols):
            inst = instruments.get(symbol)
            if inst is None:
                continue
            try:
                frame = self.provider.get_daily_bars(inst, session_date - timedelta(days=10), session_date)
            except Exception as exc:
                log.warning("no settlement bar for %s: %s", symbol, exc)
                continue
            if len(frame) == 0 or frame.index[-1].date() != session_date:
                continue
            factor = self._replay_factor(inst, frame, session_date, latest or session_date)
            if factor is None:
                if unverified is not None:
                    unverified.add(symbol)
                continue
            row = frame.iloc[-1]

            def dec(v: Any, scale: float = factor) -> Decimal | None:
                try:
                    f = float(v) * scale
                except (TypeError, ValueError):
                    return None
                return Decimal(str(round(f, 6))) if f == f and f > 0 else None

            open_ = dec(row["open"])
            if open_ is None:
                continue
            vol = row.get("volume")
            bars[symbol] = PriceBar(open_, dec(row["high"]), dec(row["low"]), dec(row["close"]),
                                    int(vol / factor) if vol == vol and vol is not None else None)
        return bars

    def _replay_factor(self, inst: Instrument, frame: Any, day: date, latest: date) -> float | None:
        """Multiplier from ``frame``'s prices of ``day`` to the prices actually traded that day.

        Yahoo/Tiingo/Nasdaq/Alpaca histories are back-adjusted for every split known when they were fetched,
        so replaying a missed session that precedes a split would fill at a fraction of the real price
        (and the split would then be applied on top). Official/raw bhavcopy bars of a past session are
        as-traded (adjusted only for actions up to their own end). ``None``: cannot be verified.
        """
        provenance = frame.attrs.get("provenance")
        if day >= latest or provenance is None:  # no provenance: test doubles serving as-traded bars
            return 1.0
        basis = provenance.get("basis")
        if basis in AS_TRADED_BASES:
            return 1.0
        own = _later_splits(frame, day, latest)
        try:
            ref = _later_splits(self.provider.get_daily_bars(inst, latest - timedelta(days=10), latest), day, latest)
        except Exception:
            log.debug("no reference split list for %s; using the bars' own events", inst.symbol, exc_info=True)
            ref = None
        if basis in SPLIT_ADJUSTED_BASES and own is not None:
            # The source's own event list (store-backed: every stored event) holds the splits it adjusted for.
            if ref is not None and not set(ref) <= set(own):
                return None
            return float(prod(own.values()))
        if own == {} and not ref:
            return 1.0
        if own is None and ref == {}:
            return 1.0
        return None

    def _maintain(self, day: date, out: dict[str, Any], latest: date | None = None) -> None:
        if self.holdings is None:
            return
        # Not caught: an unapplied split would show up as a fake loss (fail closed, retried next run); this
        # includes CorporateActionsUnknownError for a holding whose source has no corporate-action feed.
        maintained = dict(self.holdings.process(day, latest=latest))
        out["cancelled"] += len(maintained.get("cancelled", []))
        for key in ("renames", "actions", "reported"):
            if maintained.get(key):
                out.setdefault(f"corporate_{key}", []).extend(maintained[key])

    def _frozen(self) -> set[str]:
        guard = getattr(self.holdings, "guard", None)
        return set(guard.frozen()) if guard is not None else set()

    def _sessions_to_simulate(self, session_date: date) -> list[date]:
        """Sessions after the last settled one up to ``session_date`` (bounded catch-up)."""
        last = self.oms.store.meta(SETTLED_META)
        if last is None:
            return [session_date]
        last_day = date.fromisoformat(last)
        if last_day >= session_date:
            return []
        sessions = [s for s in self.provider.trading_calendar(self.market, last_day + timedelta(days=1),
                                                              session_date) if s <= session_date]
        if session_date not in sessions:
            sessions.append(session_date)
        return sorted(sessions)[-MAX_CATCHUP_SESSIONS:]

    def settle(self, market: Market, session_date: date) -> dict[str, Any]:
        out: dict[str, Any] = {"fills": 0, "expired": 0, "cancelled": 0}
        self.oms.initialize_ledger()
        self.oms.sync()  # adopt anything that happened at the broker since the last run
        self._pin_start_of_day(out)
        if self.risk.kill_switch_active():
            cancelled = self.oms.enforce_kill_switch()
            out["cancelled"] += len(cancelled)
            out["kill_switch"] = "active: open orders cancelled before the session"
        broker = self.oms.broker
        replay_errors: list[str] = []
        replay_unknown: list[str] = []
        if not isinstance(broker, PaperBroker):
            if self.holdings is not None:
                self._maintain(session_date, out)
        else:
            sessions = self._sessions_to_simulate(session_date)
            out["simulated_sessions"] = [s.isoformat() for s in sessions]
            if sessions:
                # Orders older than the catch-up horizon missed their open long ago: never backdated.
                horizon = self._session_open(self._previous_session(sessions[0]))
                for record in self.oms.store.orders(OPEN):
                    if record.order.created_at < horizon:
                        self.oms.cancel(record.client_order_id,
                                        f"missed its intended session (before {sessions[0]})")
                        out["cancelled"] += 1
            missing_all: set[str] = set()
            for day in sessions:
                # A real broker fills MOO orders at the open whether or not this machine was awake, so
                # sessions missed while asleep are replayed in order with their real bars.
                if self.holdings is not None:
                    self._maintain(day, out, session_date)
                open_at = self._session_open(day)
                symbols = {r.order.instrument.symbol for r in self.oms.store.orders(OPEN)}
                symbols |= {p.instrument.symbol for p in broker.get_account().positions}
                # A symbol frozen by an unknown corporate action keeps its last good mark: its bars may
                # reflect an unapplied split/merger, so it is neither revalued nor traded.
                frozen = self._frozen()
                symbols -= frozen
                unverified: set[str] = set()
                bars = self._bars(symbols, day, session_date, unverified)
                for symbol in sorted(unverified):
                    reason = (f"replay of the missed {day} session: {symbol}'s bars are adjusted for a later split "
                              "that cannot be verified, so the as-traded open is unknown; not filled")
                    for record in self.oms.store.orders(OPEN):
                        if record.order.instrument.symbol == symbol and record.order.created_at < open_at:
                            self.oms.cancel(record.client_order_id, reason)
                            out["cancelled"] += 1
                    log.warning("%s", reason)
                    out.setdefault("replay_unverified", []).append(f"{symbol}@{day.isoformat()}")
                missing_all |= {s for s in symbols if s not in bars and s not in unverified}
                out["fills"] += len(broker.process_session(open_at, bars))
                out["expired"] += len(broker.expire_open_orders(f"MOO not filled at the {day} open",
                                                                created_before=open_at))
                # Book this session's fills before the next session's corporate actions adjust both books,
                # so a fill replayed ahead of a split is split-adjusted in the OMS ledger too.
                day_sync = self.oms.sync()
                replay_errors.extend(day_sync.errors)
                replay_unknown.extend(f.client_order_id for f in day_sync.unknown_fills)
            if missing_all:
                out["missing_bars"] = sorted(missing_all)
            if sessions:
                self.oms.store.set_meta(SETTLED_META, session_date.isoformat())
        sync = self.oms.sync()
        errors = [*replay_errors, *sync.errors]
        unknown = [*replay_unknown, *(f.client_order_id for f in sync.unknown_fills)]
        if errors:
            out["sync_errors"] = errors
        if unknown:
            out["unknown_fills"] = unknown
        if isinstance(broker, PaperBroker) and sessions and not errors and not unknown:
            account = broker.get_account()
            frozen = self._frozen()
            missing_marks = {p.instrument.symbol for p in account.positions
                             if p.instrument.symbol not in frozen
                             and (p.instrument.symbol not in bars or bars[p.instrument.symbol].close is None)}
            if missing_marks:
                out["risk_observation_skipped"] = f"missing session close: {', '.join(sorted(missing_marks))}"
                log.warning("Risk observation skipped: %s", out["risk_observation_skipped"])
            else:
                self.risk.portfolio_status(account, broker.marks())
        guard = getattr(self.holdings, "guard", None)
        if guard is not None:
            frozen = describe_frozen(guard)
            if frozen:
                out["frozen"] = frozen
        return out


class KillSwitchEnforcer:
    def __init__(self, oms: OrderManager) -> None:
        self.oms = oms

    def enforce_kill_switch(self) -> dict[str, Any]:
        cancelled = self.oms.enforce_kill_switch()
        return {"cancelled": len(cancelled), "orders": [r.client_order_id for r in cancelled]}


class OmsReconciler:
    """Broker vs OMS ledger reconciliation plus the end-of-day statement (JSON + Markdown).

    ``skipped_targets`` (from the daily run) are persisted per session in the OMS store, so a later
    ``reconcile``/report run regenerates the same statement instead of dropping them.
    """

    def __init__(self, oms: OrderManager, prices: Callable[[date], Mapping[str, Decimal]], statement_dir: Path,
                 tz: ZoneInfo) -> None:
        self.oms, self._prices, self.statement_dir, self.tz = oms, prices, statement_dir, tz
        self.last_paths: tuple[Path, Path] | None = None

    def _skipped(self, session_date: date, given: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
        key = f"skipped_targets:{session_date.isoformat()}"
        if given is not None:
            rows = [dict(r) for r in given]
            self.oms.store.set_meta(key, json.dumps(rows, default=str, sort_keys=True))
            return rows
        raw = self.oms.store.meta(key)
        try:
            return list(json.loads(raw)) if raw else []
        except ValueError:
            return []

    def reconcile(self, market: Market, session_date: date, *,
                  skipped_targets: Sequence[Mapping[str, Any]] | None = None) -> ReconcileResult:
        self.oms.sync()
        marks = dict(self._prices(session_date))
        statement = self.oms.end_of_day_statement(session_date, tz=self.tz, marks=marks,
                                                  skipped_targets=self._skipped(session_date, skipped_targets))
        # The ledger's positions/cash are current, not as-of: once later sessions have booked fills,
        # rewriting this session's statement would stamp it with their holdings. Keep what was written.
        later = any(f.fill.filled_at.astimezone(self.tz).date() > session_date for f in self.oms.store.fills())
        self.last_paths = None if later else statement.write(self.statement_dir)
        report = statement.reconciliation
        breaks: list[str] = []
        if report is not None:
            if not report.cash_ok:
                breaks.append(f"cash: broker {report.broker_cash} vs ledger {report.ledger_cash} "
                              f"(tolerance {report.cash_tolerance})")
            breaks.extend(f"{d.symbol}: broker {d.broker_quantity} vs ledger {d.ledger_quantity}"
                          for d in report.position_discrepancies)
        account = self.oms.broker.get_account()
        return ReconcileResult(not breaks, tuple(breaks), account, marks, books_after_session=later)
