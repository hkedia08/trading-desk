"""``status`` while a scheduler tick/run is in progress (production showed "Last tick: never" mid-run)."""

from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from trading_system.ops.cli import main
from trading_system.ops.config import load_settings
from trading_system.ops.killswitch import Heartbeat
from trading_system.ops.state import StateStore

from .conftest import Clock, base_env

T0 = datetime(2026, 11, 8, 20, 0, tzinfo=UTC)   # 01:30 IST: last completed tick
T1 = datetime(2026, 11, 8, 20, 15, tzinfo=UTC)  # 01:45 IST: current tick started


def test_heartbeat_beats_keep_the_last_completed_tick(tmp_path: Path) -> None:
    clock = Clock(T0)
    hb = Heartbeat(tmp_path / "hb.json", clock=clock)
    hb.beat("scheduler-idle", last_tick=T0.isoformat(), next_runs={"IN": "x"})
    clock.now = T1
    hb.beat("scheduler-tick", tick_started=T1.isoformat())
    hb.beat("running", run_id="r1", market="IN", step="strategy_targets")
    data = hb.read()
    assert data is not None
    assert data["status"] == "running" and data["step"] == "strategy_targets"
    assert data["last_tick"] == T0.isoformat() and data["tick_started"] == T1.isoformat()
    assert data["next_runs"] == {"IN": "x"}
    hb.beat("scheduler-idle", last_tick=T1.isoformat())
    assert hb.read()["last_tick"] == T1.isoformat()  # type: ignore[index]


def test_status_shows_last_completed_tick_and_the_run_in_progress(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    settings = load_settings("paper", environ=env)
    clock = Clock(T1 + timedelta(minutes=3))
    store = StateStore(settings.paths.state_db, clock=clock)
    lock = store.acquire_run(run_id="daily-IN-20261108T201956Z-5f61ba57", kind="daily", market="IN",
                             session_date=date(2026, 11, 8), mode="PAPER", stale_after=timedelta(hours=2),
                             force=False)
    assert lock.acquired
    hb = Heartbeat(settings.heartbeat_file, clock=clock)
    hb.beat("scheduler-idle", last_tick=T0.isoformat())
    hb.beat("scheduler-tick", tick_started=T1.isoformat())
    hb.beat("running", run_id="daily-IN-20261108T201956Z-5f61ba57", market="IN", step="strategy_targets")

    out = io.StringIO()
    assert main(["status"], stdout=out, environ=env, clock=clock) == 0
    text = out.getvalue()
    assert "never" not in text.split("Last tick:")[1].splitlines()[0]
    assert "Last tick:   2026-11-09 01:30 IST (completed); tick in progress since 2026-11-09 01:45 IST" in text
    assert ("RUN IN PROGRESS: [IN] daily session=2026-11-08 (daily-IN-20261108T201956Z-5f61ba57)" in text
            and "step strategy_targets" in text), text

    out = io.StringIO()
    assert main(["status", "--json"], stdout=out, environ=env, clock=clock) == 0
    data = json.loads(out.getvalue())
    assert data["scheduler"]["tick_in_progress"] is True
    assert data["scheduler"]["last_tick"] == T0.isoformat()
    assert [r["market"] for r in data["runs_in_progress"]] == ["IN"]

    store.finish_run("daily-IN-20261108T201956Z-5f61ba57", "succeeded", summary={})
    hb.beat("scheduler-idle", last_tick=clock.now.isoformat())
    out = io.StringIO()
    main(["status"], stdout=out, environ=env, clock=clock)
    assert "RUN IN PROGRESS" not in out.getvalue() and "tick in progress" not in out.getvalue()
