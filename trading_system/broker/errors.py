"""Broker exception hierarchy shared by adapters and the OMS."""

from __future__ import annotations


class BrokerError(Exception):
    """Base class for every broker-layer failure."""


class TransientBrokerError(BrokerError):
    """Retryable failure (timeouts, 429, 5xx). Safe to retry with the same client_order_id."""


class OrderRejectedError(BrokerError):
    """The broker or local validation permanently refused an order."""


class DuplicateOrderError(BrokerError):
    """A client_order_id was reused with a different payload."""


class UnknownOrderError(BrokerError):
    """No order exists for the supplied client_order_id."""


class OrderNotCancellableError(BrokerError):
    """The order is already in a terminal state other than CANCELLED."""


class AmbiguousOrderStateError(BrokerError):
    """An earlier send may have reached the broker but cannot be confirmed: never resend, reconcile manually."""


class LiveTradingNotAuthorizedError(BrokerError):
    """LIVE mode was requested without both the config flag and the env confirmation."""


class CredentialError(BrokerError):
    """A required credential is missing; the secret value itself is never included."""


class BrokerHttpError(BrokerError):
    """Non-retryable HTTP failure from a broker API."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
