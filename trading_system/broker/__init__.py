"""Broker adapters (paper, Zerodha Kite, Alpaca, IBKR stub) and shared broker infrastructure.

Every adapter defaults to a non-live mode. LIVE requires ``allow_live=True`` *and*
``TRADING_LIVE_CONFIRM=I_UNDERSTAND`` in the environment; otherwise construction hard-fails.
"""

from .audit import AuditIntegrityError, AuditLog
from .costs import (
    CostBreakdown, CostModel, IndiaCostModel, IndiaRates, IndiaSecurityKind, USCostModel, USRates,
    cost_model_for,
)
from .errors import (
    BrokerError, BrokerHttpError, CredentialError, DuplicateOrderError, LiveTradingNotAuthorizedError,
    OrderNotCancellableError, OrderRejectedError, TransientBrokerError, UnknownOrderError,
)
from .ratelimit import RateLimiter
from .safety import LIVE_CONFIRM_ENV, LIVE_CONFIRM_VALUE, ensure_order_mode, resolve_mode

__all__ = [
    "AuditIntegrityError", "AuditLog", "BrokerError", "BrokerHttpError", "CostBreakdown",
    "CostModel", "CredentialError", "DuplicateOrderError", "IndiaCostModel", "IndiaRates",
    "IndiaSecurityKind", "LIVE_CONFIRM_ENV", "LIVE_CONFIRM_VALUE", "LiveTradingNotAuthorizedError",
    "OrderNotCancellableError", "OrderRejectedError", "RateLimiter", "TransientBrokerError",
    "USCostModel", "USRates", "UnknownOrderError", "cost_model_for", "ensure_order_mode",
    "resolve_mode",
]
