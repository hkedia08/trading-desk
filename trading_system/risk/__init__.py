"""Risk management: pre-trade checks, portfolio controls, kill switch, audit log, LRS tracker.

Quick start::

    from trading_system.risk import DefaultRiskEngine, load_config
    engine = DefaultRiskEngine(load_config("risk.yaml"))
    decision = engine.check(order, account_snapshot, {"NIFTYBEES": Decimal("280.5")})

See docs/risk.md for the rule catalogue and operating procedures.
"""

from .audit import AuditVerification, RiskAuditLog, verify_audit_log
from .config import ConfigError, RiskConfig, config_json_schema, load_config, parse_config
from .engine import DefaultRiskEngine, instrument_key, lookup_price
from .kill_switch import KillSwitch, KillSwitchError, KillSwitchStatus
from .lrs import LRSCheck, LRSConfig, LRSLedger, LRSLedgerError, LRSLimitError, LRSSummary, Remittance
from .market_hours import MarketClock, calendar_from_provider, session_hours_from_calendars
from .portfolio import PortfolioRiskStatus, vol_target_scale
from .state import RiskStateError, RiskStateStore

__all__ = [
    "AuditVerification", "ConfigError", "DefaultRiskEngine", "KillSwitch", "KillSwitchError",
    "KillSwitchStatus", "LRSCheck", "LRSConfig", "LRSLedger", "LRSLedgerError", "LRSLimitError",
    "LRSSummary", "MarketClock", "PortfolioRiskStatus", "Remittance", "RiskAuditLog", "RiskConfig",
    "RiskStateError", "RiskStateStore", "calendar_from_provider", "config_json_schema",
    "instrument_key", "load_config", "lookup_price", "parse_config", "session_hours_from_calendars",
    "verify_audit_log", "vol_target_scale",
]
