from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from trading_system.core.models import Instrument, Market, OrderStatus
from trading_system.ops.components import (
    BrokerExecutor,
    Components,
    DataProviderPriceSource,
    ExecutionReport,
)
from trading_system.ops.config import ConfigError, Settings
from trading_system.ops.notify import MemoryNotifier
from trading_system.ops.orchestrator import Orchestrator, Scheduler, load_factory
from trading_system.ops.pipeline import Pipeline, RunContext, Step
from trading_system.ops.state import BLOCKED, FAILED, SKIPPED, SUCCEEDED, StateStore
from trading_system.ops.testing import (
    BrokerReconciler,
    FakeQualityGate,
    FakeRiskEngine,
    PaperBroker,
    RecordingExecutor,
    StaticWeightsStrategy,
    demo_components,
)

from .conftest import Clock, make_components

SESSION = date(2026, 11, 6)


def titles(n: MemoryNotifier) -> list[str]:
    return [t for _, t, _ in n.messages]


# --------------------------------------------------------------------------- happy path


def test_daily_run_happy_path(make_orchestrator: Any, store: StateStore, notifier: MemoryNotifier) -> None:
    executor = RecordingExecutor()
    orch: Orchestrator = make_orchestrator(lambda s, m: make_components(m, executor=executor))
    out = orch.run_daily(Market.IN)
    assert out.status == SUCCEEDED and out.exit_code == 0 and out.session_date == SESSION
    assert len(executor.orders) == 3 and all(o.mode.value == "PAPER" for o in executor.orders)
    s = out.summary
    assert s["targets"] == 3 and s["orders_planned"] == 3 and s["orders_sent"] == 3 and s["data_quality"] == "passed"
    steps = store.steps(out.run_id)  # type: ignore[arg-type]
    assert [x["name"] for x in steps] == ["data_refresh", "quality_gate", "settle", "strategy_targets",
                                          "target_quality", "order_planning",
                                          "risk", "execute", "reconcile", "enforce_kill_switch", "report"]
    assert steps[0]["status"] == "skipped" and steps[-1]["status"] == "succeeded"
    assert "portfolio:paper" in store.equity_series("IN") and "benchmark:NIFTYBEES" in store.equity_series("IN")
    assert any("Daily summary" in t for t in titles(notifier))
    hb = orch.heartbeat.read()  # type: ignore[union-attr]
    assert hb is not None and hb["status"] == "idle" and hb["last_status"] == SUCCEEDED


def test_runs_are_idempotent_and_force_reruns(make_orchestrator: Any) -> None:
    orch = make_orchestrator()
    assert orch.run_daily(Market.IN).status == SUCCEEDED
    again = orch.run_daily(Market.IN)
    assert again.status == SKIPPED and "already_succeeded" in again.reason and again.run_id is None
    assert orch.run_daily(Market.IN, force=True).status == SUCCEEDED


def test_if_due(make_orchestrator: Any, clock: Clock) -> None:
    orch = make_orchestrator()
    clock.now = datetime(2026, 11, 6, 10, 0, tzinfo=UTC)  # 15:30 IST: Friday not due; Thursday window expired
    out = orch.run_daily(Market.IN, if_due=True)
    assert out.status == SKIPPED and "expired" in out.reason
    clock.now = datetime(2026, 11, 6, 13, 29, tzinfo=UTC)  # 18:59 IST: still not due
    assert orch.run_daily(Market.IN, if_due=True).status == SKIPPED
    clock.now = datetime(2026, 11, 6, 13, 35, tzinfo=UTC)  # 19:05 IST
    assert orch.run_daily(Market.IN, if_due=True).status == SUCCEEDED
    second = orch.run_daily(Market.IN, if_due=True)
    assert second.status == SKIPPED and "already completed" in second.reason


def test_explicit_holiday_date_is_skipped(make_orchestrator: Any, store: StateStore) -> None:
    out = make_orchestrator().run_daily(Market.IN, session_date=date(2026, 11, 7))
    assert out.status == SKIPPED and "not a trading day" in out.reason
    assert store.recent_runs()[0].status == SKIPPED


def test_components_calendar_holiday(make_orchestrator: Any) -> None:
    class Closed:
        def is_trading_day(self, market: Market, d: date) -> bool:
            return False

    out = make_orchestrator(lambda s, m: make_components(m, calendar=Closed())).run_daily(Market.IN)
    assert out.status == SKIPPED and "holiday" in out.reason


