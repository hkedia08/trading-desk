from __future__ import annotations

import json
from decimal import Decimal

import pytest
from risk_testkit import INFY, NOW, TCS, Env, position, reasons_text

from trading_system.core.interfaces import RiskEngine
from trading_system.core.models import Fill, OrderStatus, RiskDecision, Side, TradingMode
from trading_system.risk import (
    DefaultRiskEngine,
    KillSwitch,
    RiskAuditLog,
    RiskStateError,
    RiskStateStore,
    verify_audit_log,
)
from trading_system.risk.audit import AuditLogError, verify_records


def _paths(tmp_path):
    return {"paths": {"state_path": str(tmp_path / "state.json"), "audit_log_path": str(tmp_path / "audit.jsonl"),
                      "kill_switch_state_path": str(tmp_path / "ks.json")}}


# ----------------------------------------------------------- audit log

def test_every_decision_is_audited_with_reasons(tmp_path):
    env = Env(_paths(tmp_path))
    env.check()
    env.check(env.order(qty=0))
    records = [r for r in RiskAuditLog(tmp_path / "audit.jsonl").records() if r["event"] == "decision"]
    assert [r["approved"] for r in records] == [True, False]
    assert "quantity must be positive" in records[1]["reasons"][0]
    first = records[0]
    assert first["order"]["symbol"] == "INFY" and first["metrics"]["notional"] == "1000.00"
    assert first["config_fingerprint"] == env.config.fingerprint()


def test_audit_chain_resumes_across_instances(tmp_path):
    path = tmp_path / "audit.jsonl"
    RiskAuditLog(path).append("a", {"x": 1})
    RiskAuditLog(path).append("b", {"x": Decimal("1.5")})
    result = verify_audit_log(path)
    assert result.ok and result.records == 2


@pytest.mark.parametrize("tamper", ["edit", "delete", "reorder"])
def test_audit_tampering_detected(tmp_path, tamper):
    path = tmp_path / "audit.jsonl"
    log = RiskAuditLog(path)
    for i in range(3):
        log.append("e", {"i": i})
    lines = path.read_text().splitlines()
    if tamper == "edit":
        lines[1] = lines[1].replace('"i":1', '"i":9')
    elif tamper == "delete":
        del lines[1]
    else:
        lines[0], lines[1] = lines[1], lines[0]
    path.write_text("\n".join(lines) + "\n")
    result = verify_audit_log(path)
    assert not result.ok and result.problems


