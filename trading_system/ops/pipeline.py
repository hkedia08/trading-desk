"""Pipeline runner and the default daily steps.

Default order: data_refresh -> quality_gate -> strategy_targets -> order_planning
-> risk -> execute (OMS) -> reconcile -> report. Steps are plain callables
``(RunContext) -> dict | None`` so any step can be replaced or extended.
"""

from __future__ import annotations

import dataclasses
import logging
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from trading_system.core.models import Market, Order, TargetWeight, TradingMode

from .components import Components
from .killswitch import FileKillSwitch, Heartbeat
from .logging_setup import log_context
from .notify import AlertManager
from .state import BLOCKED, FAILED, SUCCEEDED, StateStore

log = logging.getLogger("trading_system.ops.pipeline")


class PipelineError(Exception):
    """Base class for controlled pipeline aborts."""

    status = FAILED


class DataQualityError(PipelineError):
    status = BLOCKED


class ReconcileBreakError(PipelineError):
    status = FAILED


class MissingComponentError(PipelineError):
    status = FAILED


class LockLostError(PipelineError):
    """This run no longer owns its lock (taken over as stale); it must stop immediately."""

    status = FAILED


@dataclass
class RunContext:
    run_id: str
    kind: str
    market: Market
    session_date: date
    mode: TradingMode
    components: Components
    store: StateStore
    alerts: AlertManager
    kill_switch: FileKillSwitch
    heartbeat: Heartbeat | None = None
    dry_run: bool = False
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    artifacts: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    trading_halted: bool = False
    halt_reason: str | None = None

    def require(self, name: str, value: Any) -> Any:
        if value is None:
            raise MissingComponentError(f"component '{name}' is required for this step but was not provided")
        return value

    def check_kill_switch(self) -> bool:
        """True if trading must not proceed (file switch or risk engine switch). Reflects the current state."""
        self.trading_halted, self.halt_reason = False, None
        st = self.kill_switch.state()
        if st.active:
            self.trading_halted, self.halt_reason = True, st.reason or "kill switch file active"
            return True
        risk = self.components.risk_engine
        if risk is not None:
            try:
                if risk.kill_switch_active():
                    self.trading_halted, self.halt_reason = True, "risk engine kill switch active"
                    return True
            except Exception as exc:  # fail safe
                self.trading_halted, self.halt_reason = True, f"risk kill switch check failed: {exc}"
                return True
        return False


StepFn = Callable[[RunContext], Mapping[str, Any] | None]


@dataclass(frozen=True)
class Step:
    name: str
    func: StepFn
    critical: bool = True
    always_run: bool = False


@dataclass(frozen=True)
class StepResult:
    name: str
    status: str
    output: Mapping[str, Any]
    error: str | None = None


@dataclass(frozen=True)
class PipelineResult:
    status: str
    steps: tuple[StepResult, ...]
    failed_step: str | None = None
    error: BaseException | None = None


class Pipeline:
    def __init__(self, steps: Sequence[Step]) -> None:
        names = [s.name for s in steps]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate step names: {names}")
        self.steps = list(steps)

    def run(self, ctx: RunContext) -> PipelineResult:
        results: list[StepResult] = []
        status, failed_step = SUCCEEDED, None
        error: BaseException | None = None
        for seq, step in enumerate(self.steps):
            if isinstance(error, LockLostError):
                break
            if failed_step is not None and not step.always_run:
                results.append(StepResult(step.name, "not_run", {}))
                ctx.store.record_step(ctx.run_id, seq, step.name, "not_run", ctx.clock(), None)
                continue
            started = ctx.clock()
            with log_context(step=step.name):
                if not ctx.store.heartbeat(ctx.run_id):
                    failed_step, error, status = step.name, LockLostError("run lock lost (taken over)"), FAILED
                    log.error("run lock lost before step; aborting without further side effects")
                    ctx.alerts.failure(market=ctx.market.value, run_id=ctx.run_id, step=step.name, error=error,
                                       session_date=ctx.session_date)
                    break
                if ctx.heartbeat is not None:
                    ctx.heartbeat.beat("running", run_id=ctx.run_id, market=ctx.market.value, step=step.name)
                log.info("step started")
                try:
                    output = dict(step.func(ctx) or {})
                    step_status = "skipped" if output.get("skipped") else "succeeded"
                    results.append(StepResult(step.name, step_status, output))
                    ctx.store.record_step(ctx.run_id, seq, step.name, step_status, started, ctx.clock(),
                                          output=output)
                    log.info("step %s", step_status, extra={"output": output})
                except Exception as exc:
                    tb = traceback.format_exc()
                    results.append(StepResult(step.name, "failed", {}, f"{type(exc).__name__}: {exc}"))
                    ctx.store.record_step(ctx.run_id, seq, step.name, "failed", started, ctx.clock(),
                                          error=tb[-4000:])
                    log.exception("step failed")
                    if step.critical and failed_step is None:
                        failed_step, error = step.name, exc
                        status = exc.status if isinstance(exc, PipelineError) else FAILED
                        if not isinstance(exc, DataQualityError):
                            ctx.alerts.failure(market=ctx.market.value, run_id=ctx.run_id, step=step.name,
                                               error=exc, session_date=ctx.session_date)
                    elif not step.critical:
                        ctx.alerts.failure(market=ctx.market.value, run_id=ctx.run_id,
                                           step=f"{step.name} (non-critical)", error=exc,
                                           session_date=ctx.session_date)
        return PipelineResult(status, tuple(results), failed_step, error)