def test_factory_receives_session_date_when_supported(make_orchestrator: Any) -> None:
    seen: list[Any] = []

    def factory(settings: Settings, market: Market, session_date: date | None = None) -> Components:
        seen.append(session_date)
        return make_components(market)

    make_orchestrator(factory).run_daily(Market.US)
    assert seen == [date(2026, 11, 5)]  # US Friday session still open at 19:30 IST (its run: Sat 09:00 IST)


# --------------------------------------------------------------------------- safety gates


def test_data_quality_failure_blocks_trading(make_orchestrator: Any, notifier: MemoryNotifier,
                                             store: StateStore) -> None:
    executor = RecordingExecutor()
    orch = make_orchestrator(lambda s, m: make_components(
        m, quality_gate=FakeQualityGate(False, ["NIFTYBEES stale by 2 days"]), executor=executor))
    out = orch.run_daily(Market.IN)
    assert out.status == BLOCKED and out.exit_code == 2 and out.summary["failed_step"] == "quality_gate"
    assert executor.orders == []
    assert any("Data quality gate FAILED" in t for t in titles(notifier))
    assert not any("Run failed" in t for t in titles(notifier))  # DQ is its own alert, not a failure alert
    statuses = {s["name"]: s["status"] for s in store.steps(out.run_id)}
    assert statuses["execute"] == "not_run" and statuses["report"] == "succeeded"
    # Blocked runs do not hold the lock: a later attempt may retry.
    assert make_orchestrator().run_daily(Market.IN).status == SUCCEEDED


def test_strategies_without_quality_gate_fail(make_orchestrator: Any) -> None:
    out = make_orchestrator(lambda s, m: make_components(m, quality_gate=None)).run_daily(Market.IN)
    assert out.status == FAILED and "quality_gate is required" in out.reason


def test_orders_without_risk_engine_fail(make_orchestrator: Any) -> None:
    executor = RecordingExecutor()
    out = make_orchestrator(lambda s, m: make_components(m, risk_engine=None, executor=executor)).run_daily(Market.IN)
    assert out.status == FAILED and "risk_engine" in out.reason and executor.orders == []


def test_risk_rejections_and_adjustments(make_orchestrator: Any, notifier: MemoryNotifier,
                                         store: StateStore) -> None:
    executor = RecordingExecutor()
    risk = FakeRiskEngine(max_order_value=Decimal("100000"), reject_symbols=["GOLDBEES"])
    out = make_orchestrator(lambda s, m: make_components(m, risk_engine=risk, executor=executor)).run_daily(Market.IN)
    assert out.status == SUCCEEDED
    assert out.summary["orders_rejected"] == 1 and out.summary["orders_approved"] == 2
    assert {o.instrument.symbol for o in executor.orders} == {"NIFTYBEES", "BANKBEES"}
    assert all(o.quantity * 1 > 0 for o in executor.orders)
    assert any("Risk check breach" in t for t in titles(notifier))
    assert store.events(category="risk")[0].details["rejected"][0]["symbol"] == "GOLDBEES"


def test_risk_adjusted_to_zero_is_rejected(make_orchestrator: Any) -> None:
    executor = RecordingExecutor()
    risk = FakeRiskEngine(max_order_value=Decimal("1"))
    out = make_orchestrator(lambda s, m: make_components(m, risk_engine=risk, executor=executor)).run_daily(Market.IN)
    assert out.summary["orders_rejected"] == 3 and executor.orders == []


def test_kill_switch_file_blocks_orders(make_orchestrator: Any, kill_switch: Any, notifier: MemoryNotifier) -> None:
    executor = RecordingExecutor()
    kill_switch.engage("manual halt")
    orch = make_orchestrator(lambda s, m: make_components(m, executor=executor))
    out = orch.run_daily(Market.IN)
    assert out.status == BLOCKED and executor.orders == []
    assert out.summary["trading_halted"] is True and out.summary["halt_reason"] == "manual halt"
    assert any("Trading halted by kill switch" in t for t in titles(notifier))
    kill_switch.release("resume")
    assert orch.run_daily(Market.IN).status == SUCCEEDED and len(executor.orders) == 3


def test_risk_engine_kill_switch_and_failsafe(make_orchestrator: Any) -> None:
    executor = RecordingExecutor()
    out = make_orchestrator(lambda s, m: make_components(m, risk_engine=FakeRiskEngine(kill=True),
                                                         executor=executor)).run_daily(Market.IN)
    assert out.status == BLOCKED and executor.orders == []

    class BrokenRisk(FakeRiskEngine):
        def kill_switch_active(self) -> bool:
            raise RuntimeError("risk db down")

    out2 = make_orchestrator(lambda s, m: make_components(m, risk_engine=BrokenRisk(), executor=executor)
                             ).run_daily(Market.IN, force=True)
    assert out2.status == BLOCKED and "risk kill switch check failed" in out2.summary["halt_reason"]


