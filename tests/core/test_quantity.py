"""Fractional share quantities: normalization, rounding, persistence and backward compatibility."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading_system.broker.idmap import order_fingerprint
from trading_system.broker.serialization import (
    canonical_json,
    instrument_from_dict,
    order_from_dict,
    order_to_dict,
    position_from_dict,
)
from trading_system.core.models import Fill, Instrument, Market, Order, OrderType, Position, Side, TradingMode
from trading_system.core.quantity import (
    as_quantity,
    floor_quantity,
    format_quantity,
    is_valid_quantity,
    quantity_json,
    quantity_text,
)

NY = timezone(timedelta(hours=-5))
AT = datetime(2026, 11, 10, 23, 0, tzinfo=NY)
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")
AMD = Instrument("AMD", Market.US, "NASDAQ", "USD", fractionable=True)
REL = Instrument("RELIANCE", Market.IN, "NSE", "INR")
LOT5 = Instrument("LOTTY", Market.IN, "NSE", "INR", lot_size=5)


def test_as_quantity_keeps_whole_numbers_as_int() -> None:
    assert as_quantity(5) == 5 and type(as_quantity(5)) is int
    for whole in (Decimal("5"), Decimal("5.000"), "5", 5.0, "5.0"):
        q = as_quantity(whole)
        assert q == 5 and type(q) is int
    frac = as_quantity("0.250000")
    assert frac == Decimal("0.25") and isinstance(frac, Decimal) and str(frac) == "0.25"
    assert as_quantity(0.393008) == Decimal("0.393008")  # float read back from SQLite REAL
    for bad in (True, None, "abc", Decimal("NaN"), float("inf"), [1]):
        with pytest.raises((TypeError, ValueError)):
            as_quantity(bad)


def test_floor_and_validity_by_instrument() -> None:
    raw = Decimal("196") / Decimal("508.579987")
    assert floor_quantity(raw, AMD) == Decimal("0.385386")  # 0.38538677... floored
    assert floor_quantity(raw, SPY) == 0
    assert floor_quantity(Decimal("12.9"), LOT5) == 10
    assert floor_quantity(Decimal("3.0000004"), AMD) == 3 and type(floor_quantity(Decimal("3.0000004"), AMD)) is int
    assert is_valid_quantity(Decimal("0.385387"), AMD)
    assert not is_valid_quantity(Decimal("0.3853871"), AMD)
    assert not is_valid_quantity(Decimal("0.5"), SPY) and is_valid_quantity(3, SPY)
    assert not is_valid_quantity(7, LOT5) and is_valid_quantity(10, LOT5)
    assert not is_valid_quantity(0, AMD) and not is_valid_quantity(-1, SPY)


def test_text_json_and_display() -> None:
    assert quantity_text(Decimal("0.000001")) == "0.000001" and quantity_text(12) == "12"
    assert quantity_json(12) == 12 and quantity_json(Decimal("0.5")) == "0.5"
    assert format_quantity(1234, group=True) == "1,234"
    assert format_quantity("0.38538700") == "0.385387"
    assert format_quantity(2.0) == "2" and format_quantity(None) == "—"


def test_models_normalize_quantities() -> None:
    order = Order("c1", "s", AMD, Side.BUY, Decimal("0.500000"), OrderType.MOO, None, AT, TradingMode.PAPER)
    assert order.quantity == Decimal("0.5") and str(order.quantity) == "0.5"
    whole = Order("c2", "s", SPY, Side.BUY, Decimal("3"), OrderType.MOO, None, AT, TradingMode.PAPER)
    assert type(whole.quantity) is int
    assert type(Position(SPY, Decimal("2"), Decimal("1")).quantity) is int
    fill = Fill("c1", "b1", AMD, Side.BUY, "0.25", Decimal("500"), Decimal("0"), AT)  # type: ignore[arg-type]
    assert fill.quantity == Decimal("0.25")
    with pytest.raises(ValueError):
        Instrument("X", Market.US, "NASDAQ", "USD", fractionable=True, qty_step=Decimal("2"))


def test_whole_share_serialization_and_fingerprints_unchanged() -> None:
    """Existing orders/instruments (no fractional fields) must serialize exactly as before the change."""
    order = Order("IN-core-20261109-B-RELIANCE-abc", "IN-core", REL, Side.BUY, 10, OrderType.MOO, None,
                  AT, TradingMode.PAPER, tag="IN-core")
    data = order_to_dict(order)
    assert set(data["instrument"]) == {"symbol", "market", "exchange", "currency", "isin", "lot_size", "tick_size"}
    assert data["quantity"] == 10
    legacy = ('{"client_order_id":"IN-core-20261109-B-RELIANCE-abc","created_at":"2026-11-10T23:00:00-05:00",'
              '"instrument":{"currency":"INR","exchange":"NSE","isin":null,"lot_size":1,"market":"IN",'
              '"symbol":"RELIANCE","tick_size":"0.01"},"limit_price":null,"mode":"PAPER","order_type":"MOO",'
              '"quantity":10,"side":"BUY","strategy_id":"IN-core","tag":"IN-core"}')
    assert canonical_json(order) == legacy
    assert order_from_dict(json.loads(legacy)) == order
    assert order_fingerprint(order_from_dict(json.loads(legacy))) == order_fingerprint(order)


def test_fractional_round_trip_through_json() -> None:
    order = Order("c1", "US-core", AMD, Side.BUY, Decimal("0.385387"), OrderType.MOO, None, AT, TradingMode.PAPER)
    data = json.loads(canonical_json(order))
    assert data["quantity"] == "0.385387"
    assert data["instrument"]["fractionable"] is True and data["instrument"]["qty_step"] == "0.000001"
    back = order_from_dict(data)
    assert back == order and back.instrument.fractionable
    assert instrument_from_dict(json.loads(canonical_json(SPY))) == SPY
    pos = position_from_dict({"instrument": json.loads(canonical_json(AMD)), "quantity": "1.5", "avg_cost": "2"})
    assert pos.quantity == Decimal("1.5")


@given(st.integers(min_value=1, max_value=999_999_999_999_999))
def test_sqlite_integer_column_round_trips_six_decimal_quantities(micro: int) -> None:
    """No schema migration: INTEGER-affinity columns store fractional text as REAL, read back exactly."""
    q = as_quantity(Decimal(micro).scaleb(-6))
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (quantity INTEGER NOT NULL)")
    conn.execute("INSERT INTO t VALUES (?)", (quantity_json(q),))
    (stored,) = conn.execute("SELECT quantity FROM t").fetchone()
    assert as_quantity(stored) == q
    assert type(as_quantity(stored)) is type(q)
