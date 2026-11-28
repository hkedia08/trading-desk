"""Read-only dashboard configuration and shared display/status constants."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.layout import StateLayout

OPEN_STATUSES = ("NEW", "SUBMITTED", "PARTIALLY_FILLED")
FINAL_STATUSES = ("FILLED", "CANCELLED", "REJECTED", "EXPIRED")
ORDER_STATUSES = OPEN_STATUSES + FINAL_STATUSES
SEVERITY_RANK = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}
CURRENCY = {"IN": "INR", "US": "USD"}
CALENDAR_TTL_S = 6 * 3600
EXCHANGES = {"IN": ("NSE", "Asia/Kolkata"), "US": ("NYSE", "America/New_York")}
# What each ETF the strategies can hold tracks (fund names, used only as exposure-bar labels).
ETF_LABELS = {
    "NIFTYBEES": "Nifty 50", "BANKBEES": "Nifty Bank", "JUNIORBEES": "Nifty Next 50", "ITBEES": "Nifty IT",
    "PSUBNKBEES": "Nifty PSU Bank", "PHARMABEES": "Nifty Pharma", "MON100": "Nasdaq-100 (INR)",
    "GOLDBEES": "Gold", "LIQUIDBEES": "Liquid (overnight)",
    "SPY": "S&P 500", "QQQ": "Nasdaq-100", "IWM": "Russell 2000", "RSP": "S&P 500 equal weight",
    "XLB": "Materials", "XLC": "Communication services", "XLE": "Energy", "XLF": "Financials", "XLI": "Industrials",
    "XLK": "Information technology", "XLP": "Consumer staples", "XLRE": "Real estate", "XLU": "Utilities",
    "XLV": "Health care", "XLY": "Consumer discretionary", "IEF": "7-10y Treasuries", "TLT": "20y+ Treasuries",
    "BIL": "1-3m T-bills",
}
OFFICIAL_SOURCES = ("nse_bhavcopy", "nse_official", "nasdaq", "official")
# Optional signup-based sources (presence of a key only; values are never read by the dashboard).
OPTIONAL_SOURCES = {"tiingo": "Tiingo U.S. EOD (incl. delisted)", "alpaca_data": "Alpaca market data (paper keys)",
                    "sec_edgar": "SEC EDGAR (contact e-mail)"}
MARKET_NAMES = {"IN": "India · NSE", "US": "United States · NYSE/Nasdaq"}


def iso_day(value: Any) -> str:
    return str(value or "")[:10]


@dataclass(frozen=True)
class UiConfig:
    """Where to read from. Built from ops ``Settings`` (or directly in tests)."""

    environment: str
    mode: str
    state_dir: Path
    report_dir: Path
    research_dir: Path
    markets: tuple[str, ...] = ("IN", "US")
    benchmarks: dict[str, str] = field(default_factory=lambda: {"IN": "NIFTYBEES", "US": "SPY"})
    heartbeat_file: Path | None = None
    heartbeat_stale_after: timedelta = timedelta(minutes=30)
    refresh_seconds: int = 60
    settings: Any = None  # ops Settings, used for exchange-calendar based next-run times
    state_label: str | None = None
    research_label: str | None = None
    snapshot_at: datetime | None = None

    @classmethod
    def from_settings(cls, settings: Any, *, research_dir: Path | None = None, refresh_seconds: int = 60) -> UiConfig:
        return cls(
            environment=settings.environment,
            mode=settings.mode.value,
            state_dir=Path(settings.paths.state_dir).resolve(),
            report_dir=Path(settings.paths.report_dir).resolve(),
            research_dir=(research_dir or settings.paths.research_dir).resolve(),
            markets=tuple(m.value for m in settings.markets),
            benchmarks=dict(settings.benchmarks),
            heartbeat_file=Path(settings.heartbeat_file).resolve(),
            heartbeat_stale_after=settings.heartbeat_stale_after,
            refresh_seconds=refresh_seconds,
            settings=settings,
        )

    @property
    def layout(self) -> StateLayout:
        return StateLayout(self.state_dir, self.report_dir)

    @property
    def ops_db(self) -> Path:
        return self.layout.ops_db

    @property
    def market_data_db(self) -> Path:
        return self.layout.market_data_db

    def market_dir(self, market: str) -> Path:
        return self.layout.market(market).root

    def oms_db(self, market: str) -> Path:
        return self.layout.market(market).oms_db

    def broker_db(self, market: str) -> Path:
        return self.layout.market(market).broker_db

    def risk_dir(self, market: str) -> Path:
        return self.layout.market(market).risk_dir

    def statements_dir(self, market: str) -> Path:
        return self.layout.statements_dir(market)