def test_dry_run_sends_nothing(make_orchestrator: Any, store: StateStore) -> None:
    executor = RecordingExecutor()
    out = make_orchestrator(lambda s, m: make_components(m, executor=executor)).run_daily(Market.IN, dry_run=True)
    assert out.status == SUCCEEDED and out.summary["dry_run"] is True and executor.orders == []
    execute = next(s for s in store.steps(out.run_id) if s["name"] == "execute")
    assert execute["status"] == "skipped" and "dry run" in execute["output"]


def test_reconcile_break_fails_and_alerts(make_orchestrator: Any, notifier: MemoryNotifier, kill_switch: Any) -> None:
    def factory(s: Settings, m: Market) -> Components:
        c = make_components(m)
        c.reconciler = BrokerReconciler(c.broker, breaks=["SPY qty 10 vs broker 9"])  # type: ignore[arg-type]
        return c

    out = make_orchestrator(factory).run_daily(Market.IN)
    assert out.status == FAILED and out.summary["failed_step"] == "reconcile"
    assert any("Reconciliation breaks" in t for t in titles(notifier))
    assert any("Run failed at step 'reconcile'" in t for t in titles(notifier))
    # approved policy: a break latches the kill switch (reason recorded, alerted); release stays manual
    state = kill_switch.state()
    assert state.active and "reconciliation break IN" in (state.reason or "") and "SPY qty 10" in state.reason
    assert out.summary["kill_switch"] == "engaged by reconciliation break"
    assert any("Kill switch ENGAGED" in t for t in titles(notifier))
    # the next session is blocked until an operator releases it
    nxt = make_orchestrator(factory).run_daily(Market.IN, session_date=SESSION, force=True)
    assert nxt.summary.get("orders_sent", 0) == 0 and nxt.summary["kill_switch"] == "already engaged"


def test_broker_rejections_recorded(make_orchestrator: Any, store: StateStore) -> None:
    broker = PaperBroker(Market.IN, price_on=SESSION, fail_symbols={"GOLDBEES"})
    out = make_orchestrator(lambda s, m: make_components(m, broker=broker)).run_daily(Market.IN)
    assert out.status == SUCCEEDED and out.summary["orders_failed"] == 1 and out.summary["orders_sent"] == 2
    assert store.events(category="oms")[0].details["failed"][0]["message"].startswith("RuntimeError")


def test_strategy_wrong_market_and_factory_failure(make_orchestrator: Any, notifier: MemoryNotifier) -> None:
    us = Instrument("SPY", Market.US, "NYSE Arca", "USD")
    bad = make_orchestrator(lambda s, m: make_components(
        m, strategies=[StaticWeightsStrategy("x", {us: Decimal("0.5")})])).run_daily(Market.IN)
    assert bad.status == FAILED and "market US in a IN run" in bad.reason

    def broken(s: Settings, m: Market) -> Components:
        raise RuntimeError("broker login failed")

    out = make_orchestrator(broken).run_daily(Market.IN, force=True)
    assert out.status == FAILED and "broker login failed" in out.reason
    assert any("Run failed at step 'setup'" in t for t in titles(notifier))


def test_empty_components_succeed_with_skips(make_orchestrator: Any) -> None:
    out = make_orchestrator(lambda s, m: Components()).run_daily(Market.IN)
    assert out.status == SUCCEEDED


def test_non_critical_step_failure_continues(settings: Settings, store: StateStore, alerts: Any,
                                             kill_switch: Any, notifier: MemoryNotifier, clock: Clock) -> None:
    calls: list[str] = []

    def boom(ctx: RunContext) -> None:
        raise RuntimeError("chart failed")

    steps = [Step("optional", boom, critical=False), Step("main", lambda ctx: calls.append("main") or {"ok": 1})]
    orch = Orchestrator(settings, store=store, alerts=alerts, kill_switch=kill_switch,
                        components_factory=lambda s, m: Components(), clock=clock, steps_factory=lambda: steps)
    out = orch.run_daily(Market.IN)
    assert out.status == SUCCEEDED and calls == ["main"]
    assert any("optional (non-critical)" in t for t in titles(notifier))
    with pytest.raises(ValueError, match="duplicate"):
        Pipeline([Step("a", boom), Step("a", boom)])


