"""Self-health maintenance jobs (backup, disk space, heartbeat), the job runner and the ``maintenance`` CLI."""

from __future__ import annotations

import io
import json
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from trading_system.app.jobs import health
from trading_system.ops import maintenance as mt
from trading_system.ops.cli import main
from trading_system.ops.config import ConfigError, Settings, load_settings
from trading_system.ops.maintenance import JobContext, MaintenanceJob, load_state, run_due_jobs
from trading_system.ops.notify import AlertManager, MemoryNotifier
from trading_system.ops.orchestrator import Scheduler

from .conftest import Clock, base_env

NOW = datetime(2026, 11, 7, 3, 0, tzinfo=UTC)
Usage = namedtuple("Usage", "total used free")


def ctx(settings: Settings, alerts: AlertManager, now: datetime = NOW) -> JobContext:
    settings.paths.state_dir.mkdir(parents=True, exist_ok=True)
    return JobContext(settings, alerts, now, settings.paths.state_dir)


def run_cli(env: dict[str, str], *argv: str, clock: Any = None) -> tuple[int, str]:
    out = io.StringIO()
    return main(list(argv), stdout=out, environ=env, clock=clock), out.getvalue()


def test_failing_job_alerts_once_per_streak_then_daily_and_on_recovery(settings: Settings, alerts: AlertManager,
                                                                       notifier: MemoryNotifier) -> None:
    calls = {"fail": True}

    def flaky(c: JobContext) -> dict[str, Any]:
        if calls["fail"]:
            raise OSError("source down")
        return {"rows": 1}

    jobs = {"flaky": MaintenanceJob("flaky", timedelta(hours=1), flaky)}
    titles = lambda: [t for _, t, _ in notifier.messages if "flaky" in t]
    for minutes in (0, 15, 30, 45):  # retried every tick, alerted once
        assert run_due_jobs(ctx(settings, alerts, NOW + timedelta(minutes=minutes)), jobs)["flaky"]["ok"] is False
    assert len(titles()) == 1 and load_state(settings.paths.state_dir)["flaky"]["failures"] == 4
    run_due_jobs(ctx(settings, alerts, NOW + timedelta(hours=24, minutes=1)), jobs)
    assert len(titles()) == 2  # reminder after 24 h
    calls["fail"] = False
    res = run_due_jobs(ctx(settings, alerts, NOW + timedelta(hours=25)), jobs)
    assert res["flaky"] == {"ok": True, "rows": 1}
    assert "recovered" in titles()[-1] and load_state(settings.paths.state_dir)["flaky"]["failures"] == 0
    assert run_due_jobs(ctx(settings, alerts, NOW + timedelta(hours=25, minutes=15)), jobs) == {}  # not due


def test_backup_job_creates_rotating_archives_and_alerts_on_failure(settings: Settings, alerts: AlertManager,
                                                                    notifier: MemoryNotifier) -> None:
    settings.paths.state_dir.mkdir(parents=True, exist_ok=True)
    (settings.paths.state_dir / "note.txt").write_text("x", encoding="utf-8")
    jobs = {"backup": mt.discover_jobs()["backup"]}
    res = run_due_jobs(ctx(settings, alerts), jobs)["backup"]
    assert res["ok"] and Path(res["archive"]).exists() and res["archive"].startswith(str(settings.paths.backup_dir))
    assert run_due_jobs(ctx(settings, alerts, NOW + timedelta(hours=1)), jobs) == {}  # daily cadence
    broken = settings.paths.backup_dir
    for p in broken.iterdir():
        p.unlink()
    broken.rmdir()
    broken.write_text("not a directory", encoding="utf-8")
    res = run_due_jobs(ctx(settings, alerts, NOW + timedelta(days=1)), jobs)["backup"]
    assert res["ok"] is False
    assert any(level == "ERROR" and "backup failed" in t for level, t, _ in notifier.messages)


def test_disk_space_alerts_below_threshold(settings: Settings, alerts: AlertManager, notifier: MemoryNotifier,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: Usage(100 * 1024**3, 0, 5 * 1024**3))
    assert health.check_disk_space(ctx(settings, alerts)) == {"free_gb": 5.0, "threshold_gb": 2.0, "low": False}
    assert notifier.messages == []
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: Usage(100 * 1024**3, 0, int(1.5 * 1024**3)))
    assert health.check_disk_space(ctx(settings, alerts))["low"] is True
    level, title, _ = notifier.messages[-1]
    assert level == "WARNING" and "Low disk space: 1.5 GB free" in title


def test_daily_heartbeat_summary(settings: Settings, alerts: AlertManager, notifier: MemoryNotifier) -> None:
    out = health.daily_heartbeat(ctx(settings, alerts))
    assert out["kill_switch"] is False
    level, title, body = notifier.messages[-1]
    assert level == "INFO" and "Daily heartbeat" in title
    # Saturday 08:30 IST: next IN run is the Sunday Muhurat session; Friday's U.S. run is at 09:00 IST.
    assert "[IN] last run: none; next: session 2026-11-08 at 2026-11-08 19:00 IST" in body
    assert "[US] last run: none; next: session 2026-11-06 at 2026-11-07 09:00 IST" in body


def test_builtin_jobs_registered_with_cadence() -> None:
    jobs = mt.discover_jobs()
    expected = {"missed_runs": timedelta(hours=1), "backup": timedelta(days=1), "disk_space": timedelta(days=1),
                "daily_heartbeat": timedelta(days=1)}
    for name, interval in expected.items():
        assert jobs[name].interval == interval and jobs[name].description


