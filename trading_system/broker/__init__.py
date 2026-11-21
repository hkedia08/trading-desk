"""Broker layer: the local paper simulator (``PaperBroker``) and shared infrastructure (costs, audit log, errors,
rate limiter, mode gating). LIVE trading is not wired in this build.
"""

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
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from .paper import PaperBroker, PriceBar
from .ratelimit import RateLimiter
from .safety import ensure_order_mode

__all__ = [
    "AuditIntegrityError", "AuditLog", "BrokerError", "CostBreakdown", "CostModel", "DuplicateOrderError",
    "IndiaCostModel", "IndiaRates", "IndiaSecurityKind", "LiveTradingNotAuthorizedError", "OrderNotCancellableError",
    "OrderRejectedError", "PaperBroker", "PriceBar", "RateLimiter", "TransientBrokerError", "USCostModel", "USRates",
    "UnknownOrderError", "cost_model_for", "ensure_order_mode",
]
