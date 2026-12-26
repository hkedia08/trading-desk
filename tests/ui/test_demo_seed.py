"""Offline tests for the synthetic demo generator and ``python -m trading_system demo``."""

from __future__ import annotations

import io
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from trading_system.core.layout import StateLayout
from trading_system.ops import cli
from trading_system.ops.config import load_settings
from trading_system.ui import LOOPBACK_HOST, server
from trading_system.ui.app import NAV, create_app
from trading_system.ui.config import UiConfig
from trading_system.ui.demo_seed import seed_demo_state
from trading_system.ui.healthcheck import probe_host

FIXED_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
ALL_ROUTES = [path for _, path, _, _ in NAV] + ["/healthz"]


def _demo_config(tmp_path: Path, *, now: datetime = FIXED_NOW) -> tuple[UiConfig, Any]:
    demo = seed_demo_state(tmp_path / "var" / "demo", now=now)
    settings = load_settings("paper", environ={"TS_HOME": str(tmp_path)}, validate_secrets=False)
    cfg = UiConfig(
        environment="demo",
        mode="PAPER",
        state_dir=demo.state_dir,
        report_dir=demo.report_dir,
        research_dir=demo.research_dir,
        markets=("IN", "US"),
        benchmarks={"IN": "NIFTYBEES", "US": "SPY"},
        heartbeat_file=demo.state_dir / "heartbeat.json",
        settings=settings,
        state_label="synthetic demo",
        research_label="synthetic demo",
        snapshot_at=demo.snapshot_at,
    )
    return cfg, demo


def test_seed_demo_state_creates_valid_layout_and_is_idempotent(tmp_path: Path) -> None:
    paper_dir = tmp_path / "var" / "paper"
    demo_dir = tmp_path / "var" / "demo"

    first = seed_demo_state(demo_dir, now=FIXED_NOW)
    assert first.seeded is True
    assert not paper_dir.exists(), "demo seeder must never create or touch var/paper"

    layout = StateLayout(first.state_dir, first.report_dir)
    for expected in (
        layout.ops_db,
        layout.market_data_db,
        layout.kill_switch_file,
        layout.kill_switch_audit_file,
        layout.heartbeat_file,
        layout.maintenance_file,
        layout.market("IN").oms_db,
        layout.market("IN").broker_db,
        layout.market("IN").risk_state,
        layout.market("IN").risk_audit_log,
        layout.market("US").oms_db,
        layout.market("US").broker_db,
        layout.market("US").risk_state,
        layout.market("US").risk_audit_log,
    ):
        assert expected.is_file(), f"missing {expected}"

    for key in ("india-forward", "india-forward-v4", "india-forward-lv", "us-forward"):
        assert (first.research_dir / key / "active.json").is_file()
        assert list((first.research_dir / key / "versions").glob("*/daily.csv"))
        assert list((first.research_dir / key / "versions").glob("*/cumulative.csv"))
        assert list((first.research_dir / key / "reports").glob("*.md"))

    ops_mtime = layout.ops_db.stat().st_mtime_ns
    second = seed_demo_state(demo_dir, now=FIXED_NOW)
    assert second.seeded is False
    assert layout.ops_db.stat().st_mtime_ns == ops_mtime

    rebuilt = seed_demo_state(demo_dir, force=True, now=FIXED_NOW)
    assert rebuilt.seeded is True


def test_seed_demo_state_refuses_var_paper(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="var/paper"):
        seed_demo_state(tmp_path / "var" / "paper", now=FIXED_NOW)
    with pytest.raises(ValueError, match="var/paper"):
        seed_demo_state(tmp_path / "var" / "paper" / "nested", now=FIXED_NOW)


