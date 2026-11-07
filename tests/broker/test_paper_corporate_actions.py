"""Paper broker corporate actions: splits/bonuses (cash-in-lieu), cash dividends, symbol changes."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.core.models import Instrument, Market, Order, OrderType, Side, TradingMode

IST = timezone(timedelta(hours=5, minutes=30))
STOCK = Instrument("OLDCO", Market.IN, "NSE", "INR", isin="INE000X01010")
NEW = Instrument("NEWCO", Market.IN, "NSE", "INR", isin="INE000X01010")


def _broker(path: Path) -> PaperBroker:
    return PaperBroker(path / "paper.sqlite", market=Market.IN, initial_cash=Decimal("1000000"),
                       clock=lambda: datetime(2026, 3, 11, 16, tzinfo=IST))


def _buy(broker: PaperBroker, qty: int, day: date, price: str = "200", cid: str = "b1") -> None:
    created = datetime.combine(day - timedelta(days=1), datetime.min.time(), IST).replace(hour=16)
    broker.submit(Order(cid, "s", STOCK, Side.BUY, qty, OrderType.MOO, None, created, TradingMode.PAPER))
    bar = PriceBar(Decimal(price), close=Decimal(price))
    broker.process_session(datetime.combine(day, datetime.min.time(), IST).replace(hour=9, minute=15),
                           {STOCK.symbol: bar})


def test_split_doubles_quantity_halves_cost_and_mark_keeps_equity(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    _buy(broker, 15, date(2026, 3, 10))
    before = broker.get_account()
    pos = before.positions[0]
    result = broker.apply_split("IN:split:OLDCO:2026-03-12", "OLDCO", Decimal("2"), Decimal("100"),
                                effective=date(2026, 3, 12))
    assert result is not None and result["new_quantity"] == 30 and result["cash_in_lieu"] == "0.00"
    after = broker.get_account()
    assert after.positions[0].quantity == 30
    assert after.positions[0].avg_cost == (pos.avg_cost / 2).quantize(Decimal("0.000001"))
    assert broker.marks()["OLDCO"] == Decimal("100")
    assert after.equity == before.equity
    # idempotent
    assert broker.apply_split("IN:split:OLDCO:2026-03-12", "OLDCO", Decimal("2"), Decimal("100"),
                              effective=date(2026, 3, 12)) is None
    assert broker.get_account().positions[0].quantity == 30
    assert broker.position_opened_on("OLDCO") == date(2026, 3, 10)


def test_fractional_split_pays_cash_in_lieu(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    _buy(broker, 15, date(2026, 3, 10))
    cash = broker.get_account().cash
    result = broker.apply_split("k", "OLDCO", Decimal("1.5"), Decimal("140"), effective=date(2026, 3, 12))
    assert result is not None and result["new_quantity"] == 22  # 22.5 -> 22 + 0.5 cash-in-lieu
    assert broker.get_account().cash == cash + Decimal("70.00")
    reverse = broker.apply_split("k2", "OLDCO", Decimal("0.1"), Decimal("1400"), effective=date(2026, 3, 13))
    assert reverse is not None and reverse["new_quantity"] == 2 and reverse["cash_in_lieu"] == "280.00"


def test_split_refuses_with_open_orders(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    _buy(broker, 10, date(2026, 3, 10))
    broker.submit(Order("s1", "s", STOCK, Side.SELL, 5, OrderType.MOO, None,
                        datetime(2026, 3, 11, 16, tzinfo=IST), TradingMode.PAPER))
    with pytest.raises(ValueError, match="cancel open orders"):
        broker.apply_split("k", "OLDCO", Decimal("2"), Decimal("100"), effective=date(2026, 3, 12))
    with pytest.raises(ValueError, match="cancel open orders"):
        broker.rename_symbol("r", "OLDCO", NEW, effective=date(2026, 3, 12))
    broker.cancel("s1")
    assert broker.apply_split("k", "OLDCO", Decimal("2"), Decimal("100"), effective=date(2026, 3, 12)) is not None


def test_cash_dividend_credited_once(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    _buy(broker, 15, date(2026, 3, 10))
    cash = broker.get_account().cash
    assert broker.apply_cash_dividend("d", "OLDCO", Decimal("2.5"), effective=date(2026, 3, 12)) is not None
    assert broker.apply_cash_dividend("d", "OLDCO", Decimal("2.5"), effective=date(2026, 3, 12)) is None
    assert broker.get_account().cash == cash + Decimal("37.50")


def test_rename_moves_position_mark_and_history(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    _buy(broker, 15, date(2026, 3, 10))
    before = broker.get_account()
    result = broker.rename_symbol("IN:rename:OLDCO:NEWCO:2026-03-12", "OLDCO", NEW, effective=date(2026, 3, 12))
    assert result == {"key": "IN:rename:OLDCO:NEWCO:2026-03-12", "kind": "rename", "symbol": "OLDCO",
                      "new_symbol": "NEWCO", "effective": "2026-03-12", "quantity": 15, "opened_on": "2026-03-10"}
    after = broker.get_account()
    assert [(p.instrument.symbol, p.quantity, p.avg_cost) for p in after.positions] == [
        ("NEWCO", 15, before.positions[0].avg_cost)]
    assert after.positions[0].instrument == NEW
    assert broker.marks() == {"NEWCO": Decimal("200")} and after.equity == before.equity
    assert broker.rename_symbol("IN:rename:OLDCO:NEWCO:2026-03-12", "OLDCO", NEW,
                                effective=date(2026, 3, 12)) is None
    assert broker.position_opened_on("NEWCO") == date(2026, 3, 10)  # the holding streak carries over
    assert broker.position_opened_on("OLDCO") is None
    # persisted: a re-opened broker sees the same state and the adjustment record
    broker.close()
    again = _broker(tmp_path)
    assert again.get_account().positions[0].instrument.symbol == "NEWCO"
    assert [a["kind"] for a in again.adjustments()] == ["rename"]


def test_position_opened_on_tracks_the_current_streak(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    _buy(broker, 10, date(2026, 3, 10))
    created = datetime(2026, 3, 10, 16, tzinfo=IST)
    broker.submit(Order("s1", "s", STOCK, Side.SELL, 10, OrderType.MOO, None, created, TradingMode.PAPER))
    broker.process_session(datetime(2026, 3, 11, 9, 15, tzinfo=IST), {"OLDCO": PriceBar(Decimal("210"))})
    assert broker.position_opened_on("OLDCO") is None
    _buy(broker, 4, date(2026, 3, 13), cid="b2")
    assert broker.position_opened_on("OLDCO") == date(2026, 3, 13)