def test_audit_invalid_json_reported(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("{bad\n")
    assert not verify_audit_log(path).ok
    with pytest.raises(AuditLogError):
        RiskAuditLog(path)


def test_in_memory_audit_verifies():
    log = RiskAuditLog()
    log.append("x", {"v": 1})
    assert verify_records(log.records()).ok


def test_audit_failure_turns_approval_into_rejection():
    class FailingAudit(RiskAuditLog):
        def append(self, event, payload):
            if event == "decision":
                raise OSError("disk full")
            return super().append(event, payload)

    env = Env(audit_log=FailingAudit())
    d = env.check(env.order(cid="x"))
    assert not d.approved and "audit log unavailable" in reasons_text(d)
    assert "x" not in env.engine.state.account("acct").orders


# ----------------------------------------------------------- persistence & restart

def test_state_survives_restart(tmp_path):
    overrides = {**_paths(tmp_path), "limits": {"max_orders_per_day": 2}}
    env = Env(overrides)
    assert env.check(env.order(cid="a")).approved
    env.engine.close()
    restarted = Env(overrides)
    assert not restarted.check(restarted.order(cid="a")).approved            # duplicate id remembered
    assert restarted.check(restarted.order(cid="b")).approved
    d = restarted.check(restarted.order(cid="c"))
    assert not d.approved and "order count" in reasons_text(d)


def test_high_water_mark_survives_restart(tmp_path):
    overrides = {**_paths(tmp_path), "portfolio": {"drawdown_levels": [
        {"drawdown": "0.10", "max_gross_exposure": "0", "kill_switch": True}]}}
    first = Env(overrides)
    first.check()
    first.engine.close()
    restarted = Env(overrides)
    d = restarted.check(account=restarted.account(cash=899_000))
    assert not d.approved and "kill switch" in reasons_text(d)


def test_corrupt_state_rejects_everything(tmp_path):
    (tmp_path / "state.json").write_text("{oops")
    env = Env(_paths(tmp_path))
    d = env.check()
    assert not d.approved and "risk engine unavailable" in reasons_text(d) and "unreadable" in reasons_text(d)


def test_single_writer_lock(tmp_path):
    first = Env(_paths(tmp_path))
    second = Env(_paths(tmp_path))
    d = second.check()
    assert not d.approved and "another risk engine process" in reasons_text(d)
    assert first.check().approved
    first.engine.close()
    second.engine.close()
    third = Env(_paths(tmp_path))
    assert third.check().approved
    third.engine.close()


def test_missing_state_after_prior_run_fails_closed(tmp_path):
    first = Env(_paths(tmp_path))
    first.check()
    first.engine.close()
    (tmp_path / "state.json").unlink()
    again = Env(_paths(tmp_path))
    d = again.check()
    assert not d.approved and "state init" in reasons_text(d)


def test_missing_kill_switch_file_after_prior_run_latches(tmp_path):
    first = Env(_paths(tmp_path))
    first.engine.activate_kill_switch("halt", "harsh")
    first.engine.close()
    (tmp_path / "ks.json").unlink()
    again = Env(_paths(tmp_path))
    status = again.engine.kill_switch.status()
    assert status.active and status.source == "missing_state"
    assert not again.check().approved


def test_first_run_initialises_files(tmp_path):
    env = Env(_paths(tmp_path))
    assert (tmp_path / "state.json").exists() and (tmp_path / "ks.json").exists()
    assert env.engine.fatal_reason is None


def test_tampered_audit_blocks_startup(tmp_path):
    first = Env(_paths(tmp_path))
    first.check()
    first.check()
    first.engine.close()
    path = tmp_path / "audit.jsonl"
    lines = path.read_text().splitlines()
    lines[1] = lines[1].replace('"approved":true', '"approved":false')
    path.write_text("\n".join(lines) + "\n")
    d = Env(_paths(tmp_path)).check()
    assert not d.approved and "audit log failed verification" in reasons_text(d)


def test_truncated_audit_detected_via_state_checkpoint(tmp_path):
    first = Env(_paths(tmp_path))
    first.check()
    first.check()
    first.engine.close()
    path = tmp_path / "audit.jsonl"
    path.write_text(path.read_text().splitlines()[0] + "\n")
    d = Env(_paths(tmp_path)).check()
    assert not d.approved and "truncated" in reasons_text(d)


def test_cli_and_engine_share_one_audit_chain(tmp_path):
    env = Env(_paths(tmp_path))
    env.check()
    other = RiskAuditLog(tmp_path / "audit.jsonl")
    other.append("operator_note", {"text": "hello"})
    env.check()
    assert verify_audit_log(tmp_path / "audit.jsonl").ok


def test_unsupported_state_version_rejects(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"version": 99, "accounts": {}}))
    assert not Env(_paths(tmp_path)).check().approved


def test_state_roundtrip_preserves_records(tmp_path):
    env = Env(_paths(tmp_path))
    order = env.order(cid="r1", qty=7)
    env.check(order)
    env.engine.on_fill(Fill("r1", "b", INFY, Side.BUY, 3, Decimal("100"), Decimal("1"), NOW))
    state = RiskStateStore(tmp_path / "state.json").load()
    record = state.accounts["acct"].orders["r1"]
    assert record.filled_quantity == 3 and record.remaining == 4 and record.notional == Decimal("700.00")
    assert state.accounts["acct"].strategy_books == {"s1": {"IN:INFY": 3}}
    assert state.accounts["acct"].high_water_mark == Decimal("1000000")


def test_state_save_failure_rejects():
    class FailingStore(RiskStateStore):
        def save(self, state):
            raise OSError("read-only filesystem")

    env = Env(state_store=FailingStore())
    d = env.check(env.order(cid="z"))
    assert not d.approved and "could not be persisted" in reasons_text(d)
    assert "z" not in env.engine.state.account("acct").orders


def test_internal_error_becomes_rejection():
    env = Env(fx_rate=lambda a, b: 1 / 0)
    d = env.check(env.order(instrument=__import__("risk_testkit").SPY, limit="500"))
    assert not d.approved and "risk engine error" in reasons_text(d)


def test_unknown_fill_trips_reconciliation():
    env = Env()
    env.engine.on_fill(Fill("ghost", "b", INFY, Side.BUY, 1, Decimal("1"), Decimal("0"), NOW))
    events = [r["event"] for r in env.engine.audit.records()]
    assert "fill_unknown_order" in events
    status = env.engine.kill_switch.status()
    assert status.active and status.source == "reconciliation" and "never approved" in status.reason