# --------------------------------------------------------------------------- default steps


def step_data_refresh(ctx: RunContext) -> dict[str, Any]:
    refresher = ctx.components.data_refresher
    if refresher is None:
        return {"skipped": "no data_refresher configured"}
    out = dict(refresher.refresh(ctx.market, ctx.session_date) or {})
    ctx.artifacts["data_refresh"] = out
    return out


def step_quality_gate(ctx: RunContext) -> dict[str, Any]:
    gate = ctx.components.quality_gate
    if gate is None:
        if ctx.components.strategies:
            raise MissingComponentError("quality_gate is required whenever strategies are configured")
        return {"skipped": "no quality_gate and no strategies"}
    result = gate.evaluate(ctx.market, ctx.session_date)
    ctx.alerts.data_quality(market=ctx.market.value, run_id=ctx.run_id, passed=result.passed,
                            issues=result.issues, details=result.details)
    ctx.summary["data_quality"] = "passed" if result.passed else "FAILED"
    if not result.passed:
        raise DataQualityError("; ".join(result.issues) or "data quality gate failed")
    return {"passed": True, "issues": list(result.issues)}


def step_settle(ctx: RunContext) -> dict[str, Any]:
    settler = ctx.components.settler
    if settler is None:
        return {"skipped": "no settler configured"}
    out = dict(settler.settle(ctx.market, ctx.session_date) or {})
    ctx.artifacts["settle"] = out
    for key in ("fills", "expired", "cancelled"):
        if key in out:
            ctx.summary[f"settled_{key}"] = out[key]
    return out


def step_enforce_kill_switch(ctx: RunContext) -> dict[str, Any]:
    """While the kill switch is active, cancel every open order (runs even after failures)."""
    enforcer = ctx.components.kill_switch_enforcer
    if enforcer is None:
        return {"skipped": "no kill_switch_enforcer configured"}
    if not ctx.check_kill_switch():
        return {"skipped": "kill switch not active"}
    out = dict(enforcer.enforce_kill_switch() or {})
    ctx.summary["kill_switch_cancelled"] = out.get("cancelled", 0)
    return out


def step_strategy_targets(ctx: RunContext) -> dict[str, Any]:
    if not ctx.components.strategies:
        ctx.artifacts["targets"] = []
        return {"skipped": "no strategies"}
    provider = ctx.require("data_provider", ctx.components.data_provider)
    targets: list[TargetWeight] = []
    per_strategy: dict[str, int] = {}
    for strategy in ctx.components.strategies:
        tws = list(strategy.target_weights(ctx.session_date, provider))
        for tw in tws:
            if tw.instrument.market is not ctx.market:
                raise PipelineError(f"strategy {strategy.strategy_id} produced {tw.instrument.symbol} "
                                    f"for market {tw.instrument.market.value} in a {ctx.market.value} run")
        targets.extend(tws)
        per_strategy[strategy.strategy_id] = len(tws)
    gross = sum((abs(t.weight) for t in targets), Decimal(0))
    ctx.artifacts["targets"] = targets
    ctx.summary["targets"] = len(targets)
    return {"targets": len(targets), "per_strategy": per_strategy, "gross_weight": str(gross)}


