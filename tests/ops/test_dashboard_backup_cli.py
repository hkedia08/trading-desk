from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from trading_system.ops.backup import (
    BackupError,
    create_backup,
    list_backups,
    prune_backups,
    restore_backup,
    run_backup,
    verify_backup,
)
from trading_system.ops.cli import main
from trading_system.ops.config import Settings
from trading_system.ops.dashboard import (
    build_dashboard,
    drawdown,
    max_drawdown,
    normalize,
    svg_line_chart,
    total_return,
    write_dashboard,
)
from trading_system.ops.killswitch import FileKillSwitch
from trading_system.ops.state import SUCCEEDED, StateStore

from .conftest import Clock, base_env

D1, D2, D3 = date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6)

# --------------------------------------------------------------------------- dashboard


def test_series_math() -> None:
    s = [(D1, 100.0), (D2, 120.0), (D3, 90.0)]
    assert normalize(s, 100) == [(D1, 100.0), (D2, 120.0), (D3, 90.0)]
    assert normalize([(D1, 50.0), (D2, 75.0)]) == [(D1, 100.0), (D2, 150.0)]
    assert normalize([]) == [] and normalize([(D1, 0.0)]) == [(D1, 0.0)]
    assert drawdown(s)[-1][1] == pytest.approx(-25.0)
    assert max_drawdown(s) == pytest.approx(-25.0) and max_drawdown([]) == 0.0
    assert total_return(s) == pytest.approx(-10.0) and total_return(s[:1]) is None
    assert "No data" in svg_line_chart({})
    single = svg_line_chart({"x": [(D1, 5.0)]})
    assert "<circle" in single
    dd = svg_line_chart({"p": [(D1, 0.0), (D2, -5.0)]}, zero_line=True)
    assert "<polyline" in dd


def test_dashboard_content_and_escaping(settings: Settings, store: StateStore, clock: Clock) -> None:
    empty = build_dashboard(settings, store, now=clock())
    assert "No equity history yet" in empty and "Content-Security-Policy" in empty and "<script" not in empty

    store.record_equity("IN", "portfolio:paper", D1, 100)
    store.record_equity("IN", "portfolio:paper", D2, 110)
    store.record_equity("IN", "benchmark:NIFTYBEES", D1, 280)
    store.record_equity("IN", "benchmark:NIFTYBEES", D2, 285)
    store.record_positions("IN", D2, [{"symbol": "<script>alert(1)</script>", "quantity": 5, "avg_cost": 1,
                                       "last_price": 2, "market_value": 10, "currency": "INR"}])
    store.record_event("risk", "WARNING", "Risk check breach", market="IN")
    store.record_event("data_quality", "ERROR", "Data quality gate FAILED", market="US",
                       details={"issues": ["SPY missing"]})
    store.acquire_run(run_id="r1", kind="daily", market="IN", session_date=D2, mode="PAPER",
                      stale_after=timedelta(hours=1))
    store.finish_run("r1", SUCCEEDED, summary={"targets": 3, "orders_sent": 2})
    FileKillSwitch.for_paths(settings.paths).engage("<b>halt</b>")

    page = build_dashboard(settings, store, now=clock())
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert "KILL SWITCH ENGAGED" in page and "&lt;b&gt;halt&lt;/b&gt;" in page
    assert "+10.00%" in page and "portfolio:paper" in page and "benchmark:NIFTYBEES" in page
    assert "Drawdown" in page and "SPY missing" in page and "Risk check breach" in page
    assert "targets=3, orders_sent=2" in page and "succeeded" in page
    assert "IST" in page  # display timezone

    target = write_dashboard(settings, store)
    assert target == settings.paths.report_dir / "dashboard.html" and target.read_text(encoding="utf-8")
    assert not target.with_suffix(".tmp").exists()


# --------------------------------------------------------------------------- backup


