"""Tests for the side-effect-free state/report layout helper."""

from __future__ import annotations

from pathlib import Path

from trading_system.app.action_review import review_path
from trading_system.core.layout import MarketLayout, StateLayout
from trading_system.core.models import Market
from trading_system.ui.production import UiConfig


def test_state_layout_is_side_effect_free_and_consistent(tmp_path: Path) -> None:
    state_dir = tmp_path / "does-not-exist" / "state"
    report_dir = tmp_path / "does-not-exist" / "reports"
    layout = StateLayout(state_dir, report_dir)

    assert layout.ops_db == state_dir / "ops.sqlite"
    assert layout.market_data_db == state_dir / "market_data.sqlite"
    assert layout.kill_switch_file == state_dir / "KILL_SWITCH.json"
    assert layout.kill_switch_flag_file == state_dir / "KILL"
    assert layout.kill_switch_audit_file == state_dir / "kill_switch_audit.jsonl"
    assert layout.heartbeat_file == state_dir / "heartbeat.json"
    assert layout.maintenance_file == state_dir / "maintenance.json"
    assert layout.missed_runs_file == state_dir / "missed_runs.json"
    assert layout.calendars_dir == state_dir / "calendars"
    assert layout.reference_dir == state_dir / "reference"
    assert layout.reference_db == state_dir / "reference" / "reference.sqlite"
    assert layout.universe_dir(Market.IN) == state_dir / "universe" / "IN"
    assert layout.statements_dir(Market.US) == report_dir / "statements" / "US"

    in_layout = layout.market(Market.IN)
    assert isinstance(in_layout, MarketLayout)
    assert in_layout == layout.market("IN")
    assert in_layout.broker_db == state_dir / "markets" / "IN" / "paper_broker.sqlite"
    assert in_layout.oms_db == state_dir / "markets" / "IN" / "oms.sqlite"
    assert in_layout.oms_audit_log == state_dir / "markets" / "IN" / "oms_audit.jsonl"
    assert in_layout.risk_dir == state_dir / "markets" / "IN" / "risk"
    assert in_layout.risk_state == state_dir / "markets" / "IN" / "risk" / "state.json"
    assert in_layout.risk_audit_log == state_dir / "markets" / "IN" / "risk" / "audit.jsonl"
    assert in_layout.frozen_registry == state_dir / "markets" / "IN" / "frozen.json"
    assert in_layout.corporate_action_review == review_path(state_dir, Market.IN)

    # Reading paths never creates directories.
    assert not state_dir.exists()
    assert not report_dir.exists()


def test_ui_config_delegates_to_state_layout(tmp_path: Path) -> None:
    cfg = UiConfig(
        environment="paper", mode="PAPER",
        state_dir=tmp_path / "state", report_dir=tmp_path / "reports", research_dir=tmp_path / "research",
    )
    layout = cfg.layout
    assert cfg.ops_db == layout.ops_db
    assert cfg.market_data_db == layout.market_data_db
    assert cfg.market_dir("IN") == layout.market("IN").root
    assert cfg.oms_db("IN") == layout.market("IN").oms_db
    assert cfg.broker_db("IN") == layout.market("IN").broker_db
    assert cfg.risk_dir("IN") == layout.market("IN").risk_dir
    assert cfg.statements_dir("US") == layout.statements_dir("US")