def step_order_planning(ctx: RunContext) -> dict[str, Any]:
    targets: list[TargetWeight] = ctx.artifacts.get("targets", [])
    if not targets:
        ctx.artifacts["orders"] = []
        return {"skipped": "no targets"}
    planner = ctx.require("order_planner", ctx.components.order_planner)
    broker = ctx.require("broker", ctx.components.broker)
    price_source = ctx.require("price_source", ctx.components.resolved_price_source())
    account = broker.get_account()
    instruments = list({t.instrument.symbol: t.instrument for t in targets}.values())
    held = [p.instrument for p in account.positions if p.instrument.market is ctx.market]
    instruments += [i for i in held if i.symbol not in {x.symbol for x in instruments}]
    prices = price_source.prices(ctx.market, ctx.session_date, instruments)
    orders = list(planner.plan(targets, account, prices, as_of=ctx.clock(), mode=ctx.mode))
    wrong_mode = [o.client_order_id for o in orders if o.mode is not ctx.mode]
    if wrong_mode:
        raise PipelineError(f"planner produced orders for a different mode: {wrong_mode}")
    ctx.artifacts.update(account=account, prices=prices, orders=orders)
    ctx.summary["orders_planned"] = len(orders)
    details = dict(getattr(planner, "last", None) or {})
    if details.get("skipped"):
        ctx.summary["targets_skipped"] = len(details["skipped"])
    return {"orders": len(orders), "equity": str(account.equity), "cash": str(account.cash), **details}


def step_risk(ctx: RunContext) -> dict[str, Any]:
    orders: list[Order] = ctx.artifacts.get("orders", [])
    ctx.check_kill_switch()
    if not orders:
        ctx.artifacts["approved"] = []
        return {"skipped": "no orders", "trading_halted": ctx.trading_halted}
    risk = ctx.require("risk_engine", ctx.components.risk_engine)
    if ctx.trading_halted:
        # Do not even ask the risk engine (it would reject everything): withhold, alert, keep retryable.
        ctx.alerts.kill_switch_blocked(market=ctx.market.value, run_id=ctx.run_id, reason=ctx.halt_reason)
        ctx.artifacts.update(approved=[], withheld_orders=len(orders))
        ctx.summary.update(orders_approved=0, orders_rejected=0, orders_sent=0, orders_withheld=len(orders))
        return {"skipped": f"kill switch: {ctx.halt_reason}", "blocked_orders": len(orders),
                "trading_halted": True}
    account, prices = ctx.artifacts["account"], ctx.artifacts["prices"]
    approved: list[Order] = []
    rejected: list[dict[str, Any]] = []
    for order in orders:
        decision = risk.check(order, account, prices)
        if not decision.approved:
            rejected.append({"client_order_id": order.client_order_id, "symbol": order.instrument.symbol,
                             "side": order.side.value, "quantity": order.quantity,
                             "reasons": list(decision.reasons)})
            continue
        qty = decision.adjusted_quantity
        if qty is not None and qty != order.quantity:
            if qty <= 0:
                rejected.append({"client_order_id": order.client_order_id, "symbol": order.instrument.symbol,
                                 "reasons": [*decision.reasons, "adjusted to zero"]})
                continue
            order = dataclasses.replace(order, quantity=qty)
        approved.append(order)
    if rejected:
        ctx.alerts.risk_breach(market=ctx.market.value, run_id=ctx.run_id,
                               message=f"{len(rejected)} of {len(orders)} orders rejected by risk",
                               details={"rejected": rejected})
    ctx.artifacts["approved"] = approved
    ctx.summary.update(orders_approved=len(approved), orders_rejected=len(rejected))
    return {"approved": len(approved), "rejected": len(rejected), "trading_halted": ctx.trading_halted}


def release_unsent_approvals(ctx: RunContext, orders: Sequence[Order], reason: str) -> int:
    """Withdraw risk approvals for orders that were never sent (kill switch, dry run, lost lock).

    The risk engine records every approval (reservations, daily counts, duplicate ids). Without this,
    a withheld order's deterministic id could never be approved again and its reservation would
    eventually block all trading as a stale open order. Best effort: failures are logged.
    """
    withdraw = getattr(ctx.components.risk_engine, "withdraw_approval", None)
    if withdraw is None:
        return 0
    released = 0
    for order in orders:
        try:
            released += bool(withdraw(order.client_order_id, reason))
        except Exception:
            log.exception("could not withdraw risk approval for %s", order.client_order_id)
    return released


