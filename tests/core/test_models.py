from dataclasses import FrozenInstanceError
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from trading_system import __version__
from trading_system.core.models import (
    AccountSnapshot, Fill, Instrument, Market, Order, OrderStatus, OrderType,
    Position, RiskDecision, Side, TargetWeight, TradingMode,
)


def constructed_models():
    now = datetime(2026, 11, 7, 10, tzinfo=timezone.utc)
    instrument = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
    order = Order("client-1", "momentum", instrument, Side.BUY, 10,
                  OrderType.MOO, None, now, TradingMode.PAPER)
    position = Position(instrument, 10, Decimal("280"))
    return [
        instrument,
        TargetWeight("momentum", instrument, Decimal("0.1"), date(2026, 11, 7), "rank"),
        order,
        Fill("client-1", "paper-1", instrument, Side.BUY, 10, Decimal("280"), Decimal("5"), now),
        position,
        AccountSnapshot("paper", TradingMode.PAPER, "INR", Decimal("997200"),
                        (position,), Decimal("1000000"), now),
        RiskDecision(True, order, ("paper-only",), 10),
    ]


def test_contract_construction_and_defaults():
    instrument, target, order, fill, position, account, decision = constructed_models()
    assert __version__ == "0.1.0"
    assert instrument.isin is None and instrument.lot_size == 1
    assert instrument.tick_size == Decimal("0.01")
    assert order.tag is None and order.created_at.utcoffset() is not None
    assert fill.quantity == position.quantity == order.quantity
    assert account.positions == (position,)
    assert target.instrument == instrument and decision.order == order
    assert OrderStatus.PARTIALLY_FILLED.value == "PARTIALLY_FILLED"


@pytest.mark.parametrize("model", constructed_models())
def test_models_are_frozen(model):
    field = next(iter(model.__dataclass_fields__))
    with pytest.raises(FrozenInstanceError):
        setattr(model, field, getattr(model, field))


def test_order_requires_timezone_aware_creation():
    instrument = Instrument("SPY", Market.US, "NYSE Arca", "USD")
    with pytest.raises(ValueError, match="timezone-aware"):
        Order("client-2", "benchmark", instrument, Side.BUY, 1, OrderType.MARKET,
              None, datetime(2026, 11, 7), TradingMode.PAPER)
