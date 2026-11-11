"""Safety E2E: kill switch, data-quality failure, idempotent re-runs, crash recovery, missed sessions."""

from __future__ import annotations

from pathlib import Path

import pytest

from trading_system.core.models import Market, OrderStatus
from trading_system.ops.state import StateStore

from .harness import Crash, Harness, mid_month_session, sf


def _open_ids(h: Harness) -> set[str]:
    broker = h.broker()
    try:
        return {r.order.client_order_id for r in broker.open_orders()}
    finally:
        broker.close()


def test_kill_switch_engaged_before_run_withholds_all_orders(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    h.kill_switch.engage("operator test halt", actor="tester")
    out = h.run(d1)
    assert out.status == "blocked" and out.exit_code == 2
    assert out.summary["orders_sent"] == 0 and out.summary["orders_withheld"] > 0
    assert _open_ids(h) == set()
    store = h.oms_store()
    assert store.orders() == []  # nothing even recorded as sent
    store.close()
    # released: the blocked session is retried and trades normally
    h.kill_switch.release("test over, all clear", actor="tester")
    again = h.run(d1, minutes_late=5)
    assert again.status == "succeeded" and again.summary["orders_sent"] > 0


def test_kill_switch_after_submit_cancels_open_orders_before_the_open(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    d2 = h.sessions_after(d1)[0]
    assert h.run(d1).status == "succeeded"
    sent = _open_ids(h)
    assert sent
    # the risk engine's own latch is the same switch: engage through a risk-side view of the file
    from trading_system.risk.kill_switch import KillSwitch

    KillSwitch(h.settings.paths.kill_switch_file).activate("drawdown breach (simulated)", actor="risk_engine")
    assert h.kill_switch.is_active()
    out = h.run(d2)
    assert out.summary.get("settled_cancelled", 0) == len(sent), out.summary
    assert out.summary.get("settled_fills", 0) == 0
    assert _open_ids(h) == set()
    store = h.oms_store()
    assert {o.status for o in store.orders()} == {OrderStatus.CANCELLED}
    store.close()
    broker = h.broker()
    assert broker.get_account().positions == ()
    broker.close()


def test_data_quality_failure_blocks_run_and_sends_no_orders(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.US, failures={"SPY": sf.quality_error("SPY", Market.US)})
    out = h.run(mid_month_session(Market.US))
    assert out.status == "blocked" and out.exit_code == 2
    assert out.summary["data_quality"] == "FAILED" and out.summary["failed_step"] == "quality_gate"
    assert "orders_planned" not in out.summary
    assert _open_ids(h) == set()
    assert any("Data quality gate FAILED" in m[1] for m in h.notifier.messages)


def test_candidate_quality_failure_is_excluded_not_fatal(tmp_path: Path) -> None:
    # INS003 is a synthetic DataQualityError candidate in the fixture: excluded and reported.
    h = Harness(tmp_path, Market.IN)
    out = h.run(mid_month_session(Market.IN))
    assert out.status == "succeeded"
    assert "INS003" not in {s.split("-")[3] for s in _open_ids(h)}


def test_idempotent_rerun_sends_nothing_new(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.US)
    d1 = mid_month_session(Market.US)
    first = h.run(d1)
    assert first.status == "succeeded"
    before = _open_ids(h)
    # a plain re-trigger is refused (orders already submitted for the session) ...
    again = h.run(d1, minutes_late=10)
    assert again.status in ("blocked", "skipped") and _open_ids(h) == before
    # ... and even a forced re-run produces the same deterministic orders and sends nothing new
    forced = h.run(d1, force=True, minutes_late=20)
    assert forced.status == "succeeded", forced
    assert forced.summary.get("orders_sent", 0) == 0
    assert _open_ids(h) == before
    # next session fills each order exactly once
    d2 = h.sessions_after(d1)[0]
    out = h.run(d2)
    assert out.summary["settled_fills"] == len(before)
    assert out.summary["reconcile"] == "ok"


def test_crash_after_broker_accept_recovers_without_duplicates(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN, crash_after_submits=5)
    d1 = mid_month_session(Market.IN)
    with pytest.raises(Crash):
        h.run(d1)
    # The process "died": release what an OS would release on exit.
    assert h.last_components is not None
    h.last_components.close()
    h.store = StateStore(h.settings.paths.state_db, clock=h.clock)
    at_broker = _open_ids(h)
    assert len(at_broker) == 5
    store = h.oms_store()
    statuses = {o.client_order_id: o.status for o in store.orders()}
    store.close()
    assert len([s for s in statuses.values() if s is OrderStatus.NEW]) >= 1  # last one never confirmed

    h.crash_after_submits = None
    # the lock of the dead run goes stale; an operator (or the scheduler after the stale timeout) forces it
    out = h.run(d1, force=True, minutes_late=180)
    assert out.status == "succeeded", out
    # the approvals of orders the dead run never reached are released, not rejected as duplicates
    assert out.summary.get("orders_rejected", 0) == 0, out.summary
    final = _open_ids(h)
    store = h.oms_store()
    planned = {o.client_order_id for o in store.orders()}
    store.close()
    assert final == planned, "every planned order is at the broker exactly once (ids are deterministic)"
    assert at_broker <= final
    assert len(final) > len(at_broker)
    d2 = h.sessions_after(d1)[0]
    nxt = h.run(d2)
    assert nxt.summary["settled_fills"] == len(final) and nxt.summary["reconcile"] == "ok"


def test_crash_between_risk_and_execute_does_not_strand_the_session(tmp_path: Path) -> None:
    """Review finding: approvals recorded by a run that died before sending must not make the
    recovery run reject every order as a duplicate (and report success with nothing sent)."""
    from trading_system.ops import pipeline as pl

    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    original = pl.step_risk

    def risk_then_die(ctx):  # type: ignore[no-untyped-def]
        original(ctx)
        raise Crash("process died after the risk step")

    pl.step_risk = risk_then_die
    try:
        h.at_run_time(d1)
        first = h.orchestrator()
        first.steps_factory = pl.default_steps
        with pytest.raises(Crash):
            first.run_daily(Market.IN, session_date=d1)
    finally:
        pl.step_risk = original
    assert h.last_components is not None
    h.last_components.close()
    h.store = StateStore(h.settings.paths.state_db, clock=h.clock)
    assert _open_ids(h) == set()
    out = h.run(d1, force=True, minutes_late=180)
    assert out.status == "succeeded", out
    assert out.summary.get("orders_rejected", 0) == 0, out.summary
    assert out.summary["stale_approvals_released"] == out.summary["orders_sent"] > 0
    assert len(_open_ids(h)) == out.summary["orders_sent"]


def test_kill_switch_cancels_at_the_broker_an_order_whose_send_was_interrupted(tmp_path: Path) -> None:
    """Review finding: a crash inside broker.submit (accepted, not yet recorded) left the OMS order
    NEW with attempts=0, so the kill switch cancelled it locally while it stayed live at the broker."""
    h = Harness(tmp_path, Market.IN, crash_after_submits=1)
    d1 = mid_month_session(Market.IN)
    d2 = h.sessions_after(d1)[0]
    with pytest.raises(Crash):
        h.run(d1)
    assert h.last_components is not None
    h.last_components.close()
    h.store = StateStore(h.settings.paths.state_db, clock=h.clock)
    live = _open_ids(h)
    assert len(live) == 1
    store = h.oms_store()
    [record] = [o for o in store.orders() if o.client_order_id in live]
    store.close()
    assert record.status is OrderStatus.NEW and record.attempts == 1
    h.crash_after_submits = None
    h.kill_switch.engage("operator halt after crash", actor="tester")
    h.run(d2)
    assert _open_ids(h) == set(), "the interrupted order must be cancelled at the broker"


def test_session_missed_while_asleep_is_replayed_at_its_own_open(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    d2, d3 = h.sessions_after(d1, 2)
    assert h.run(d1).status == "succeeded"
    sent = _open_ids(h)
    # Machine off on d2: no run. The orders were already "at the broker", so they fill at d2's open
    # (exactly as a real broker would), replayed on the d3 run with d2's real bars.
    out = h.run(d3)
    assert out.status == "succeeded"
    assert out.summary["settled_fills"] == len(sent) and out.summary["settled_cancelled"] == 0
    store = h.oms_store()
    fills = store.fills()
    store.close()
    assert {f.fill.filled_at.astimezone(sf.IST).date() for f in fills} == {d2}
    assert out.summary.get("orders_sent", 0) == 0  # holdings exist: no re-build


def test_orders_beyond_the_catch_up_horizon_are_cancelled_never_filled_late(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    later = h.sessions_after(d1, 8)
    assert h.run(d1).status == "succeeded"
    sent = _open_ids(h)
    out = h.run(later[-1])  # off for 7 sessions
    assert out.summary["settled_cancelled"] == len(sent) and out.summary["settled_fills"] == 0
    assert out.status == "succeeded" and out.summary["orders_sent"] > 0  # still empty: rebuild planned


def test_dry_run_then_real_run_sends_the_orders(tmp_path: Path) -> None:
    """Review finding: a dry run must not leave risk approvals that block the real run."""
    h = Harness(tmp_path, Market.US)
    d1 = mid_month_session(Market.US)
    h.at_run_time(d1)
    dry = h.orchestrator().run_daily(Market.US, session_date=d1, dry_run=True)
    assert dry.status == "succeeded" and dry.summary["orders_sent"] == 0
    assert dry.summary["orders_approved"] > 0
    real = h.run(d1, force=True, minutes_late=10)
    assert real.status == "succeeded", real
    assert real.summary["orders_rejected"] == 0
    assert real.summary["orders_sent"] == dry.summary["orders_approved"]
    assert len(_open_ids(h)) == real.summary["orders_sent"]


def test_kill_switch_between_risk_and_execute_releases_approvals_for_the_retry(tmp_path: Path) -> None:
    """Review finding: orders withheld at the just-in-time check are re-approvable after release."""
    from trading_system.ops import pipeline as pl

    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    original = pl.step_risk

    def risk_then_halt(ctx):  # type: ignore[no-untyped-def]
        out = original(ctx)
        h.kill_switch.engage("operator halt between risk and execute", actor="tester")
        return out

    pl.step_risk = risk_then_halt
    try:
        h.at_run_time(d1)
        first = h.orchestrator()
        first.steps_factory = pl.default_steps
        blocked = first.run_daily(Market.IN, session_date=d1)
    finally:
        pl.step_risk = original
    assert blocked.status == "blocked" and blocked.summary["orders_withheld"] > 0
    assert _open_ids(h) == set()
    h.kill_switch.release("halt over, all clear", actor="tester")
    retry = h.run(d1, minutes_late=30)
    assert retry.status == "succeeded", retry
    assert retry.summary["orders_rejected"] == 0 and retry.summary["orders_sent"] == blocked.summary["orders_withheld"]


def test_dry_run_broker_orders_close_after_their_open_so_later_plans_work(tmp_path: Path) -> None:
    """Review finding: Kite-style dry-run orders (never filled) must not stay open forever."""
    h = Harness(tmp_path, Market.IN)
    original = h.factory

    def dry_factory(settings, market, session_date=None):  # type: ignore[no-untyped-def]
        components = original(settings, market, session_date)
        components.broker.dry_run = True  # behave like KiteBroker(SANDBOX): settle must not simulate fills
        return components

    h.factory = dry_factory  # type: ignore[method-assign]
    import trading_system.app.execution as ex

    real_paper = ex.PaperBroker

    class _NeverPaper:  # isinstance(broker, PaperBroker) is False -> non-paper settle path
        pass

    ex.PaperBroker = _NeverPaper  # type: ignore[assignment,misc]
    try:
        d1 = mid_month_session(Market.IN)
        d2 = h.sessions_after(d1)[0]
        assert h.run(d1).status == "succeeded"
        store = h.oms_store()
        sent = [o for o in store.orders() if o.status is OrderStatus.SUBMITTED]
        store.close()
        assert sent
        out = h.run(d2)
    finally:
        ex.PaperBroker = real_paper  # type: ignore[misc]
    assert out.status == "succeeded", out
    assert out.summary["settled_cancelled"] == len(sent)
    store = h.oms_store()
    assert all(o.status is OrderStatus.CANCELLED for o in store.orders() if o.client_order_id in
               {s.client_order_id for s in sent})
    store.close()