def _fill(cid, qty, side=Side.BUY, instrument=INFY, broker="b1", price="100"):
    return Fill(cid, broker, instrument, side, qty, Decimal(price), Decimal("0"), NOW)


def test_duplicate_fill_is_ignored():
    env = Env()
    env.check(env.order(cid="d1", qty=10))
    env.engine.on_fill(_fill("d1", 4))
    env.engine.on_fill(_fill("d1", 4))
    record = env.engine.state.account("acct").orders["d1"]
    assert record.filled_quantity == 4 and record.open
    assert env.engine.state.account("acct").strategy_books["s1"] == {"IN:INFY": 4}
    assert env.engine.audit.records()[-1]["event"] == "fill_duplicate"
    assert not env.engine.kill_switch_active()


@pytest.mark.parametrize("fill,problem", [
    (_fill("x1", 11), "overfill"),
    (_fill("x1", 5, side=Side.SELL), "side SELL"),
    (_fill("x1", 5, instrument=TCS), "instrument IN:TCS"),
    (_fill("x1", 0), "non-positive"),
])
def test_inconsistent_fill_trips_kill_switch(fill, problem):
    env = Env()
    env.check(env.order(cid="x1", qty=10))
    env.engine.on_fill(fill)
    status = env.engine.kill_switch.status()
    assert status.active and status.source == "reconciliation" and problem in status.reason
    assert env.engine.state.account("acct").orders["x1"].filled_quantity == 0


def test_late_fill_after_cancel_is_applied_and_trips_reconciliation():
    env = Env()
    env.check(env.order(cid="c1", qty=10))
    env.engine.on_order_closed("c1", OrderStatus.CANCELLED)
    env.engine.on_fill(_fill("c1", 3))
    assert env.engine.state.account("acct").strategy_books["s1"] == {"IN:INFY": 3}
    status = env.engine.kill_switch.status()
    assert status.active and "after the order was closed" in status.reason


def test_pending_marker_written_before_audit():
    seen: list[str | None] = []

    class SpyStore(RiskStateStore):
        def save(self, state):
            seen.append(state.pending)

    env = Env(state_store=SpyStore())
    seen.clear()
    env.check()
    assert seen == ["decision", None]


def test_audit_checkpoint_includes_latest_decision(tmp_path):
    env = Env(_paths(tmp_path))
    env.check()
    env.engine.close()
    assert RiskStateStore(tmp_path / "state.json").load().audit_seq == RiskAuditLog(tmp_path / "audit.jsonl").last_seq


def test_durable_paths_required_for_paper():
    env = Env({"require_durable_paths_in": ["PAPER", "LIVE"]})
    d = env.check()
    assert not d.approved and "requires durable state_path, audit_log_path, kill_switch_state_path" in reasons_text(d)
    assert env.check(env.order(mode=TradingMode.BACKTEST), env.account(mode=TradingMode.BACKTEST)).approved


def test_durable_paths_satisfied(tmp_path):
    env = Env({**_paths(tmp_path), "require_durable_paths_in": ["PAPER"]})
    assert env.check().approved
    env.engine.close()


def test_kill_switch_file_deleted_at_runtime_fails_closed(tmp_path):
    env = Env(_paths(tmp_path))
    assert env.check().approved
    stale = (tmp_path / "ks.json").read_text()
    (tmp_path / "ks.json").unlink()
    d = env.check()
    assert not d.approved and "disappeared" in reasons_text(d)
    (tmp_path / "ks.json").write_text(stale)                     # restoring an old inactive file
    assert not env.check().approved and env.engine.kill_switch.status().source == "missing_state"
    env.engine.reset_kill_switch("verified, recreating kill switch file", "harsh")
    assert env.check().approved
    env.engine.close()


def test_audit_deleted_at_runtime_latches(tmp_path):
    env = Env(_paths(tmp_path))
    assert env.check().approved
    (tmp_path / "audit.jsonl").unlink()
    d = env.check()
    assert not d.approved and "below checkpoint" in reasons_text(d)
    assert not env.check().approved
    env.engine.close()


def test_kill_switch_init_failure_is_fatal(tmp_path):
    class Unwritable(KillSwitch):
        def initialize(self, prior_run):
            raise OSError("permission denied")

    env = Env(kill_switch=Unwritable(tmp_path / "ks.json"))
    d = env.check()
    assert not d.approved and "kill switch could not be initialised" in reasons_text(d)


