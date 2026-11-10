"""PaperBroker, cost model, Alpaca and Kite with fractional share quantities."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from trading_system.broker.costs import USCostModel
from trading_system.broker.errors import OrderRejectedError
from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.core.models import Instrument, Market, Order, OrderStatus, OrderType, Side, TradingMode

NY = timezone(timedelta(hours=-5))
SIGNAL = datetime(2026, 11, 9, 22, 30, tzinfo=NY)   # 09:00 IST run
OPEN1 = datetime(2026, 11, 10, 9, 30, tzinfo=NY)
OPEN2 = datetime(2026, 11, 11, 9, 30, tzinfo=NY)
AMD = Instrument("AMD", Market.US, "NASDAQ", "USD", fractionable=True)
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")


def mk(cid: str, inst: Instrument, side: Side, qty: object, at: datetime = SIGNAL) -> Order:
    return Order(cid, "US-core", inst, side, qty, OrderType.MOO, None, at, TradingMode.PAPER)  # type: ignore[arg-type]


def us(tmp_path: Path, clock: datetime = SIGNAL) -> PaperBroker:
    return PaperBroker(tmp_path / "paper.sqlite", market=Market.US, initial_cash=Decimal("100000"),
                       clock=lambda: clock)


def test_fractional_moo_fills_next_open_and_survives_reopen(tmp_path: Path) -> None:
    broker = us(tmp_path)
    broker.submit(mk("b1", AMD, Side.BUY, Decimal("0.385386")))
    broker.submit(mk("b2", SPY, Side.BUY, 3))
    fills = broker.process_session(OPEN1, {"AMD": PriceBar(Decimal("510"), close=Decimal("512")),
                                           "SPY": PriceBar(Decimal("600"), close=Decimal("601"))})
    by = {f.instrument.symbol: f for f in fills}
    assert by["AMD"].quantity == Decimal("0.385386") and type(by["SPY"].quantity) is int
    assert broker.get_order_status("b1") is OrderStatus.FILLED
    broker.close()

    again = us(tmp_path)
    positions = {p.instrument.symbol: p for p in again.get_account().positions}
    assert positions["AMD"].quantity == Decimal("0.385386") and positions["AMD"].instrument.fractionable
    assert type(positions["SPY"].quantity) is int
    fills = again.get_fills(SIGNAL - timedelta(days=1))
    assert [f.quantity for f in fills if f.instrument.symbol == "AMD"] == [Decimal("0.385386")]
    assert again.position_opened_on("AMD") == OPEN1.date()
    # cash moved by exactly qty x fill price (US buys are fee-free); the OMS ledger books the same exact amount
    expected = Decimal("100000") - by["AMD"].quantity * by["AMD"].price - by["SPY"].quantity * by["SPY"].price
    assert again.get_account().cash == expected


def test_fractional_partial_sell_and_full_exit(tmp_path: Path) -> None:
    broker = us(tmp_path)
    broker.submit(mk("b1", AMD, Side.BUY, Decimal("1.5")))
    broker.process_session(OPEN1, {"AMD": PriceBar(Decimal("500"))})
    with pytest.raises(OrderRejectedError):  # exceeds the available 1.5
        broker.submit(mk("s0", AMD, Side.SELL, Decimal("1.500001"), at=OPEN1))
    broker.submit(mk("s1", AMD, Side.SELL, Decimal("0.25"), at=OPEN1))
    with pytest.raises(OrderRejectedError):  # 1.25 available after the pending 0.25 sell
        broker.submit(mk("s2", AMD, Side.SELL, Decimal("1.250001"), at=OPEN1))
    broker.submit(mk("s3", AMD, Side.SELL, Decimal("1.25"), at=OPEN1))
    fills = broker.process_session(OPEN2, {"AMD": PriceBar(Decimal("520"))})
    assert sorted(f.quantity for f in fills) == [Decimal("0.25"), Decimal("1.25")]
    assert all(f.fees > 0 for f in fills)  # SEC fee / FINRA TAF on fractional sells
    assert not broker.get_account().positions


def test_fractional_rejected_for_whole_share_instruments_and_off_step(tmp_path: Path) -> None:
    broker = us(tmp_path)
    with pytest.raises(OrderRejectedError, match="multiple of lot 1"):
        broker.submit(mk("b1", SPY, Side.BUY, Decimal("0.5")))
    with pytest.raises(OrderRejectedError, match="step"):
        broker.submit(mk("b2", AMD, Side.BUY, Decimal("0.0000005")))


def test_split_of_fractional_position_keeps_the_fraction(tmp_path: Path) -> None:
    broker = us(tmp_path)
    broker.submit(mk("b1", AMD, Side.BUY, Decimal("0.5")))
    broker.process_session(OPEN1, {"AMD": PriceBar(Decimal("500"))})
    applied = broker.apply_split("split", "AMD", Decimal("3"), Decimal("170"), effective=date(2026, 11, 11))
    assert applied is not None and applied["new_quantity"] == "1.5" and applied["cash_in_lieu"] == "0.00"
    assert broker.get_account().positions[0].quantity == Decimal("1.5")


def test_us_regulatory_fees_on_fractional_sells() -> None:
    model = USCostModel()
    buy = model.fees(AMD, Side.BUY, Decimal("0.385386"), Decimal("510"))
    assert buy.total == 0
    sell = model.fees(AMD, Side.SELL, Decimal("0.385386"), Decimal("510"))
    assert sell.items["finra_taf"] == Decimal("0.01")  # per-share TAF rounds up to the cent
    assert sell.items["sec_fee"] == Decimal("0.01")     # tiny notional still rounds up to a cent
    assert sell.total == Decimal("0.02")


def test_alpaca_sends_fractional_moo_as_day_market_and_parses_fractional_positions() -> None:
    from trading_system.broker.alpaca import AlpacaBroker, _quantity

    whole = AlpacaBroker._order_body(mk("w", SPY, Side.BUY, 3))
    assert whole["time_in_force"] == "opg" and whole["qty"] == "3" and whole["type"] == "market"
    frac = AlpacaBroker._order_body(mk("f", AMD, Side.BUY, Decimal("0.385386")))
    assert frac == {"symbol": "AMD", "qty": "0.385386", "side": "buy", "type": "market", "time_in_force": "day",
                    "client_order_id": "f"}
    assert _quantity("0.385386000", "qty") == Decimal("0.385386") and _quantity("4", "qty") == 4


def test_kite_rejects_fractional_quantities() -> None:
    from trading_system.broker.kite import KiteBroker

    rel = Instrument("RELIANCE", Market.IN, "NSE", "INR")
    order = Order("k1", "IN-core", rel, Side.BUY, Decimal("1.5"), OrderType.MOO, None, SIGNAL, TradingMode.SANDBOX)
    broker = KiteBroker(mode=TradingMode.SANDBOX, env={"KITE_API_KEY": "k", "KITE_ACCESS_TOKEN": "t"})
    with pytest.raises(OrderRejectedError, match="whole shares"):
        broker.submit(order)
