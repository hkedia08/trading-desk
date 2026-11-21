"""Mode gating: an order must carry the broker's trading mode (a LIVE order can never ride a paper broker)."""

from __future__ import annotations

from trading_system.core.models import Order, TradingMode

from .errors import OrderRejectedError

__all__ = ["ensure_order_mode"]


def ensure_order_mode(order: Order, broker_mode: TradingMode) -> None:
    """Refuse orders whose declared mode differs from the broker's (e.g. a LIVE order on paper)."""
    if order.mode is not broker_mode:
        raise OrderRejectedError(
            f"Order {order.client_order_id} mode {order.mode.value} does not match broker mode "
            f"{broker_mode.value}."
        )
