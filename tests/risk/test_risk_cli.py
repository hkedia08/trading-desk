from __future__ import annotations

import json
from pathlib import Path

import pytest

from trading_system.risk.cli import main

EXAMPLE = Path(__file__).resolve().parents[2] / "trading_system" / "risk" / "examples" / "risk.example.yaml"


@pytest.fixture
def config(tmp_path) -> Path:
    path = tmp_path / "risk.yaml"
    path.write_text(
        "paths:\n  kill_switch_state_path: ks.json\n  kill_switch_flag_path: KILL\n"
        "  audit_log_path: audit.jsonl\nlrs:\n  ledger_path: lrs.jsonl\n", encoding="utf-8")
    return path


def run(capsys, *argv) -> tuple[int, object]:
    code = main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else None


def test_validate_example(capsys):
    code, payload = run(capsys, "validate-config", str(EXAMPLE))
    assert code == 0 and payload["ok"] and payload["markets"] == ["IN", "US"]


def test_validate_invalid(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("limits:\n  max_gross_exposure: 2\n")
    assert main(["validate-config", str(bad)]) == 1
    assert "max_gross_exposure" in capsys.readouterr().err


def test_schema(capsys):
    code, payload = run(capsys, "schema")
    assert code == 0 and "properties" in payload


def test_kill_switch_cycle(config, capsys):
    code, status = run(capsys, "kill-switch", "status", "--config", str(config))
    assert code == 0 and status["active"] is False
    code, status = run(capsys, "kill-switch", "activate", "--config", str(config), "--reason", "test halt",
                       "--actor", "harsh")
    assert code == 0 and status["active"] and status["source"] == "cli"
    assert run(capsys, "kill-switch", "status", "--config", str(config))[0] == 1
    assert main(["kill-switch", "reset", "--config", str(config), "--reason", "no", "--actor", "h"]) == 1
    capsys.readouterr()
    code, status = run(capsys, "kill-switch", "reset", "--config", str(config), "--reason", "all clear now",
                       "--actor", "harsh")
    assert code == 0 and status["active"] is False
    code, result = run(capsys, "audit", "verify", "--config", str(config))
    assert code == 0 and result["ok"] and result["records"] == 2


def test_kill_switch_reset_requires_reason(config):
    with pytest.raises(SystemExit):
        main(["kill-switch", "reset", "--config", str(config)])


def test_kill_switch_needs_paths(tmp_path, capsys):
    path = tmp_path / "r.yaml"
    path.write_text("version: 1\n")
    assert main(["kill-switch", "status", "--config", str(path)]) == 1
    assert "kill_switch_state_path" in capsys.readouterr().err


def test_lrs_cycle(config, capsys):
    code, check = run(capsys, "lrs", "check", "--config", str(config), "--inr", "8500000", "--usd", "100000",
                      "--date", "2026-11-07")
    assert code == 0 and check["allowed"] and check["estimated_tcs_inr"] == "1500000.00"
    code, _ = run(capsys, "lrs", "record", "--config", str(config), "--id", "SBI-1", "--inr", "8500000",
                  "--usd", "100000", "--date", "2026-11-07")
    assert code == 0
    code, check = run(capsys, "lrs", "check", "--config", str(config), "--inr", "13000000", "--usd", "150001",
                      "--date", "2027-01-10")
    assert code == 1 and not check["allowed"]
    code, summary = run(capsys, "lrs", "summary", "--config", str(config), "--fy", "FY2026-27")
    assert code == 0 and summary["usd_total"] == "100000" and summary["remittance_count"] == 1
    assert main(["lrs", "record", "--config", str(config), "--id", "SBI-2", "--inr", "13000000",
                 "--usd", "150001", "--date", "2027-01-10"]) == 1


def test_audit_verify_detects_tamper(config, capsys):
    run(capsys, "kill-switch", "activate", "--config", str(config), "--reason", "x", "--actor", "a")
    audit = config.parent / "audit.jsonl"
    audit.write_text(audit.read_text().replace('"actor":"a"', '"actor":"b"'))
    code, result = run(capsys, "audit", "verify", "--path", str(audit))
    assert code == 1 and not result["ok"]