def test_demo_calendar_ignores_paper_calendar_overlay(tmp_path: Path) -> None:
    from trading_system.core.models import Market
    from trading_system.data.calendar_sync import NYSE, CalendarStore
    from trading_system.ui.production import Production

    start = datetime(2026, 12, 8, 14, 0, tzinfo=UTC)
    closure = date(2026, 12, 9)

    def us_sessions(root: Path) -> list[date]:
        cfg, _ = _demo_config(root, now=start)
        cal = Production(cfg, clock=lambda: start).load_calendar()
        return [d for d in (date(2026, 12, 7) + timedelta(days=i) for i in range(5))
                if cal.is_trading_day(Market.US, d)]

    baseline = us_sessions(tmp_path / "clean")
    assert closure in baseline

    overlaid = tmp_path / "overlaid"
    paper_state = load_settings("paper", environ={"TS_HOME": str(overlaid)}, validate_secrets=False).paths.state_dir
    CalendarStore(paper_state).save(NYSE, {"extra_closures": {closure.isoformat(): {"description": "paper-only"}}},
                                    now=start)
    assert us_sessions(overlaid) == baseline


def test_demo_lab_initial_run_ends_at_the_fixed_snapshot_not_the_wall_clock(tmp_path: Path) -> None:
    cfg, _ = _demo_config(tmp_path)
    app = create_app(cfg, clock=lambda: FIXED_NOW)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        initial = client.get("/api/lab").json()["initial"]
    # FIXED_NOW is Saturday 2026-11-28 (IST), so the synthetic series ends on Friday 2026-11-27.
    assert str(initial["end_date"]).startswith("2026-11-27")


def test_all_demo_routes_render_rich_charts_and_stay_read_only(tmp_path: Path) -> None:
    cfg, _ = _demo_config(tmp_path)
    app = create_app(cfg, clock=lambda: FIXED_NOW)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for route in ALL_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
            if route == "/healthz":
                body = resp.json()
                assert body["ok"] is True and body["read_only"] is True and body["environment"] == "demo"
                continue
            html = resp.text
            assert "page could not be built" not in html, route
            assert "Some data is unavailable or degraded" not in html, route
            assert "READ-ONLY" in html, route
            if route == "/":
                assert "YOUR ACTUAL HOLDINGS" in html and "PAPER·DEMO" not in html
                assert "state synthetic demo" not in html
            else:
                assert "PAPER·DEMO" in html, route
                assert "state synthetic demo" in html and "research synthetic demo" in html, route
            assert str(tmp_path) not in html, f"host path leaked on {route}"
            m = re.search(r'<script type="application/json" id="charts-data">(.*?)</script>', html, re.S)
            assert m is not None, route
            json.loads(m.group(1))

        # Strictly read-only: mutating HTTP methods must still return 405
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert client.request(method, "/").status_code == 405
            assert client.request(method, "/orders").status_code == 405

        # Rich data checks across JSON APIs
        ov = client.get("/api/overview").json()
        assert ov["issues"] == []
        assert len(ov["markets"]) == 2
        assert len(ov["charts"]["ov-IN"]["series"][0]["data"]) >= 60
        assert len(ov["charts"]["ov-US"]["series"][0]["data"]) >= 60
        assert len(ov["blotter"]) >= 10
        assert all(j["ok"] for j in ov["maintenance"])
        assert ov["chrome"]["health"]["ok"] is True
        assert ov["chrome"]["kill_switch"]["active"] is False

        pos = client.get("/api/positions").json()
        in_acct, us_acct = pos["accounts"]
        assert in_acct["exists"] and len(in_acct["positions"]) == 17
        assert us_acct["exists"] and [p["symbol"] for p in us_acct["positions"]] == ["SPY"]

        risk = client.get("/api/risk").json()
        r_in, r_us = risk["markets"]
        assert len(r_in["rejected"]) >= 1 and len(r_in["adjusted"]) >= 1
        assert len(r_in["skipped"]) >= 2
        assert r_in["sources"]["by_source"]["nse_official"] > 0
        assert r_us["sources"]["by_source"]["yahoo"] > 0

        res = client.get("/api/research").json()
        assert res["issues"] == []
        assert all(f["exists"] and f["series"] and f["latest_report"] for f in res["forward"])
        assert len(res["backtests"]) == 3