def test_reconcile_and_report_commands(make_orchestrator: Any, store: StateStore) -> None:
    orch = make_orchestrator()
    rec = orch.reconcile(Market.IN)
    assert rec.status == SUCCEEDED and rec.kind == "reconcile"
    assert orch.reconcile(Market.IN).status == SUCCEEDED  # reconcile can always re-run
    rep = orch.report(Market.US)
    assert rep.status == SUCCEEDED and store.equity_series("US")
    with pytest.raises(ConfigError, match="not enabled"):
        Orchestrator(orch.settings.__class__(**{**orch.settings.__dict__, "markets": (Market.IN,),
                                                "schedules": {Market.IN: orch.settings.schedules[Market.IN]}}),
                     store=store, alerts=orch.alerts, kill_switch=orch.kill_switch,
                     components_factory=lambda s, m: Components()).run_daily(Market.US)


def test_concurrent_trigger_is_ignored(make_orchestrator: Any, store: StateStore, notifier: MemoryNotifier) -> None:
    inner = make_orchestrator()
    nested: list[Any] = []

    def factory(s: Settings, m: Market) -> Components:
        nested.append(inner.run_daily(Market.IN))  # second trigger while first is running
        return make_components(m)

    out = make_orchestrator(factory).run_daily(Market.IN)
    assert out.status == SUCCEEDED
    assert nested[0].status == SKIPPED and "in_progress" in nested[0].reason
    assert any("already in progress" in t for t in titles(notifier))


def test_stale_run_takeover_alerts(make_orchestrator: Any, store: StateStore, clock: Clock,
                                   notifier: MemoryNotifier) -> None:
    store.acquire_run(run_id="ghost", kind="daily", market="IN", session_date=SESSION, mode="PAPER",
                      stale_after=make_orchestrator().settings.lock_stale_after)
    clock.advance(hours=3)
    out = make_orchestrator().run_daily(Market.IN, session_date=SESSION)
    assert out.status == SUCCEEDED
    assert store.get_run("ghost").status == "abandoned"  # type: ignore[union-attr]
    assert any("(abandoned)" in t for t in titles(notifier))


def test_on_finished_hook_errors_are_contained(make_orchestrator: Any) -> None:
    seen: list[str] = []

    def hook(o: Any) -> None:
        seen.append(o.status)
        raise RuntimeError("report write failed")

    assert make_orchestrator(on_finished=hook).run_daily(Market.IN).status == SUCCEEDED
    assert seen == [SUCCEEDED]


# --------------------------------------------------------------------------- scheduler


def test_scheduler_tick_and_sleep(make_orchestrator: Any, clock: Clock) -> None:
    orch = make_orchestrator()
    clock.now = datetime(2026, 11, 6, 13, 35, tzinfo=UTC)  # Fri 19:05 IST: IN (Fri) due; US Thursday expired
    sched = Scheduler(orch, poll_seconds=300, sleep=lambda s: None)
    outcomes = sched.tick()
    assert [(o.market, o.status) for o in outcomes] == [("IN", SUCCEEDED), ("US", SKIPPED)]
    clock.now = datetime(2026, 11, 7, 3, 35, tzinfo=UTC)  # Sat 09:05 IST: US (Fri) due; IN Friday window over
    outcomes = sched.tick()
    assert [(o.market, o.status) for o in outcomes] == [("IN", SKIPPED), ("US", SUCCEEDED)]
    assert [o.status for o in sched.tick()] == [SKIPPED, SKIPPED]
    hb = orch.heartbeat.read()
    assert hb["status"] == "scheduler-idle" and hb["last_tick"] == clock.now.isoformat()  # type: ignore[index]
    assert sched.seconds_until_next() == 300
    clock.now = datetime(2026, 11, 9, 13, 28, tzinfo=UTC)  # 2 minutes before Monday IN run (19:00 IST)
    assert sched.seconds_until_next() == pytest.approx(125)
    slept: list[float] = []
    loop = Scheduler(orch, poll_seconds=60, sleep=slept.append)
    loop.run_forever(max_ticks=2)
    assert len(slept) == 1
    loop.stop()
    loop.run_forever()
    assert loop.stopped


