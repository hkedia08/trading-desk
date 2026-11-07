from __future__ import annotations

import json

import pytest
from risk_testkit import INFY, Env, position, reasons_text

from trading_system.core.models import Side
from trading_system.risk import KillSwitch, KillSwitchError, RiskAuditLog, verify_audit_log


def test_programmatic_activation_persists_across_instances(tmp_path):
    state = tmp_path / "ks.json"
    KillSwitch(state).activate("manual stop", actor="harsh")
    again = KillSwitch(state)
    status = again.status()
    assert status.active and status.reason == "manual stop" and status.activated_by == "harsh"


def test_activation_requires_reason(tmp_path):
    with pytest.raises(KillSwitchError):
        KillSwitch(tmp_path / "ks.json").activate("  ")


def test_flag_file_latches(tmp_path):
    flag = tmp_path / "KILL"
    ks = KillSwitch(tmp_path / "ks.json", flag)
    assert not ks.is_active()
    flag.write_text("broker outage", encoding="utf-8")
    status = ks.status()
    assert status.active and status.reason == "broker outage" and status.source == "flag_file"
    flag.unlink()
    assert KillSwitch(tmp_path / "ks.json", flag).is_active()


def test_empty_flag_file_still_activates(tmp_path):
    flag = tmp_path / "KILL"
    flag.write_text("")
    assert "flag file present" in KillSwitch(tmp_path / "ks.json", flag).status().reason


@pytest.mark.parametrize("reason,actor", [("", "harsh"), ("ok", "harsh"), ("    long enough   ".strip(), ""),
                                          ("valid reason", "  ")])
def test_reset_requires_reason_and_actor(tmp_path, reason, actor):
    ks = KillSwitch(tmp_path / "ks.json")
    ks.activate("stop")
    with pytest.raises(KillSwitchError):
        ks.reset(reason, actor)
    assert ks.is_active()


def test_reset_clears_flag_and_logs_reason(tmp_path):
    audit = RiskAuditLog(tmp_path / "audit.jsonl")
    flag = tmp_path / "KILL"
    flag.write_text("stop")
    ks = KillSwitch(tmp_path / "ks.json", flag, audit=audit)
    assert ks.is_active()
    status = ks.reset("investigated broker outage, resolved", "harsh")
    assert not status.active and not flag.exists()
    assert status.last_reset_reason == "investigated broker outage, resolved"
    events = [r["event"] for r in audit.records()]
    assert events == ["kill_switch_activated", "kill_switch_reset"]
    reset = audit.records()[-1]
    assert reset["actor"] == "harsh" and reset["was_active"] and reset["previous_reason"] == "stop"
    assert verify_audit_log(tmp_path / "audit.jsonl").ok
    assert not KillSwitch(tmp_path / "ks.json", flag).is_active()


@pytest.mark.parametrize("content", ["{not json", json.dumps({"active": "no"}), json.dumps([1])])
def test_corrupt_state_fails_closed_and_reset_recovers(tmp_path, content):
    path = tmp_path / "ks.json"
    path.write_text(content)
    ks = KillSwitch(path)
    status = ks.status()
    assert status.active and status.source == "corrupt_state"
    ks.reset("rewrote corrupt kill switch file", "harsh")
    assert not ks.is_active()


def test_activate_is_idempotent(tmp_path):
    ks = KillSwitch(tmp_path / "ks.json")
    first = ks.activate("first")
    second = ks.activate("second")
    assert second.reason == "first" and second.activated_at == first.activated_at


def test_in_memory_switch():
    ks = KillSwitch()
    ks.activate("backtest halt")
    assert ks.is_active()
    ks.reset("end of scenario", "test")
    assert not ks.is_active()


def test_engine_blocks_all_orders_including_sells():
    env = Env()
    env.engine.activate_kill_switch("operator halt", actor="harsh")
    acct = env.account(positions=(position(INFY, 10),))
    for order in (env.order(), env.order(side=Side.SELL)):
        d = env.check(order, acct)
        assert not d.approved and d.reasons == ("kill switch active: operator halt",)
    assert env.engine.kill_switch_active()
    env.engine.reset_kill_switch("halt reviewed and cleared", "harsh")
    assert env.check().approved


def test_engine_sees_flag_file_from_another_process(tmp_path):
    env = Env({"paths": {"kill_switch_state_path": str(tmp_path / "ks.json"),
                         "kill_switch_flag_path": str(tmp_path / "KILL")}})
    assert env.check().approved
    (tmp_path / "KILL").write_text("ops: halt now")
    d = env.check()
    assert not d.approved and "ops: halt now" in reasons_text(d)


def test_engine_kill_switch_error_fails_closed():
    class Broken(KillSwitch):
        def status(self):
            raise OSError("disk gone")

    env = Env(kill_switch=Broken())
    assert env.engine.kill_switch_active()
    d = env.check()
    assert not d.approved and "kill switch active" in reasons_text(d)


def test_reset_write_failure_keeps_switch_active(tmp_path):
    class ReadOnly(KillSwitch):
        def _write(self, data):
            if not data.get("active"):
                raise OSError("read-only")
            super()._write(data)

    audit = RiskAuditLog()
    ks = ReadOnly(tmp_path / "ks.json", audit=audit)
    ks.activate("halt")
    with pytest.raises(KillSwitchError, match="remains active"):
        ks.reset("trying to reset now", "harsh")
    assert ks.is_active()
    assert [r["event"] for r in audit.records()][-2:] == ["kill_switch_reset", "kill_switch_reset_failed"]


def test_two_switch_instances_share_state(tmp_path):
    a = KillSwitch(tmp_path / "ks.json")
    b = KillSwitch(tmp_path / "ks.json")
    a.activate("from process A")
    assert b.is_active()
    b.reset("cleared from process B", "harsh")
    assert not a.is_active()
    assert (tmp_path / "ks.json.lock").exists()
