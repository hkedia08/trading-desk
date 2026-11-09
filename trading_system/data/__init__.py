"""Market data layer: providers, exchange calendars, storage, data quality and universes.

Every provider implements ``trading_system.core.interfaces.MarketDataProvider``.
Typical use::

    from trading_system.data import build_market_data
    data = build_market_data("var/market_data.sqlite")
    bars = data.get_daily_bars(instrument, start, end)   # raises DataQualityError if unusable

See ``docs/data.md`` for sources, guarantees and known gaps.
"""

from .bse import BseCorporateAction, BseCorporateActionFeed, map_to_nse, parse_bse_corporate_actions
from .calendar_sync import coverage_alerts, load_calendars
from .calendars import (
    ET,
    IST,
    ExchangeCalendar,
    NSECalendar,
    SessionHours,
    USCalendar,
    default_calendars,
    fetch_nse_holiday_master,
    parse_nse_holiday_master,
)
from .corporate_actions import (
    DIVIDEND,
    SPLIT,
    CorporateAction,
    adjust_verified_splits,
    back_adjusted_close,
    parse_yahoo_events,
)
from .errors import (
    AccessDeniedError,
    CalendarCoverageError,
    DataError,
    DataNotYetPublishedError,
    DataQualityError,
    DataUnavailableError,
    SchemaError,
    TransientSourceError,
)
from .factory import build_market_data
from .frames import BAR_COLUMNS, Provenance, frame_sha256, normalize_bars
from .http import HttpClient, HttpResponse, RateLimiter, RetryPolicy
from .nifty_indices import NseIndexSnapshotArchive, TotalReturnIndexSource, estimate_total_return_index
from .nse_archive import (
    DelistedSecurity,
    NseBhavcopyArchive,
    NseDelistedFeed,
    PointInTimeNseUniverse,
    adjustment_factors,
    build_nse_panel,
    parse_nse_delisted,
)
from .providers import (
    BaseProvider,
    FallbackProvider,
    MarketRouter,
    NasdaqProvider,
    NseBhavcopyProvider,
    StoreBackedProvider,
    YahooProvider,
)
from .quality import (
    CheckResult,
    QualityGatedProvider,
    QualityPolicy,
    QualityReport,
    Severity,
    check_bars,
    reconcile_closes,
)
from .sec_edgar import SecEdgarClient, fundamental_factors, parse_form_index
from .sp500 import Sp500Membership
from .store import BarStore, MemoryDocumentCache, StoredDocument, WriteResult
from .universe import (
    LiquidityResult,
    Universe,
    UniverseMember,
    build_nse_etf_universe,
    build_nse_universe,
    build_us_universe,
    fetch_nse_etf_universe,
    fetch_nse_universe,
    fetch_us_universe,
    liquidity_filter,
    nse_session_liquidity_filter,
)

__all__ = [
    "AccessDeniedError", "BAR_COLUMNS", "BarStore", "BaseProvider", "CalendarCoverageError", "CheckResult",
    "CorporateAction", "DIVIDEND", "DataError", "DataNotYetPublishedError", "DataQualityError",
    "DataUnavailableError", "ET",
    "ExchangeCalendar", "FallbackProvider", "HttpClient", "HttpResponse", "IST", "LiquidityResult", "MarketRouter",
    "MemoryDocumentCache", "NSECalendar", "NasdaqProvider", "NseBhavcopyProvider", "Provenance",
    "QualityGatedProvider", "QualityPolicy", "QualityReport", "RateLimiter", "RetryPolicy", "SPLIT", "SchemaError",
    "SessionHours", "Severity", "StoreBackedProvider", "StoredDocument", "TransientSourceError", "USCalendar",
    "Universe", "UniverseMember", "WriteResult", "YahooProvider", "adjust_verified_splits", "back_adjusted_close",
    "build_market_data", "build_nse_etf_universe", "build_nse_universe", "build_us_universe", "check_bars",
    "coverage_alerts", "default_calendars", "fetch_nse_etf_universe", "fetch_nse_holiday_master",
    "fetch_nse_universe", "fetch_us_universe", "frame_sha256", "liquidity_filter", "load_calendars",
    "normalize_bars", "nse_session_liquidity_filter",
    "parse_nse_holiday_master", "parse_yahoo_events", "reconcile_closes",
    # free survivorship / corporate-action / fundamentals sources
    "BseCorporateAction", "BseCorporateActionFeed", "DelistedSecurity", "NseBhavcopyArchive", "NseDelistedFeed",
    "NseIndexSnapshotArchive", "PointInTimeNseUniverse", "SecEdgarClient", "Sp500Membership",
    "TotalReturnIndexSource", "adjustment_factors", "build_nse_panel", "estimate_total_return_index",
    "fundamental_factors", "map_to_nse", "parse_bse_corporate_actions", "parse_form_index", "parse_nse_delisted",
]