def test_scheduler_survives_errors(make_orchestrator: Any, notifier: MemoryNotifier) -> None:
    orch = make_orchestrator()

    def explode(*a: Any, **k: Any) -> Any:
        raise RuntimeError("db gone")

    orch.run_daily = explode  # type: ignore[method-assign]
    sched = Scheduler(orch, poll_seconds=1)
    assert sched.tick() == []
    assert sched.tick_errors == len(orch.settings.markets) > 0
    assert any("scheduler" in t for t in titles(notifier))


# --------------------------------------------------------------------------- components helpers


def test_load_factory() -> None:
    assert load_factory("trading_system.ops.testing:demo_components") is demo_components
    for bad, msg in [("nocolon", "module:function"), ("no.such.module:f", "cannot import"),
                     ("trading_system.ops.testing:missing", "not found"),
                     ("trading_system.ops.testing:DEMO_CAPITAL", "not callable")]:
        with pytest.raises(ConfigError, match=msg):
            load_factory(bad)


def test_broker_executor_and_price_source() -> None:
    broker = PaperBroker(Market.IN, price_on=SESSION, fail_symbols={"X"})
    inst = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
    bad = Instrument("X", Market.IN, "NSE", "INR")
    from trading_system.core.models import Order, OrderType, Side, TradingMode
    now = datetime(2026, 11, 6, tzinfo=UTC)
    orders = [Order("a", "s", inst, Side.BUY, 1, OrderType.MOO, None, now, TradingMode.PAPER),
              Order("b", "s", bad, Side.BUY, 1, OrderType.MOO, None, now, TradingMode.PAPER)]
    reports = BrokerExecutor(broker).execute(orders)
    assert reports[0] == ExecutionReport("a", True, "paper-1") and not reports[1].accepted
    assert Components(broker=broker).resolved_executor() is not None
    assert Components().resolved_executor() is None and Components().resolved_price_source() is None

    class Frame:
        def __init__(self, closes: list[float]) -> None:
            self.closes = closes

        def __len__(self) -> int:
            return len(self.closes)

        def __getitem__(self, key: str) -> Any:
            closes = self.closes

            class Col:
                class iloc:
                    def __class_getitem__(cls, i: int) -> float:
                        return closes[i]
            return Col

    class Provider:
        def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> Any:
            return Frame([] if instrument.symbol == "X" else [10.0, 11.5])

    ps = DataProviderPriceSource(Provider())  # type: ignore[arg-type]
    assert ps.prices(Market.IN, SESSION, [inst, bad]) == {"NIFTYBEES": Decimal("11.5")}
    assert isinstance(Components(data_provider=Provider()).resolved_price_source(),  # type: ignore[arg-type]
                      DataProviderPriceSource)


def test_demo_components_refuse_live_and_sandbox(settings: Settings) -> None:
    from dataclasses import replace

    from trading_system.core.models import TradingMode
    with pytest.raises(ValueError, match="paper or backtest"):
        demo_components(replace(settings, mode=TradingMode.SANDBOX), Market.IN)
    with pytest.raises(ValueError, match="LIVE"):
        PaperBroker(Market.IN, mode=TradingMode.LIVE)


def test_scheduler_stop_interrupts_sleep_and_live_guard(make_orchestrator: Any, settings: Settings) -> None:
    import threading
    import time as _time
    from dataclasses import replace

    from trading_system.core.models import TradingMode

    sched = Scheduler(make_orchestrator(), poll_seconds=3600)
    threading.Timer(0.2, sched.stop).start()
    started = _time.monotonic()
    sched.run_forever()
    assert _time.monotonic() - started < 30 and sched.stopped
    with pytest.raises(ConfigError, match="allow_live"):
        Orchestrator(
            replace(settings, mode=TradingMode.LIVE), store=None, alerts=None,  # type: ignore[arg-type]
            kill_switch=None, components_factory=lambda s, m: Components()).run_daily(  # type: ignore[arg-type]
            Market.IN, session_date=SESSION)


# --------------------------------------------------------------------------- review regressions


