"""Side-effect-free state and report filesystem layout shared across packages.

Single source of truth for on-disk filenames under ``var/<env>/state/`` and
``var/<env>/reports/``. Nothing in this module creates directories or touches the
filesystem, so read-only surfaces (the web dashboard, status checks, dry runs)
can compute paths safely alongside write paths (app factory, ops, jobs).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .models import Market

OPS_DB_NAME = "ops.sqlite"
MARKET_DATA_DB_NAME = "market_data.sqlite"
KILL_SWITCH_NAME = "KILL_SWITCH.json"
KILL_SWITCH_FLAG_NAME = "KILL"
KILL_SWITCH_AUDIT_NAME = "kill_switch_audit.jsonl"
HEARTBEAT_NAME = "heartbeat.json"
MAINTENANCE_NAME = "maintenance.json"
MISSED_RUNS_NAME = "missed_runs.json"

PAPER_BROKER_DB_NAME = "paper_broker.sqlite"
OMS_DB_NAME = "oms.sqlite"
OMS_AUDIT_LOG_NAME = "oms_audit.jsonl"
RISK_DIR_NAME = "risk"
RISK_STATE_NAME = "state.json"
RISK_AUDIT_LOG_NAME = "audit.jsonl"
FROZEN_REGISTRY_NAME = "frozen.json"
CORPORATE_ACTION_REVIEW_NAME = "corporate_action_review.json"
REFERENCE_DB_NAME = "reference.sqlite"


def _market_key(market: Market | str) -> str:
    return market.value if isinstance(market, Market) else str(market)


@dataclass(frozen=True)
class MarketLayout:
    """Paths for a single market under ``<state_dir>/markets/<M>/``."""

    root: Path

    @property
    def broker_db(self) -> Path:
        return self.root / PAPER_BROKER_DB_NAME

    @property
    def oms_db(self) -> Path:
        return self.root / OMS_DB_NAME

    @property
    def oms_audit_log(self) -> Path:
        return self.root / OMS_AUDIT_LOG_NAME

    @property
    def risk_dir(self) -> Path:
        return self.root / RISK_DIR_NAME

    @property
    def risk_state(self) -> Path:
        return self.risk_dir / RISK_STATE_NAME

    @property
    def risk_audit_log(self) -> Path:
        return self.risk_dir / RISK_AUDIT_LOG_NAME

    @property
    def frozen_registry(self) -> Path:
        return self.root / FROZEN_REGISTRY_NAME

    @property
    def corporate_action_review(self) -> Path:
        return self.root / CORPORATE_ACTION_REVIEW_NAME


@dataclass(frozen=True)
class StateLayout:
    """Paths rooted at ``state_dir`` (and optionally ``report_dir`` for statements)."""

    state_dir: Path
    report_dir: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "state_dir", Path(self.state_dir))
        if self.report_dir is not None:
            object.__setattr__(self, "report_dir", Path(self.report_dir))

    @property
    def ops_db(self) -> Path:
        return self.state_dir / OPS_DB_NAME

    @property
    def market_data_db(self) -> Path:
        return self.state_dir / MARKET_DATA_DB_NAME

    @property
    def kill_switch_file(self) -> Path:
        return self.state_dir / KILL_SWITCH_NAME

    @property
    def kill_switch_flag_file(self) -> Path:
        return self.state_dir / KILL_SWITCH_FLAG_NAME

    @property
    def kill_switch_audit_file(self) -> Path:
        return self.state_dir / KILL_SWITCH_AUDIT_NAME

    @property
    def heartbeat_file(self) -> Path:
        return self.state_dir / HEARTBEAT_NAME

    @property
    def maintenance_file(self) -> Path:
        return self.state_dir / MAINTENANCE_NAME

    @property
    def missed_runs_file(self) -> Path:
        return self.state_dir / MISSED_RUNS_NAME

    @property
    def calendars_dir(self) -> Path:
        return self.state_dir / "calendars"

    @property
    def reference_dir(self) -> Path:
        return self.state_dir / "reference"

    @property
    def reference_db(self) -> Path:
        return self.reference_dir / REFERENCE_DB_NAME

    def universe_dir(self, market: Market | str) -> Path:
        return self.state_dir / "universe" / _market_key(market)

    def market(self, market: Market | str) -> MarketLayout:
        return MarketLayout(self.state_dir / "markets" / _market_key(market))

    def statements_dir(self, market: Market | str) -> Path:
        reports = self.report_dir if self.report_dir is not None else self.state_dir.parent / "reports"
        return reports / "statements" / _market_key(market)