def test_lifecycle_calls_refused_while_latched():
    env = Env()
    env.check(env.order(cid="l1"))
    env.engine._fail("simulated")
    with pytest.raises(RiskStateError):
        env.engine.on_fill(_fill("l1", 1))
    with pytest.raises(RiskStateError):
        env.engine.on_order_closed("l1", OrderStatus.CANCELLED)


def test_fill_audit_failure_still_latches_kill_switch():
    class FailingAudit(RiskAuditLog):
        def append(self, event, payload):
            if event.startswith("fill"):
                raise OSError("disk full")
            return super().append(event, payload)

    env = Env(audit_log=FailingAudit())
    with pytest.raises(OSError):
        env.engine.on_fill(_fill("ghost", 1))
    assert env.engine.kill_switch_active()


def test_lifecycle_persistence_failure_latches_engine():
    class FlakyStore(RiskStateStore):
        fail = False

        def save(self, state):
            if self.fail:
                raise OSError("disk gone")

    store = FlakyStore()
    env = Env(state_store=store)
    env.check(env.order(cid="p1"))
    store.fail = True
    with pytest.raises(OSError):
        env.engine.on_order_closed("p1", OrderStatus.CANCELLED)
    store.fail = False
    d = env.check()
    assert not d.approved and "could not persist order_closed" in reasons_text(d)


def test_client_order_ids_are_unique_across_accounts():
    env = Env()
    assert env.check(env.order(cid="same"), env.account(account_id="a1")).approved
    d = env.check(env.order(cid="same"), env.account(account_id="a2"))
    assert not d.approved and "already approved" in reasons_text(d)


def test_attribute_position_validates_and_audits():
    env = Env()
    with pytest.raises(ValueError):
        env.engine.attribute_position("acct", "s1", "INFY", 10, "seed", "harsh")
    env.engine.attribute_position("acct", "s1", "IN:INFY", 10, "seed existing holding", "harsh")
    assert env.engine.state.account("acct").strategy_books["s1"] == {"IN:INFY": 10}
    record = env.engine.audit.records()[-1]
    assert record["event"] == "position_attributed" and record["previous"] == 0
    env.engine.attribute_position("acct", "s1", "IN:INFY", 0, "clear", "harsh")
    assert env.engine.state.account("acct").strategy_books["s1"] == {}


def test_sell_fill_reduces_strategy_book():
    env = Env()
    buy = env.order(cid="b1", qty=10)
    env.check(buy)
    env.engine.on_fill(Fill("b1", "x", INFY, Side.BUY, 10, Decimal("100"), Decimal("0"), NOW))
    acct = env.account(positions=(position(INFY, 10),))
    env.check(env.order(cid="s1", qty=10, side=Side.SELL), acct)
    env.engine.on_fill(Fill("s1", "y", INFY, Side.SELL, 10, Decimal("100"), Decimal("0"), NOW))
    assert env.engine.state.account("acct").strategy_books["s1"] == {}


def test_satisfies_core_protocol():
    engine: RiskEngine = DefaultRiskEngine()
    assert callable(engine.check) and engine.kill_switch_active() is False
    env = Env()
    assert isinstance(env.check(), RiskDecision)


def test_withdraw_approval_releases_unsent_order_so_its_id_can_be_approved_again():
    env = Env()
    first = env.check(env.order(cid="w1", qty=10))
    assert first.approved
    assert not env.check(env.order(cid="w1", qty=10)).approved  # duplicate while recorded
    assert env.engine.withdraw_approval("w1", "withheld by kill switch")
    assert "w1" not in env.engine.state.account("acct").orders
    assert env.check(env.order(cid="w1", qty=10)).approved
    assert not env.engine.withdraw_approval("missing", "nothing to do")


def test_withdraw_approval_never_drops_filled_or_closed_orders():
    env = Env()
    env.check(env.order(cid="f1", qty=10))
    env.engine.on_fill(_fill("f1", 3))
    assert not env.engine.withdraw_approval("f1", "should not withdraw")
    env.check(env.order(cid="c2", qty=10))
    env.engine.on_order_closed("c2", OrderStatus.CANCELLED)
    assert not env.engine.withdraw_approval("c2", "should not withdraw")
    with pytest.raises(ValueError):
        env.engine.withdraw_approval("c2", " ")