def test_failed_after_submission_is_never_auto_retried(make_orchestrator: Any, clock: Clock,
                                                        notifier: MemoryNotifier, store: StateStore) -> None:
    executor = RecordingExecutor()

    def factory(s: Settings, m: Market) -> Components:
        c = make_components(m, executor=executor)
        c.reconciler = BrokerReconciler(c.broker, breaks=["MOO orders still open"])  # type: ignore[arg-type]
        return c

    orch = make_orchestrator(factory)
    clock.now = datetime(2026, 11, 6, 14, 0, tzinfo=UTC)  # 19:30 IST
    sched = Scheduler(orch, poll_seconds=300, sleep=lambda s: None)
    first = next(o for o in sched.tick() if o.market == "IN")
    assert first.status == FAILED and first.summary["orders_submitted"] is True
    for _ in range(3):
        again = next(o for o in sched.tick() if o.market == "IN")
        assert again.status == SKIPPED and "orders already submitted" in again.reason
    assert len([o for o in executor.orders if o.instrument.market is Market.IN]) == 3
    manual = orch.run_daily(Market.IN)
    assert manual.status == BLOCKED and manual.exit_code == 2 and "orders_already_submitted" in manual.reason
    assert any("(retry refused)" in t for t in titles(notifier))
    assert any("after order submission" in t for t in titles(notifier))
    assert store.session_settled("daily", "IN", SESSION, "PAPER") == "orders_submitted"
    assert orch.run_daily(Market.IN, force=True).run_id is not None  # explicit operator override


def test_kill_switch_flag_reflects_current_state(make_orchestrator: Any) -> None:
    executor = RecordingExecutor()

    class Flicker(FakeRiskEngine):
        calls = 0

        def kill_switch_active(self) -> bool:
            Flicker.calls += 1
            return Flicker.calls == 1  # on at risk step, released before execute

    orch = make_orchestrator(lambda s, m: make_components(m, risk_engine=Flicker(), executor=executor))
    # Fail-closed: engaged at the risk step -> every planned order is withheld, even if released before execute.
    out = orch.run_daily(Market.IN)
    assert out.status == BLOCKED and out.summary["orders_sent"] == 0 and out.summary["orders_withheld"] == 3
    assert out.summary["trading_halted"] is True and executor.orders == []
    # Nothing was sent, so the session stays retryable; once released the next run sends the orders.
    again = orch.run_daily(Market.IN)
    assert again.status == SUCCEEDED and again.summary["orders_sent"] == 3
    assert "trading_halted" not in again.summary and len(executor.orders) == 3
    assert orch.run_daily(Market.IN).status == SKIPPED and len(executor.orders) == 3


def test_lost_lock_stops_before_sending(settings: Settings, store: StateStore, alerts: Any, kill_switch: Any,
                                        clock: Clock, notifier: MemoryNotifier) -> None:
    executor = RecordingExecutor()

    def slow_step(ctx: RunContext) -> dict[str, Any]:
        clock.advance(hours=3)  # step outlives the stale threshold; another process takes over
        res = store.acquire_run(run_id="intruder", kind="daily", market="IN", session_date=SESSION,
                                mode="PAPER", stale_after=settings.lock_stale_after)
        assert res.acquired and res.takeover_of == ctx.run_id
        return {}

    from trading_system.ops.pipeline import default_steps
    steps = default_steps()
    steps.insert(4, Step("slow", slow_step))  # before risk/execute
    orch = Orchestrator(settings, store=store, alerts=alerts, kill_switch=kill_switch, clock=clock,
                        components_factory=lambda s, m: make_components(m, executor=executor),
                        steps_factory=lambda: steps)
    out = orch.run_daily(Market.IN, session_date=SESSION)
    assert executor.orders == []
    assert store.get_run(out.run_id).status == "abandoned"  # type: ignore[arg-type,union-attr]
    assert any("lock lost" in b for _, _, b in notifier.messages)


def test_mark_orders_submitted_requires_ownership(store: StateStore, settings: Settings, clock: Clock) -> None:
    store.acquire_run(run_id="a", kind="daily", market="IN", session_date=SESSION, mode="PAPER",
                      stale_after=settings.lock_stale_after)
    clock.advance(hours=3)
    store.acquire_run(run_id="b", kind="daily", market="IN", session_date=SESSION, mode="PAPER",
                      stale_after=settings.lock_stale_after)
    assert not store.mark_orders_submitted("a") and not store.heartbeat("a")
    assert not store.finish_run("a", SUCCEEDED)
    assert store.get_run("a").status == "abandoned"  # type: ignore[union-attr]
    assert store.mark_orders_submitted("b")
    clock.advance(hours=3)
    res = store.acquire_run(run_id="c", kind="daily", market="IN", session_date=SESSION, mode="PAPER",
                            stale_after=settings.lock_stale_after)
    assert not res.acquired and res.reason == "orders_already_submitted" and res.takeover_of == "b"


