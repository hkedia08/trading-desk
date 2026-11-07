"""Broker adapters (paper, Zerodha Kite, Alpaca, IBKR stub) and shared broker infrastructure.

Every adapter defaults to a non-live mode. LIVE requires ``allow_live=True`` *and*
``TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`` in the environment; otherwise construction hard-fails.
"""

from .alpaca import AlpacaBroker, map_alpaca_status
from .audit import AuditIntegrityError, AuditLog
from .costs import (
    CostBreakdown,
    CostModel,
    IndiaCostModel,
    IndiaRates,
    IndiaSecurityKind,
    USCostModel,
    USRates,
    cost_model_for,
)
from .errors import (
    BrokerError,
    BrokerHttpError,
    CredentialError,
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from .ibkr import IBKRBroker
from .idmap import OrderIdMap
from .kite import KiteBroker, exchange_request_token, login_url, map_kite_status
from .paper import PaperBroker, PriceBar
from .ratelimit import RateLimiter
from .safety import LIVE_CONFIRM_ENV, LIVE_CONFIRM_VALUE, ensure_order_mode, resolve_mode

__all__ = [
    "AlpacaBroker", "AuditIntegrityError", "AuditLog", "BrokerError", "BrokerHttpError", "CostBreakdown",
    "CostModel", "CredentialError", "DuplicateOrderError", "IBKRBroker", "IndiaCostModel", "IndiaRates",
    "IndiaSecurityKind", "KiteBroker", "LIVE_CONFIRM_ENV", "LIVE_CONFIRM_VALUE",
    "LiveTradingNotAuthorizedError", "OrderIdMap", "OrderNotCancellableError", "OrderRejectedError",
    "PaperBroker", "PriceBar", "RateLimiter", "TransientBrokerError", "USCostModel", "USRates",
    "UnknownOrderError", "cost_model_for", "ensure_order_mode", "exchange_request_token", "login_url",
    "map_alpaca_status", "map_kite_status", "resolve_mode",
]
