"""Price/quantity rounding helpers for tick sizes and lot sizes."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from trading_system.core.models import Instrument, Side


def round_to_tick(price: Decimal, tick: Decimal, rounding: str = ROUND_HALF_UP) -> Decimal:
    if tick <= 0:
        raise ValueError("tick must be positive")
    steps = (price / tick).to_integral_value(rounding=rounding)
    return (steps * tick).quantize(tick)


def round_fill_price(price: Decimal, instrument: Instrument, side: Side) -> Decimal:
    """Round adversely for the trader: buys up, sells down, so slippage is never understated."""
    rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
    return round_to_tick(price, instrument.tick_size, rounding)


def is_on_tick(price: Decimal, tick: Decimal) -> bool:
    return (price / tick) == (price / tick).to_integral_value()


def floor_to_lot(quantity: int, lot_size: int) -> int:
    if lot_size < 1:
        raise ValueError("lot_size must be >= 1")
    return (quantity // lot_size) * lot_size


def money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
