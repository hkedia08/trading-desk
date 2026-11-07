"""Mode gating: every adapter defaults to non-live and LIVE needs two independent opt-ins."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

from trading_system.core.models import Order, TradingMode

from .errors import LiveTradingNotAuthorizedError, OrderRejectedError

LIVE_CONFIRM_ENV = "TRADING_LIVE_CONFIRM"
LIVE_CONFIRM_VALUE = "I_UNDERSTAND"


def live_confirmed(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get(LIVE_CONFIRM_ENV) == LIVE_CONFIRM_VALUE


def resolve_mode(
    requested: TradingMode,
    *,
    allow_live: bool = False,
    env: Mapping[str, str] | None = None,
    supported: Iterable[TradingMode] = (TradingMode.PAPER, TradingMode.SANDBOX, TradingMode.LIVE),
) -> TradingMode:
    """Return ``requested`` if permitted; hard-fail for unauthorised LIVE or unsupported modes."""
    allowed = tuple(supported)
    if requested not in allowed:
        names = [mode.value for mode in allowed]
        if requested is TradingMode.LIVE:
            raise LiveTradingNotAuthorizedError(f"LIVE mode is not supported here; allowed: {names}.")
        raise ValueError(f"Mode {requested.value} is not supported here; allowed: {names}.")
    if requested is TradingMode.LIVE:
        if not allow_live:
            raise LiveTradingNotAuthorizedError("LIVE mode requires allow_live=True in configuration.")
        if not live_confirmed(env):
            raise LiveTradingNotAuthorizedError(
                f"LIVE mode requires environment variable {LIVE_CONFIRM_ENV}={LIVE_CONFIRM_VALUE}."
            )
    return requested


def ensure_order_mode(order: Order, broker_mode: TradingMode) -> None:
    """Refuse orders whose declared mode differs from the broker's (e.g. a LIVE order on paper)."""
    if order.mode is not broker_mode:
        raise OrderRejectedError(
            f"Order {order.client_order_id} mode {order.mode.value} does not match broker mode "
            f"{broker_mode.value}."
        )