def step_execute(ctx: RunContext) -> dict[str, Any]:
    approved: list[Order] = ctx.artifacts.get("approved", [])
    if not approved:
        ctx.summary.setdefault("orders_sent", 0)
        return {"skipped": "no approved orders"}
    if ctx.check_kill_switch():  # just-in-time re-check
        ctx.alerts.kill_switch_blocked(market=ctx.market.value, run_id=ctx.run_id, reason=ctx.halt_reason)
        ctx.artifacts["withheld_orders"] = len(approved)
        ctx.summary.update(orders_sent=0, orders_withheld=len(approved))
        released = release_unsent_approvals(ctx, approved, f"withheld by kill switch: {ctx.halt_reason}")
        return {"skipped": f"kill switch: {ctx.halt_reason}", "blocked_orders": len(approved),
                "approvals_released": released}
    if ctx.dry_run or ctx.mode is TradingMode.BACKTEST:
        ctx.summary["orders_sent"] = 0
        released = release_unsent_approvals(ctx, approved, "dry run" if ctx.dry_run else "backtest mode")
        return {"skipped": "dry run" if ctx.dry_run else "backtest mode", "would_send": len(approved),
                "approvals_released": released}
    executor = ctx.require("executor", ctx.components.resolved_executor())
    # Durable marker *before* sending: any later failure must not lead to an automatic resend.
    if not ctx.store.mark_orders_submitted(ctx.run_id):
        release_unsent_approvals(ctx, approved, "run lock lost before submission")
        raise LockLostError("run lock lost before order submission; nothing sent")
    ctx.summary["orders_submitted"] = True
    reports = executor.execute(approved)
    failed = [r for r in reports if not r.accepted]
    if failed:
        ctx.store.record_event("oms", "WARNING", f"{len(failed)} orders not accepted by broker",
                               market=ctx.market.value, run_id=ctx.run_id,
                               details={"failed": [dataclasses.asdict(r) for r in failed]})
    ctx.artifacts["execution_reports"] = reports
    ctx.summary.update(orders_sent=len(reports) - len(failed), orders_failed=len(failed))
    return {"sent": len(reports) - len(failed), "failed": len(failed)}


def step_reconcile(ctx: RunContext) -> dict[str, Any]:
    reconciler = ctx.components.reconciler
    if reconciler is None:
        return {"skipped": "no reconciler configured"}
    result = reconciler.reconcile(ctx.market, ctx.session_date)
    if result.account is not None:
        ctx.artifacts["account"] = result.account
    if result.prices:
        ctx.artifacts["prices"] = dict(result.prices)
    ctx.summary["reconcile"] = "ok" if result.ok else f"{len(result.breaks)} breaks"
    if not result.ok:
        ctx.alerts.reconcile_break(market=ctx.market.value, run_id=ctx.run_id, breaks=result.breaks)
        if ctx.artifacts.get("abort_on_reconcile_break", True):
            raise ReconcileBreakError("; ".join(result.breaks) or "reconciliation failed")
    return {"ok": result.ok, "breaks": list(result.breaks)}


def step_report(ctx: RunContext) -> dict[str, Any]:
    account = ctx.artifacts.get("account")
    if account is None and ctx.components.broker is not None:
        try:
            account = ctx.components.broker.get_account()
        except Exception as exc:
            log.warning("could not fetch account for report: %s", exc)
    out: dict[str, Any] = {}
    market = ctx.market.value
    if account is not None:
        prices: Mapping[str, Decimal] = ctx.artifacts.get("prices", {})
        ctx.store.record_equity(market, f"portfolio:{ctx.mode.value.lower()}", ctx.session_date,
                                float(account.equity))
        rows = []
        for p in account.positions:
            if p.instrument.market is not ctx.market:
                continue
            last = prices.get(p.instrument.symbol)
            rows.append({"symbol": p.instrument.symbol, "quantity": p.quantity, "avg_cost": p.avg_cost,
                         "last_price": last, "market_value": (last * p.quantity) if last is not None else None,
                         "currency": p.instrument.currency})
        ctx.store.record_positions(market, ctx.session_date, rows)
        ctx.summary.update(equity=str(account.equity), cash=str(account.cash), positions=len(rows))
        out.update(equity=str(account.equity), positions=len(rows))
    bench = ctx.components.benchmark_source
    if bench is not None:
        for symbol, value in dict(bench.benchmark_values(ctx.market, ctx.session_date)).items():
            ctx.store.record_equity(market, f"benchmark:{symbol}", ctx.session_date, float(value))
            out.setdefault("benchmarks", []).append(symbol)
    if not out:
        return {"skipped": "nothing to report"}
    return out


def default_steps() -> list[Step]:
    return [
        Step("data_refresh", step_data_refresh),
        Step("quality_gate", step_quality_gate),
        Step("settle", step_settle),
        Step("strategy_targets", step_strategy_targets),
        Step("order_planning", step_order_planning),
        Step("risk", step_risk),
        Step("execute", step_execute),
        Step("reconcile", step_reconcile),
        Step("enforce_kill_switch", step_enforce_kill_switch, critical=False, always_run=True),
        Step("report", step_report, critical=False, always_run=True),
    ]


def reconcile_steps() -> list[Step]:
    return [Step("reconcile", step_reconcile), Step("report", step_report, critical=False, always_run=True)]


def report_steps() -> list[Step]:
    return [Step("report", step_report)]