def test_ui_stays_loopback_only_while_demo_public_supports_custom_hosts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import uvicorn

    recorded: list[dict[str, Any]] = []

    class FakeServer:
        def __init__(self, config: Any) -> None:
            recorded.append({
                "host": config.host,
                "port": config.port,
                "proxy_headers": config.proxy_headers,
                "app": config.app,
            })
            self.started = True

        def run(self) -> None:
            pass

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(server, "port_available", lambda port, host=LOOPBACK_HOST: True)

    # 1. `ui` ignores TS_DEMO_PUBLIC and PORT and stays strictly 127.0.0.1
    out = io.StringIO()
    code = cli.main(
        ["ui", "--no-browser", "--port", "8791"],
        stdout=out,
        environ={"TS_HOME": str(tmp_path), "TS_DEMO_PUBLIC": "1", "PORT": "9999"},
    )
    assert code == 0
    assert recorded[-1]["host"] == "127.0.0.1"
    assert recorded[-1]["port"] == 8791
    assert recorded[-1]["proxy_headers"] is False
    with TestClient(recorded[-1]["app"], base_url="http://127.0.0.1") as c:
        assert c.get("/", headers={"host": "demo.example.com"}).status_code == 400

    # 2. `demo` defaults to 127.0.0.1 locally
    out = io.StringIO()
    code = cli.main(
        ["demo", "--no-browser", "--port", "8792", "--dir", str(tmp_path / "d1")],
        stdout=out,
        clock=lambda: FIXED_NOW,
        environ={"TS_HOME": str(tmp_path)},
    )
    assert code == 0
    assert recorded[-1]["host"] == "127.0.0.1"
    assert recorded[-1]["port"] == 8792
    assert recorded[-1]["proxy_headers"] is False
    with TestClient(recorded[-1]["app"], base_url="http://127.0.0.1") as c:
        assert c.get("/", headers={"host": "demo.example.com"}).status_code == 400

    # 3. `demo --public-demo` (or TS_DEMO_PUBLIC=1) binds 0.0.0.0, honors $PORT and TS_ALLOWED_HOSTS
    out = io.StringIO()
    code = cli.main(
        ["demo", "--no-browser", "--dir", str(tmp_path / "d2")],
        stdout=out,
        clock=lambda: FIXED_NOW,
        environ={
            "TS_HOME": str(tmp_path),
            "TS_DEMO_PUBLIC": "1",
            "PORT": "10000",
            "TS_ALLOWED_HOSTS": "trading-desk.onrender.com,localhost",
        },
    )
    assert code == 0
    assert recorded[-1]["host"] == "0.0.0.0"  # noqa: S104 - verifying opt-in public demo bind
    assert recorded[-1]["port"] == 10000
    assert recorded[-1]["proxy_headers"] is True
    with TestClient(recorded[-1]["app"], base_url="http://trading-desk.onrender.com") as c:
        assert c.get("/healthz", headers={"host": "trading-desk.onrender.com"}).status_code == 200
        assert c.get("/healthz", headers={"host": "evil.example"}).status_code == 400
        assert c.post("/").status_code == 405
        # Container HEALTHCHECK probes loopback with an allowed Host: healthy even with pinned TS_ALLOWED_HOSTS.
        pinned = {"TS_ALLOWED_HOSTS": "trading-desk.onrender.com,localhost"}
        assert c.get("/healthz", headers={"host": probe_host(pinned)}).status_code == 200
        assert c.get("/healthz", headers={"host": "127.0.0.1"}).status_code == 400
    assert probe_host({}) == "127.0.0.1" and probe_host({"TS_ALLOWED_HOSTS": "*"}) == "127.0.0.1"
    assert probe_host({"TS_ALLOWED_HOSTS": " *.example.com , "}) == "healthcheck.example.com"
    dockerfile = (Path(__file__).resolve().parents[2] / "deploy" / "demo" / "Dockerfile").read_text(encoding="utf-8")
    assert '"-m", "trading_system.ui.healthcheck"' in dockerfile.split("HEALTHCHECK", 1)[1]

    # 4. `demo` refuses var/paper with exit code 3
    out = io.StringIO()
    code = cli.main(
        ["demo", "--no-browser", "--dir", str(tmp_path / "var" / "paper")],
        stdout=out,
        environ={"TS_HOME": str(tmp_path)},
    )
    assert code == 3
    assert "var/paper" in out.getvalue()