def test_hard_killed_run_after_submission_is_reaped_and_alerted(make_orchestrator: Any, store: StateStore,
                                                                 settings: Settings, clock: Clock,
                                                                 notifier: MemoryNotifier) -> None:
    clock.now = datetime(2026, 11, 6, 11, 0, tzinfo=UTC)
    store.acquire_run(run_id="killed", kind="daily", market="IN", session_date=SESSION, mode="PAPER",
                      stale_after=settings.lock_stale_after)
    assert store.mark_orders_submitted("killed")
    clock.advance(hours=5)
    orch = make_orchestrator()
    out = orch.run_daily(Market.IN, if_due=True)
    assert out.status == SKIPPED and "orders already submitted" in out.reason
    assert store.get_run("killed").status == "abandoned"  # type: ignore[union-attr]
    alerts = [b for _, t, b in notifier.messages if "(abandoned)" in t]
    assert len(alerts) == 1 and "AFTER submitting orders" in alerts[0]
    orch.run_daily(Market.IN, if_due=True)
    assert len([t for _, t, _ in notifier.messages if "(abandoned)" in t]) == 1  # alerted once
    assert store.reap_stale(kind="daily", market="IN", session_date=SESSION, mode="PAPER",
                            stale_after=settings.lock_stale_after) == []


STRANDED_SESSION = date(2026, 11, 6)


def _stranded_env(tmp_path: Any, *, market: Market = Market.IN, session: date = STRANDED_SESSION,
                  uncertain: bool = False, wrap_broker: bool = False) -> Any:
    """Real paper simulator + OMS (local sqlite, inert): an earlier attempt of the same plan persisted one
    risk-approved order and stopped before sending it (still NEW, no send attempt unless ``uncertain``)."""
    from types import SimpleNamespace
    from typing import cast

    from trading_system.app.execution import OmsExecutor
    from trading_system.broker.audit import AuditLog
    from trading_system.broker.paper import PaperBroker as Paper
    from trading_system.core.models import Order, OrderType, Side, TradingMode
    from trading_system.oms import OmsStore, OrderManager
    from trading_system.oms.planner import make_client_order_id

    class Risk:
        kill = False

        def kill_switch_active(self) -> bool:
            return self.kill

    class Wrapped:  # an adapter that is not the paper simulator (e.g. a real broker client), reporting PAPER
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    now = datetime(2026, 11, 6, 13, 0, tzinfo=UTC)
    paper = Paper(tmp_path / "paper.sqlite", market=Market.IN, initial_cash=Decimal("100000"), clock=lambda: now)
    sent: list[str] = []
    real_submit = paper.submit

    def spy(order: Order) -> str:
        sent.append(order.client_order_id)
        return real_submit(order)

    paper.submit = spy  # type: ignore[method-assign]
    broker = Wrapped(paper) if wrap_broker else paper
    oms = OrderManager(cast(Any, broker), cast(Any, Risk()), OmsStore(tmp_path / "oms.sqlite"),
                       AuditLog(tmp_path / "a.jsonl"))
    inst = (Instrument("NIFTYBEES", Market.IN, "NSE", "INR") if market is Market.IN
            else Instrument("SPY", Market.US, "ARCA", "USD"))
    cid = make_client_order_id("s", session, inst.symbol, Side.BUY, 10)
    oms.store.insert(Order(cid, "s", inst, Side.BUY, 10, OrderType.MOO, None, now, TradingMode.PAPER))
    oms.store.transition(cid, OrderStatus.NEW, reasons=("approved by pipeline risk step",))
    if uncertain:
        oms.store.record_attempt(cid, "send in progress")
    other = make_client_order_id("other", STRANDED_SESSION, "GOLDBEES", Side.BUY, 5)  # an unrelated NEW row
    oms.store.insert(Order(other, "other", Instrument("GOLDBEES", Market.IN, "NSE", "INR"), Side.BUY, 5,
                           OrderType.MOO, None, now, TradingMode.PAPER))
    oms.store.transition(other, OrderStatus.NEW, reasons=("approved",))
    executor = OmsExecutor(oms, lambda: {"NIFTYBEES": Decimal("280"), "GOLDBEES": Decimal("60"),
                                         "SPY": Decimal("500")})
    marked: list[str] = []
    ctx = SimpleNamespace(
        run_id="rerun", market=Market.IN, session_date=STRANDED_SESSION, mode=TradingMode.PAPER, dry_run=False,
        summary={}, artifacts={"approved": [], "orders": [], "stranded_approved": [cid]},
        components=SimpleNamespace(resolved_executor=lambda: executor, risk_engine=None),
        store=SimpleNamespace(mark_orders_submitted=lambda run_id: marked.append(run_id) or True))
    ctx.kill = False
    ctx.check_kill_switch = lambda: ctx.kill
    return SimpleNamespace(ctx=ctx, oms=oms, paper=paper, sent=sent, marked=marked, cid=cid, other=other)