def _make_state(root: Path) -> Path:
    state = root / "var" / "paper" / "state"
    state.mkdir(parents=True)
    db = StateStore(state / "ops.sqlite")
    db.record_event("info", "INFO", "hello")
    (state / "KILL_SWITCH.json").write_text("{}", encoding="utf-8")
    (state / "ops.sqlite-wal").write_text("junk", encoding="utf-8")
    (state / ".hidden").write_text("x", encoding="utf-8")
    return state


def test_backup_create_verify_restore(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    ledger = tmp_path / "ledger.csv"
    ledger.write_text("a,b\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("x", encoding="utf-8")
    dest = tmp_path / "var" / "backups"
    now = datetime(2026, 11, 7, tzinfo=UTC)
    archive = create_backup([state, ledger, outside, tmp_path / "missing"], dest, home=tmp_path, now=now,
                            label="paper")
    assert archive.name == "trading-backup-paper-20261107T000000Z.zip"
    manifest = verify_backup(archive)
    files = set(manifest["files"])  # type: ignore[arg-type]
    assert files == {"var/paper/state/ops.sqlite", "var/paper/state/KILL_SWITCH.json", "ledger.csv",
                     outside.name}
    assert manifest["missing_sources"] == [str(tmp_path / "missing")]
    with pytest.raises(BackupError, match="already exists"):
        create_backup([state], dest, home=tmp_path, now=now, label="paper")

    target = tmp_path / "restore"
    written = restore_backup(archive, target)
    assert len(written) == 4
    restored = sqlite3.connect(target / "var/paper/state/ops.sqlite")
    assert restored.execute("select message from events").fetchone()[0] == "hello"
    restored.close()
    with pytest.raises(BackupError, match="exists"):
        restore_backup(archive, target)
    assert len(restore_backup(archive, target, overwrite=True)) == 4
    with pytest.raises(BackupError, match="nothing to back up"):
        create_backup([tmp_path / "nope"], dest)
    outside.unlink()


def test_backup_without_home_and_dir_names(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    archive = create_backup([state], tmp_path / "bk")
    assert set(verify_backup(archive)["files"]) == {"state/ops.sqlite", "state/KILL_SWITCH.json"}  # type: ignore[arg-type]


def test_tamper_and_traversal_detection(tmp_path: Path) -> None:
    bad = tmp_path / "trading-backup-x.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("a.txt", "changed")
        zf.writestr("MANIFEST.json", json.dumps({"files": {"a.txt": "0" * 64}}))
    with pytest.raises(BackupError, match="checksum"):
        verify_backup(bad)
    import hashlib
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escape.txt", "x")
        zf.writestr("MANIFEST.json", json.dumps({"files": {"../escape.txt": hashlib.sha256(b"x").hexdigest()}}))
    with pytest.raises(BackupError, match="unsafe path"):
        restore_backup(evil, tmp_path / "t")
    assert not (tmp_path / "escape.txt").exists()


def test_prune_retention(tmp_path: Path) -> None:
    import os
    dest = tmp_path / "bk"
    dest.mkdir()
    now = datetime(2026, 11, 7, tzinfo=UTC)
    for i in range(6):
        p = dest / f"trading-backup-{i}.zip"
        p.write_bytes(b"x")
        ts = (now - timedelta(days=10 * i)).timestamp()
        os.utime(p, (ts, ts))
    removed = prune_backups(dest, keep_last=2, max_age_days=25, now=now)
    assert sorted(p.name for p in removed) == ["trading-backup-3.zip", "trading-backup-4.zip",
                                               "trading-backup-5.zip"]
    assert [p.name for p in list_backups(dest)] == ["trading-backup-0.zip", "trading-backup-1.zip",
                                                    "trading-backup-2.zip"]
    assert prune_backups(dest, keep_last=1, max_age_days=0, now=now + timedelta(days=1))
    assert len(list_backups(dest)) == 1
    with pytest.raises(ValueError):
        prune_backups(dest, keep_last=0, max_age_days=1)
    assert list_backups(tmp_path / "none") == []


def test_prune_hard_cap_wins_over_keep_last(tmp_path: Path) -> None:
    import os
    dest = tmp_path / "bk"
    dest.mkdir()
    now = datetime(2026, 11, 7, tzinfo=UTC)
    for i in range(5):
        p = dest / f"trading-backup-{i}.zip"
        p.write_bytes(b"x")
        ts = (now - timedelta(hours=i)).timestamp()
        os.utime(p, (ts, ts))
    removed = prune_backups(dest, keep_last=14, max_age_days=90, now=now, max_archives=2)
    assert sorted(p.name for p in removed) == ["trading-backup-2.zip", "trading-backup-3.zip",
                                               "trading-backup-4.zip"]
    with pytest.raises(ValueError):
        prune_backups(dest, keep_last=1, max_age_days=1, max_archives=0)


def test_run_backup(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    res = run_backup([state], tmp_path / "bk", keep_last=3, max_age_days=1, home=tmp_path)
    assert res.files == 2 and res.bytes > 0 and res.pruned == ()


# --------------------------------------------------------------------------- CLI


def run_cli(env: dict[str, str], *argv: str, clock: Any = None, factory: Any = None) -> tuple[int, str]:
    out = io.StringIO()
    code = main(list(argv), stdout=out, environ=env, clock=clock, factory=factory)
    return code, out.getvalue()


def test_cli_end_to_end_demo(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    clock = Clock(datetime(2026, 11, 6, 14, 0, tzinfo=UTC))  # Friday 19:30 IST: IN session due
    code, out = run_cli(env, "run-daily", "--market", "IN", "--demo", clock=clock)
    payload = json.loads(out.strip().splitlines()[-1])
    assert code == 0 and payload["status"] == "succeeded" and payload["summary"]["orders_sent"] == 3
    code, out = run_cli(env, "run-daily", "--market", "IN", "--demo", clock=clock)
    assert code == 0 and json.loads(out)["status"] == "skipped"

    # second day to build an equity curve; demo broker state persists across runs
    clock.advance(days=3)  # Monday
    code, out = run_cli(env, "run-daily", "--market", "IN", "--demo", "--date", "2026-11-09", clock=clock)
    assert code == 0 and json.loads(out)["summary"]["orders_planned"] >= 0

    code, out = run_cli(env, "status", "--json", clock=clock)
    status = json.loads(out)
    assert code == 0 and status["markets"]["IN"]["last_run"]["status"] == "succeeded"
    assert status["kill_switch"]["active"] is False and status["health"]["ok"] is True
    code, out = run_cli(env, "status", clock=clock)
    assert "Kill switch: off" in out and "[US] last run: none" in out

    code, out = run_cli(env, "schedule", clock=clock)
    assert "[IN] run at 19:00 Asia/Kolkata after the 15:30 Asia/Kolkata close" in out
    assert "[US] run at 09:00 Asia/Kolkata after the 16:00 America/New_York close" in out and "IST" in out

    dash = tmp_path / "var/paper/reports/dashboard.html"
    assert dash.exists() and "portfolio:paper" in dash.read_text(encoding="utf-8")
    code, out = run_cli(env, "report", "--output", str(tmp_path / "r.html"), "--refresh", "US", "--demo",
                        clock=clock)
    assert code == 0 and (tmp_path / "r.html").exists()

    code, out = run_cli(env, "reconcile", "--market", "IN", "--demo", clock=clock)
    assert code == 0 and json.loads(out)["kind"] == "reconcile"

    # Plain `report` opens the DB read-only (works on read-only mounts).
    import os
    import stat
    db = tmp_path / "var/paper/state/ops.sqlite"
    os.chmod(db, stat.S_IREAD)
    try:
        code, out = run_cli(env, "report", "--output", str(tmp_path / "ro.html"))
        assert code == 0 and "Run history" in (tmp_path / "ro.html").read_text(encoding="utf-8")
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)

    alerts = (tmp_path / "var/paper/logs/alerts.jsonl").read_text(encoding="utf-8")
    assert "Daily summary" in alerts
    log_lines = (tmp_path / "var/paper/logs/trading-system.jsonl").read_text(encoding="utf-8").splitlines()
    assert any(json.loads(line).get("run_id", "").startswith("daily-IN-") for line in log_lines)


def test_cli_kill_switch(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    assert run_cli(env, "kill-switch", "on")[0] == 3
    code, out = run_cli(env, "kill-switch", "on", "--reason", "broker incident")
    assert code == 0 and "ENGAGED" in out
    code, out = run_cli(env, "kill-switch", "status")
    assert json.loads(out)["active"] is True
    clock = Clock(datetime(2026, 11, 6, 11, 0, tzinfo=UTC))
    code, out = run_cli(env, "run-daily", "--market", "IN", "--demo", clock=clock)
    assert code == 2 and json.loads(out)["status"] == "blocked"
    assert run_cli(env, "kill-switch", "off", "--reason", "resolved")[0] == 0
    code, out = run_cli(env, "run-daily", "--market", "IN", "--demo", clock=clock)
    assert code == 0 and json.loads(out)["summary"]["orders_sent"] == 3


def test_cli_config_health_backup_restore(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    code, out = run_cli(env, "config", "show")
    shown = json.loads(out)
    assert code == 0 and shown["environment"] == "paper" and "package:defaults.toml" in shown["sources"]
    assert run_cli(env, "config", "validate")[0] == 0
    bad = {**env, "TS__NOTIFICATIONS__CHANNELS": "email"}
    code, out = run_cli(bad, "config", "validate")
    assert code == 3 and "smtp_host" in out
    assert run_cli(bad, "config", "show")[0] == 3  # structural errors still fail; only secrets are skipped
    assert run_cli({**env, "TS__NOTIFICATIONS__CHANNELS": "webhook"}, "config", "show")[0] == 0

    code, out = run_cli(env, "health")
    assert code == 1 and "no heartbeat" in out
    clock = Clock(datetime.now(UTC))
    run_cli(env, "run-daily", "--market", "IN", "--demo", "--date", "2026-11-06", clock=clock)
    assert run_cli(env, "health", "--max-age-minutes", "10")[0] == 0

    code, out = run_cli(env, "backup", "--keep-last", "2")
    res = json.loads(out)
    assert code == 0 and res["files"] >= 3 and Path(res["archive"]).exists()
    code, out = run_cli(env, "restore", res["archive"], "--target", str(tmp_path / "restored"))
    assert code == 0 and (tmp_path / "restored/var/paper/state/ops.sqlite").exists()
    assert run_cli(env, "restore", res["archive"], "--target", str(tmp_path / "restored"))[0] == 1
    assert run_cli(env, "backup", "--dest", str(tmp_path / "var/paper/state/ops.sqlite"))[0] == 1


def test_cli_requires_factory_and_validates_args(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = base_env(tmp_path)
    code, out = run_cli(env, "run-daily", "--market", "IN")
    assert code == 3 and "components_factory" in out
    code, out = run_cli({**env, "TS__PIPELINE__COMPONENTS_FACTORY": "no.such:factory"}, "run-daily", "--market", "IN")
    assert code == 3 and "cannot import" in out
    code, out = run_cli({**env, "TS__LOGGING__LEVLE": "x"}, "status")
    assert code == 3 and "configuration error" in out
    with pytest.raises(SystemExit):
        run_cli(env, "run-daily", "--market", "JP")
    with pytest.raises(SystemExit):
        run_cli(env, "run-daily", "--market", "IN", "--date", "06-11-2026")
    assert "market must be IN or US" in capsys.readouterr().err


def test_cli_configured_factory_and_live_guard(tmp_path: Path) -> None:
    env = base_env(tmp_path, TS__PIPELINE__COMPONENTS_FACTORY="trading_system.ops.testing:demo_components")
    clock = Clock(datetime(2026, 11, 6, 11, 0, tzinfo=UTC))
    code, out = run_cli(env, "run-daily", "--market", "IN", "--dry-run", clock=clock)
    assert code == 0 and json.loads(out)["summary"]["dry_run"] is True
    code, out = run_cli(env, "--env", "sandbox", "run-daily", "--market", "IN", clock=clock)
    assert code == 1 and "paper or backtest" in json.loads(out)["reason"]
    assert run_cli(env, "--env", "live", "status")[0] == 0  # read-only commands work without live auth
    assert run_cli(env, "--env", "live", "run-daily", "--market", "IN")[0] == 3


def test_cli_scheduler_once(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    clock = Clock(datetime(2026, 11, 6, 14, 0, tzinfo=UTC))  # Fri 19:30 IST: IN Friday due, US not yet
    assert run_cli(env, "scheduler", "--once", "--demo", clock=clock)[0] == 0
    store = StateStore(tmp_path / "var/paper/state/ops.sqlite")
    assert {(r.market, r.status) for r in store.recent_runs()} == {("IN", "succeeded")}
    clock.now = datetime(2026, 11, 7, 3, 35, tzinfo=UTC)  # Sat 09:05 IST: US Friday due (closed 02:30 IST)
    assert run_cli(env, "scheduler", "--once", "--demo", clock=clock)[0] == 0
    assert run_cli(env, "scheduler", "--once", "--demo", clock=clock)[0] == 0  # idempotent
    assert sorted((r.market, r.session_date, r.status) for r in store.recent_runs()) == [
        ("IN", "2026-11-06", "succeeded"), ("US", "2026-11-06", "succeeded")]
    code, out = run_cli(env, "status", "--json", clock=clock)
    assert code == 0 and json.loads(out)["scheduler"]["last_tick"] == clock.now.isoformat()


def test_cli_scheduler_once_exit_code_reflects_blocked_run(tmp_path: Path) -> None:
    """Review finding: the OS timer's tick always exited 0, hiding failed/blocked runs."""
    env = base_env(tmp_path)
    clock = Clock(datetime(2026, 11, 6, 14, 0, tzinfo=UTC))  # Fri 19:30 IST: IN Friday due
    assert run_cli(env, "kill-switch", "on", "--reason", "operator halt for test")[0] == 0
    code, _ = run_cli(env, "scheduler", "--once", "--demo", clock=clock)
    store = StateStore(tmp_path / "var/paper/state/ops.sqlite")
    assert {(r.market, r.status) for r in store.recent_runs()} == {("IN", "blocked")}
    assert code == 2


def test_python_dash_m_entrypoint(tmp_path: Path) -> None:
    import subprocess
    import sys
    env = {**base_env(tmp_path), "PATH": "", "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}
    proc = subprocess.run([sys.executable, "-m", "trading_system", "config", "validate"], capture_output=True,
                          text=True, env=env, cwd=Path(__file__).resolve().parents[2], timeout=60, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "configuration OK (paper)" in proc.stdout


def test_cli_kill_switch_works_without_unrelated_secrets(tmp_path: Path) -> None:
    env = base_env(tmp_path, TS__NOTIFICATIONS__CHANNELS="file,webhook")
    code, out = run_cli(env, "kill-switch", "on", "--reason", "emergency")
    assert code == 0 and "ENGAGED" in out
    assert "Kill switch ENGAGED" in (tmp_path / "var/paper/logs/alerts.jsonl").read_text(encoding="utf-8")
    assert run_cli(env, "status")[0] == 0
    assert run_cli(env, "run-daily", "--market", "IN", "--demo")[0] == 3  # trading still needs secrets
    cfg = tmp_path / "live.toml"
    cfg.write_text("[trading]\nallow_live = true\n", encoding="utf-8")
    live = base_env(tmp_path)
    code, out = run_cli(live, "--env", "live", "--config", str(cfg), "kill-switch", "on", "--reason", "stop")
    assert code == 0
    assert FileKillSwitch(tmp_path / "var/live/state/KILL_SWITCH.json").is_active()
    assert run_cli(live, "--env", "live", "kill-switch", "on", "--reason", "no allow_live needed")[0] == 0
    assert run_cli(live, "--env", "live", "--config", str(cfg), "run-daily", "--market", "IN", "--demo")[0] == 3
