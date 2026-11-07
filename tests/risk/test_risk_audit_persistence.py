from __future__ import annotations

import json
from decimal import Decimal

import pytest
from risk_testkit import INFY, NOW, Env, position, reasons_text

from trading_system.core.interfaces import RiskEngine
from trading_system.core.models import Fill, RiskDecision, Side
from trading_system.risk import DefaultRiskEngine, RiskAuditLog, RiskStateStore, verify_audit_log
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
    restarted = Env(overrides)
    assert not restarted.check(restarted.order(cid="a")).approved            # duplicate id remembered
    assert restarted.check(restarted.order(cid="b")).approved
    d = restarted.check(restarted.order(cid="c"))
    assert not d.approved and "order count" in reasons_text(d)


def test_high_water_mark_survives_restart(tmp_path):
    overrides = {**_paths(tmp_path), "portfolio": {"drawdown_levels": [
        {"drawdown": "0.10", "max_gross_exposure": "0", "kill_switch": True}]}}
    Env(overrides).check()
    restarted = Env(overrides)
    d = restarted.check(account=restarted.account(cash=899_000))
    assert not d.approved and "kill switch" in reasons_text(d)


def test_corrupt_state_rejects_everything(tmp_path):
    (tmp_path / "state.json").write_text("{oops")
    env = Env(_paths(tmp_path))
    d = env.check()
    assert not d.approved and "risk state unavailable" in reasons_text(d)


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


def test_unknown_fill_is_audited():
    env = Env()
    env.engine.on_fill(Fill("ghost", "b", INFY, Side.BUY, 1, Decimal("1"), Decimal("0"), NOW))
    assert env.engine.audit.records()[-1]["event"] == "fill_unknown_order"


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