def test_rerun_finishes_a_stranded_approved_order_exactly_once(tmp_path: Any) -> None:
    """Identical retried plan, paper simulator: only the plan's own approved, never-sent NEW order is sent, once."""
    from typing import cast

    from trading_system.ops.pipeline import step_execute

    env = _stranded_env(tmp_path)
    out = step_execute(cast(Any, env.ctx))
    assert out == {"resumed": 1, "sent": 1, "failed": 0} and env.marked == ["rerun"]
    assert env.ctx.summary["orders_sent"] == 1 and env.ctx.summary["orders_submitted"] is True
    assert env.sent == [env.cid] and [r.order.client_order_id for r in env.paper.open_orders()] == [env.cid]
    assert env.oms.store.require(env.other).status is OrderStatus.NEW  # other NEW rows are never touched
    assert step_execute(cast(Any, env.ctx)) == {"skipped": "no approved orders"}  # second rerun: nothing more
    assert env.sent == [env.cid] and env.marked == ["rerun"]


@pytest.mark.parametrize("case", ["live", "sandbox", "backtest", "dry_run", "non_paper_adapter", "kill_switch",
                                  "fresh_empty_plan", "all_risk_rejected", "wrong_market", "older_session",
                                  "uncertain_submission"])
def test_stranded_order_resume_is_refused_outside_its_narrow_scope(tmp_path: Any, case: str) -> None:
    from types import SimpleNamespace
    from typing import cast

    from trading_system.core.models import TradingMode
    from trading_system.ops.pipeline import step_execute

    env = _stranded_env(tmp_path, wrap_broker=case == "non_paper_adapter", uncertain=case == "uncertain_submission",
                        market=Market.US if case == "wrong_market" else Market.IN,
                        session=date(2026, 11, 5) if case == "older_session" else STRANDED_SESSION)
    ctx = env.ctx
    if case in ("live", "sandbox", "backtest"):
        ctx.mode = TradingMode[case.upper()]
    ctx.dry_run = case == "dry_run"
    ctx.kill = case == "kill_switch"
    if case == "fresh_empty_plan":
        ctx.artifacts["stranded_approved"] = []
    if case == "all_risk_rejected":
        ctx.artifacts["orders"] = [SimpleNamespace(client_order_id="fresh-1")]
    assert step_execute(cast(Any, ctx)) == {"skipped": "no approved orders"}
    assert env.sent == [] and env.paper.open_orders() == [] and env.marked == []
    assert env.oms.store.require(env.cid).status is OrderStatus.NEW


def test_planner_lists_stranded_orders_only_for_an_identical_retried_plan(tmp_path: Any) -> None:
    from typing import cast

    from trading_system.app.execution import OmsPlanner
    from trading_system.broker.audit import AuditLog
    from trading_system.broker.paper import PaperBroker as Paper
    from trading_system.core.models import TargetWeight, TradingMode
    from trading_system.oms import OmsStore, OrderManager, PlannerConfig

    class Risk:
        def kill_switch_active(self) -> bool:
            return False

    now = datetime(2026, 11, 6, 13, 0, tzinfo=UTC)
    paper = Paper(tmp_path / "paper.sqlite", market=Market.IN, initial_cash=Decimal("100000"), clock=lambda: now)
    oms = OrderManager(paper, cast(Any, Risk()), OmsStore(tmp_path / "oms.sqlite"), AuditLog(tmp_path / "a.jsonl"))
    planner = OmsPlanner(oms, PlannerConfig())
    nb = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
    targets = [TargetWeight("s", nb, Decimal("0.5"), STRANDED_SESSION, "rank")]
    prices = {"NIFTYBEES": Decimal("280")}
    [order] = planner.plan(targets, paper.get_account(), prices, as_of=now, mode=TradingMode.PAPER)
    assert planner.last["stranded_approved"] == []  # fresh plan
    oms.store.insert(order)  # the first attempt persisted + approved it, then died before sending
    oms.store.transition(order.client_order_id, OrderStatus.NEW, reasons=("approved",))
    assert planner.plan(targets, paper.get_account(), prices, as_of=now, mode=TradingMode.PAPER) == []
    assert planner.last["stranded_approved"] == [order.client_order_id]