def test_discovery_survives_broken_load_all(monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_system.app import jobs as jobs_pkg

    def boom() -> None:
        raise ImportError("a job module is broken")

    monkeypatch.setattr(jobs_pkg, "load_all", boom)
    assert "missed_runs" in mt.discover_jobs()


def test_select_jobs_skip_and_unknown(tmp_path: Path) -> None:
    s = load_settings("paper", environ=base_env(tmp_path, TS__MAINTENANCE__SKIP_JOBS="backup,daily_heartbeat"))
    jobs = mt.discover_jobs()
    selected = mt.select_jobs(s, jobs)
    assert "backup" not in selected and "daily_heartbeat" not in selected and "disk_space" in selected
    assert list(mt.select_jobs(s, jobs, ["backup"])) == ["backup"]  # explicit request wins
    with pytest.raises(KeyError, match="unknown maintenance job"):
        mt.select_jobs(s, jobs, ["nope"])


def test_health_config_validation(tmp_path: Path) -> None:
    s = load_settings("paper", environ=base_env(tmp_path, TS__HEALTH__MIN_FREE_GB="0.5"))
    assert s.health_min_free_gb == 0.5 and s.maintenance_enabled is False
    with pytest.raises(ConfigError, match="min_free_gb"):
        load_settings("paper", environ=base_env(tmp_path), overrides={"health": {"min_free_gb": -1}})
    assert load_settings("paper", environ={"TS_HOME": str(tmp_path), "TS__SECRETS__USE_KEYRING": "false"}
                         ).maintenance_enabled is True


def test_scheduler_tick_runs_maintenance_and_survives_failures(make_orchestrator: Any, notifier: MemoryNotifier
                                                               ) -> None:
    seen: list[datetime] = []

    def runner(now: datetime) -> dict[str, Any]:
        seen.append(now)
        return {"x": {"ok": True}}

    orch = make_orchestrator()
    sched = Scheduler(orch, poll_seconds=60, maintenance=True, maintenance_runner=runner)
    sched.tick()
    assert seen == [orch.clock()] and orch.heartbeat.read()["maintenance_ran"] == {"x": True}

    def explode(now: datetime) -> dict[str, Any]:
        raise RuntimeError("state dir unwritable")

    broken = Scheduler(orch, poll_seconds=60, maintenance=True, maintenance_runner=explode)
    assert broken.tick() is not None
    assert any("maintenance" in t for _, t, _ in notifier.messages)
    assert Scheduler(orch, poll_seconds=60).maintenance is False  # hermetic test config disables it


def test_cli_maintenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = base_env(tmp_path)
    clock = Clock(NOW)
    code, out = run_cli(env, "maintenance", "--list", clock=clock)
    listed = {json.loads(line)["job"]: json.loads(line) for line in out.splitlines()}
    assert code == 0 and {"missed_runs", "backup", "disk_space", "daily_heartbeat"} <= set(listed)
    assert listed["backup"]["due"] is True and listed["backup"]["last_success"] is None

    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: Usage(10 * 1024**3, 0, 9 * 1024**3))
    code, out = run_cli(env, "maintenance", "--job", "disk_space", "--job", "backup", clock=clock)
    res = json.loads(out)
    assert code == 0 and res["disk_space"]["free_gb"] == 9.0 and res["backup"]["ok"] is True
    code, out = run_cli(env, "maintenance", "--job", "nope", clock=clock)
    assert code == 3 and "unknown maintenance job" in out

    def broken(p: Any) -> Any:
        raise OSError("volume gone")

    monkeypatch.setattr(health.shutil, "disk_usage", broken)
    code, out = run_cli(env, "maintenance", "--job", "disk_space", clock=clock)
    assert code == 1 and json.loads(out)["disk_space"]["ok"] is False

    code, out = run_cli(env, "status", "--json", clock=clock)
    status = json.loads(out)
    assert code == 0 and status["maintenance"]["disk_space"]["failures"] == 1
    assert status["maintenance"]["backup"]["last_success"] == NOW.isoformat()
    code, out = run_cli(env, "status", clock=clock)
    assert "Last tick:   none completed yet" in out
    assert "[job] disk_space: last ok 2026-11-07 08:30 IST; FAILING (1x)" in out


def test_state_save_failure_does_not_stop_remaining_jobs(settings: Settings, alerts: AlertManager,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    real_save = mt.save_state
    calls = {"n": 0}

    def flaky_save(state_dir: Path, state: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(32, "file in use by another process")
        real_save(state_dir, state)

    monkeypatch.setattr(mt, "save_state", flaky_save)
    jobs = {n: MaintenanceJob(n, timedelta(hours=1), lambda c, n=n: ran.append(n) or {}) for n in ("a", "b")}
    res = run_due_jobs(ctx(settings, alerts), jobs)
    assert ran == ["a", "b"] and res["a"]["ok"] and res["b"]["ok"]
    assert set(load_state(settings.paths.state_dir)) >= {"a", "b"}


def test_replace_with_retry_survives_a_briefly_locked_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from trading_system.core import fsutil
    from trading_system.ops.killswitch import atomic_write_json

    real_replace, attempts = os.replace, {"n": 0}

    def locked_twice(src: Any, dst: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError(13, "Access is denied")  # WinError 5: a reader holds the target
        real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", locked_twice)
    monkeypatch.setattr(fsutil.time, "sleep", lambda _: None)
    target = tmp_path / "maintenance.json"
    atomic_write_json(target, {"ok": True})
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True} and attempts["n"] == 3
    attempts["n"] = -100  # locked for good: the last error surfaces and no temp file is left behind
    with pytest.raises(PermissionError):
        atomic_write_json(target, {"ok": False})
    assert [p.name for p in tmp_path.iterdir()] == ["maintenance.json"]
