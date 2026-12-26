from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_system.broker.audit import AuditLog
from trading_system.broker.costs import USCostModel, USRates
from trading_system.broker.errors import (
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    UnknownOrderError,
)
from trading_system.broker.paper import PaperBroker, PriceBar, paper_broker_order_id
from trading_system.core.interfaces import Broker
from trading_system.core.models import (
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Side,
    TradingMode,
)

IST = timezone(timedelta(hours=5, minutes=30))
NY = timezone(timedelta(hours=-5))  # EST in November
REL = Instrument("RELIANCE", Market.IN, "NSE", "INR")
NB = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
LOT5 = Instrument("LOTTY", Market.IN, "NSE", "INR", lot_size=5, tick_size=Decimal("0.05"))
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")
DAY1 = datetime(2026, 11, 9, 15, 45, tzinfo=IST)
OPEN2 = datetime(2026, 11, 10, 9, 15, tzinfo=IST)
OPEN3 = datetime(2026, 11, 11, 9, 15, tzinfo=IST)


def mk(cid, inst, side, qty, otype=OrderType.MOO, limit=None, at=DAY1, mode=TradingMode.PAPER):
    return Order(cid, "momo", inst, side, qty, otype, limit, at, mode, tag="momo")


def india(tmp_path, name="paper.sqlite", **kw):
    kw.setdefault("initial_cash", Decimal("1000000"))
    return PaperBroker(tmp_path / name, market=Market.IN, clock=lambda: DAY1, **kw)


def bar(o, **kw):
    return PriceBar(Decimal(o), **{k: (Decimal(v) if k != "volume" else v) for k, v in kw.items()})


def test_conforms_to_protocol_and_refuses_live(tmp_path):
    broker: Broker = india(tmp_path)
    assert broker.mode is TradingMode.PAPER
    with pytest.raises(LiveTradingNotAuthorizedError):
        india(tmp_path, "live.sqlite", mode=TradingMode.LIVE)
    with pytest.raises(ValueError):
        india(tmp_path, "neg.sqlite", initial_cash=Decimal("-1"))
    with pytest.raises(ValueError):
        india(tmp_path, "part.sqlite", max_participation=Decimal("0"))


def test_moo_buy_then_sell_with_india_costs_and_persistence(tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", clock=lambda: DAY1)
    broker = india(tmp_path, audit=audit)
    buy = mk("b1", REL, Side.BUY, 100)
    broker_id = broker.submit(buy)
    assert broker_id == paper_broker_order_id("b1")
    assert broker.get_order_status("b1") is OrderStatus.SUBMITTED
    fills = broker.process_session(OPEN2, {"RELIANCE": bar("1000", close="1010")})
    assert len(fills) == 1
    fill = fills[0]
    assert fill.price == Decimal("1002.50")  # 25 bp stock slippage, adverse tick rounding
    assert fill.fees == Decimal("118.79")
    assert fill.filled_at == OPEN2 and fill.broker_order_id == broker_id
    assert broker.get_order_status("b1") is OrderStatus.FILLED
    account = broker.get_account()
    assert account.cash == Decimal("1000000") - Decimal("100250") - Decimal("118.79")
    assert account.positions[0].quantity == 100
    assert account.positions[0].avg_cost == Decimal("1002.50")
    assert account.equity == account.cash + 100 * Decimal("1010")
    assert broker.process_session(OPEN2, {"RELIANCE": bar("1")}) == []  # idempotent session

    broker.close()
    reopened = india(tmp_path, audit=audit)  # state survives restart
    assert reopened.get_account().cash == account.cash
    assert reopened.submit(buy) == broker_id  # idempotent resubmit
    sell = mk("s1", REL, Side.SELL, 100, at=OPEN2 + timedelta(hours=7))
    reopened.submit(sell)
    sold = reopened.process_session(OPEN3, {"RELIANCE": bar("1100")})
    assert sold[0].price == Decimal("1097.25") and sold[0].fees == Decimal("129.45")
    after = reopened.get_account()
    assert after.positions == ()
    assert after.cash == account.cash + Decimal("109725") - Decimal("129.45")
    assert reopened.realized_pnl()["RELIANCE"] == Decimal("9475.00")
    assert [f.client_order_id for f in reopened.get_fills(OPEN2)] == ["b1", "s1"]
    assert [f.client_order_id for f in reopened.get_fills(OPEN3)] == ["s1"]
    assert audit.verify() >= 4
    assert {r["event"] for r in audit.read()} >= {"paper_submit", "paper_fill"}


def test_no_lookahead_order_must_predate_session(tmp_path):
    broker = india(tmp_path)
    broker.submit(mk("late", NB, Side.BUY, 10, at=OPEN2))
    assert broker.process_session(OPEN2, {"NIFTYBEES": bar("280")}) == []
    assert len(broker.process_session(OPEN3, {"NIFTYBEES": bar("281")})) == 1


def test_duplicate_payload_and_validation(tmp_path):
    broker = india(tmp_path)
    broker.submit(mk("x", NB, Side.BUY, 10))
    with pytest.raises(DuplicateOrderError):
        broker.submit(mk("x", NB, Side.BUY, 11))
    bad = [
        mk("a", SPY, Side.BUY, 1),
        mk("b", NB, Side.BUY, 0),
        mk("c", LOT5, Side.BUY, 7),
        mk("d", LOT5, Side.BUY, 5, OrderType.LIMIT, Decimal("10.03")),
        mk("e", LOT5, Side.BUY, 5, OrderType.LIMIT, None),
        mk("f", NB, Side.BUY, 5, OrderType.MARKET, Decimal("10")),
        mk("g", NB, Side.SELL, 5),  # no position, no shorting
    ]
    for order in bad:
        with pytest.raises(OrderRejectedError):
            broker.submit(order)
    with pytest.raises(OrderRejectedError):
        broker.submit(mk("h", NB, Side.BUY, 5, mode=TradingMode.SANDBOX))


def test_limit_orders_fill_only_when_touched(tmp_path):
    broker = india(tmp_path)
    broker.submit(mk("l1", NB, Side.BUY, 10, OrderType.LIMIT, Decimal("270.00")))
    assert broker.process_session(OPEN2, {"NIFTYBEES": bar("280", low="275")}) == []
    assert broker.get_order_status("l1") is OrderStatus.SUBMITTED
    fills = broker.process_session(OPEN3, {"NIFTYBEES": bar("280", low="268")})
    assert fills[0].price == Decimal("270.00")  # slippage never worse than the limit
    broker.submit(mk("l2", NB, Side.SELL, 10, OrderType.LIMIT, Decimal("300.00"), at=OPEN3))
    day4 = OPEN3 + timedelta(days=1)
    fills = broker.process_session(day4, {"NIFTYBEES": bar("305")})
    assert fills[0].price == Decimal("304.69")  # open 305 less 10 bp, floored to tick


def test_partial_fills_carry_over(tmp_path):
    broker = india(tmp_path, max_participation=Decimal("0.1"))
    broker.submit(mk("p", LOT5, Side.BUY, 50))
    first = broker.process_session(OPEN2, {"LOTTY": bar("100", volume=270)})
    assert first[0].quantity == 25  # 27 capped to lot multiple
    assert broker.get_order_status("p") is OrderStatus.PARTIALLY_FILLED
    second = broker.process_session(OPEN3, {"LOTTY": bar("100", volume=1000)})
    assert second[0].quantity == 25
    assert broker.get_order("p").filled_quantity == 50
    assert broker.get_order_status("p") is OrderStatus.FILLED


def test_partial_fills_charge_the_per_order_commission_once(tmp_path):
    rates = USRates(commission_per_order=Decimal("1"))
    broker = PaperBroker(tmp_path / "us.sqlite", market=Market.US, initial_cash=Decimal("21"),
                         cost_model=USCostModel(rates, slippage_bps_default=Decimal("0")),
                         max_participation=Decimal("0.5"), clock=lambda: datetime(2026, 11, 9, 17, tzinfo=NY))
    broker.submit(Order("p", "etf", SPY, Side.BUY, 2, OrderType.LIMIT, Decimal("10"),
                        datetime(2026, 11, 9, 16, 5, tzinfo=NY), TradingMode.PAPER))
    first = broker.process_session(datetime(2026, 11, 10, 9, 30, tzinfo=NY), {"SPY": bar("10", volume=2)})
    second = broker.process_session(datetime(2026, 11, 11, 9, 30, tzinfo=NY), {"SPY": bar("10", volume=2)})
    fills = first + second
    assert [f.quantity for f in fills] == [1, 1]
    assert sum(f.fees for f in fills) == Decimal("1")
    assert broker.get_order("p").filled_quantity == 2
    assert broker.get_order_status("p") is OrderStatus.FILLED
    assert broker.get_account().cash == Decimal("0")


def test_penny_sell_slippage_never_fills_at_zero(tmp_path):
    penny = Instrument("X", Market.US, "NASDAQ", "USD", tick_size=Decimal("0.01"))
    broker = PaperBroker(tmp_path / "us.sqlite", market=Market.US, initial_cash=Decimal("100000"),
                         cost_model=USCostModel(slippage_bps_default=Decimal("5")),
                         clock=lambda: datetime(2026, 11, 9, 17, tzinfo=NY))
    broker.submit(Order("b", "etf", penny, Side.BUY, 10000, OrderType.MOO, None,
                        datetime(2026, 11, 9, 16, 5, tzinfo=NY), TradingMode.PAPER))
    broker.process_session(datetime(2026, 11, 10, 9, 30, tzinfo=NY), {"X": bar("0.01")})
    broker.submit(Order("s", "etf", penny, Side.SELL, 10000, OrderType.MOO, None,
                        datetime(2026, 11, 10, 16, 5, tzinfo=NY), TradingMode.PAPER))
    fills = broker.process_session(datetime(2026, 11, 11, 9, 30, tzinfo=NY), {"X": bar("0.01")})
    assert len(fills) == 1 and fills[0].quantity == 10000
    assert fills[0].price == Decimal("0.01")  # raw 0.009995 floors to 0.00; clamped to one tick


def test_insufficient_cash_rejected_at_fill(tmp_path):
    broker = india(tmp_path, initial_cash=Decimal("1000"))
    broker.submit(mk("big", NB, Side.BUY, 10))
    assert broker.process_session(OPEN2, {"NIFTYBEES": bar("280")}) == []
    record = broker.get_order("big")
    assert record.status is OrderStatus.REJECTED and "insufficient cash" in (record.reason or "")
    assert broker.get_account().cash == Decimal("1000")


def _flat_fee_us(tmp_path, cash, *, commission="1", taf="0", **kw):
    rates = USRates(commission_per_order=Decimal(commission), sec_fee_per_million=Decimal("0"),
                    finra_taf_per_share=Decimal(taf), finra_taf_max=Decimal("100"))
    return PaperBroker(tmp_path / "us.sqlite", market=Market.US, initial_cash=Decimal(cash),
                       cost_model=USCostModel(rates, slippage_bps_default=Decimal("0")),
                       clock=lambda: datetime(2026, 11, 9, 17, tzinfo=NY), **kw)


@pytest.mark.parametrize(("start", "after_sell"), [("1.50", None), ("2.00", "0.00"), ("2.50", "0.50")])
def test_sell_fees_can_never_drive_cash_negative(tmp_path, start, after_sell):
    broker = _flat_fee_us(tmp_path, start)
    broker.submit(Order("b", "etf", SPY, Side.BUY, 1, OrderType.MOO, None,
                        datetime(2026, 11, 9, 16, 5, tzinfo=NY), TradingMode.PAPER))
    broker.process_session(datetime(2026, 11, 10, 9, 30, tzinfo=NY), {"SPY": bar("0.50")})
    cash_after_buy = Decimal(start) - Decimal("1.50")
    assert broker.get_account().cash == cash_after_buy
    broker.submit(Order("s", "etf", SPY, Side.SELL, 1, OrderType.MOO, None,
                        datetime(2026, 11, 10, 16, 5, tzinfo=NY), TradingMode.PAPER))
    fills = broker.process_session(datetime(2026, 11, 11, 9, 30, tzinfo=NY), {"SPY": bar("0.50")})
    account = broker.get_account()
    if after_sell is None:  # 0 + 0.50 proceeds - 1.00 fee would be -0.50
        assert fills == []
        record = broker.get_order("s")
        assert record.status is OrderStatus.REJECTED
        assert "insufficient cash to cover sell fees" in (record.reason or "")
        assert account.cash == cash_after_buy
        assert [(p.instrument.symbol, p.quantity) for p in account.positions] == [("SPY", 1)]
        assert [f.client_order_id for f in broker.get_fills(datetime(2026, 11, 11, tzinfo=NY))] == []
    else:
        assert [(f.quantity, f.price, f.fees) for f in fills] == [(1, Decimal("0.50"), Decimal("1.00"))]
        assert broker.get_order_status("s") is OrderStatus.FILLED
        assert account.cash == Decimal(after_sell) and account.positions == ()


def test_later_partial_sell_that_cannot_cover_its_fees_is_cancelled(tmp_path):
    qqq = Instrument("QQQ", Market.US, "NASDAQ", "USD")
    broker = _flat_fee_us(tmp_path, "1.00", commission="0", taf="1", max_participation=Decimal("0.5"))
    broker.submit(Order("b", "etf", SPY, Side.BUY, 2, OrderType.MOO, None,
                        datetime(2026, 11, 9, 16, 5, tzinfo=NY), TradingMode.PAPER))
    broker.process_session(datetime(2026, 11, 10, 9, 30, tzinfo=NY), {"SPY": bar("0.50")})
    assert broker.get_account().cash == Decimal("0")
    after = datetime(2026, 11, 10, 16, 5, tzinfo=NY)
    broker.submit(Order("s", "etf", SPY, Side.SELL, 2, OrderType.MOO, None, after, TradingMode.PAPER))
    broker.submit(Order("q", "etf", qqq, Side.BUY, 1, OrderType.MOO, None, after, TradingMode.PAPER))
    # Session A: sell 1 @ 2.00 less $1 TAF funds the QQQ buy; cash back to 0.
    first = broker.process_session(datetime(2026, 11, 11, 9, 30, tzinfo=NY),
                                   {"SPY": bar("2.00", volume=2), "QQQ": bar("1.00", volume=2)})
    assert [(f.client_order_id, f.quantity) for f in first] == [("s", 1), ("q", 1)]
    assert broker.get_order_status("s") is OrderStatus.PARTIALLY_FILLED
    assert broker.get_account().cash == Decimal("0")
    # Session B: the remaining 1 @ 0.50 would owe $1 TAF on $0.50 proceeds with no cash.
    second = broker.process_session(datetime(2026, 11, 12, 9, 30, tzinfo=NY), {"SPY": bar("0.50", volume=2)})
    assert second == []
    record = broker.get_order("s")
    assert record.status is OrderStatus.CANCELLED and record.filled_quantity == 1
    assert "insufficient cash to cover sell fees" in (record.reason or "")
    account = broker.get_account()
    assert account.cash == Decimal("0")
    assert sorted((p.instrument.symbol, p.quantity) for p in account.positions) == [("QQQ", 1), ("SPY", 1)]


def test_sells_processed_first_and_dp_once_per_symbol_day(tmp_path):
    broker = india(tmp_path)
    broker.submit(mk("b", NB, Side.BUY, 100))
    broker.process_session(OPEN2, {"NIFTYBEES": bar("280")})
    later = OPEN2 + timedelta(hours=1)
    broker.submit(mk("s1", NB, Side.SELL, 40, at=later))
    broker.submit(mk("s2", NB, Side.SELL, 40, at=later))
    with pytest.raises(OrderRejectedError):  # pending sells reserve the position
        broker.submit(mk("s3", NB, Side.SELL, 40, at=later))
    fills = broker.process_session(OPEN3, {"NIFTYBEES": bar("290")})
    assert [f.client_order_id for f in fills] == ["s1", "s2"]
    assert fills[0].fees > fills[1].fees  # DP charge only on the first sell of the day


def test_cancel_and_expire(tmp_path):
    broker = india(tmp_path)
    broker.submit(mk("c", NB, Side.BUY, 10))
    broker.cancel("c")
    broker.cancel("c")  # idempotent
    assert broker.get_order_status("c") is OrderStatus.CANCELLED
    assert broker.process_session(OPEN2, {"NIFTYBEES": bar("280")}) == []
    with pytest.raises(UnknownOrderError):
        broker.cancel("nope")
    broker.submit(mk("f", NB, Side.BUY, 10, at=OPEN2))
    broker.process_session(OPEN3, {"NIFTYBEES": bar("280")})
    with pytest.raises(OrderNotCancellableError):
        broker.cancel("f")
    broker.submit(mk("e", NB, Side.BUY, 10, at=OPEN3))
    assert broker.expire_open_orders() == ["e"]
    assert broker.get_order_status("e") is OrderStatus.EXPIRED
    assert broker.open_orders() == []


def test_us_broker_and_determinism(tmp_path):
    def run(name):
        b = PaperBroker(tmp_path / name, market=Market.US, initial_cash=Decimal("100000"),
                        clock=lambda: datetime(2026, 11, 9, 17, tzinfo=NY))
        at = datetime(2026, 11, 9, 16, 5, tzinfo=NY)
        b.submit(Order("u1", "etf", SPY, Side.BUY, 10, OrderType.MOO, None, at, TradingMode.PAPER))
        f1 = b.process_session(datetime(2026, 11, 10, 9, 30, tzinfo=NY), {"SPY": bar("500")})
        b.submit(Order("u2", "etf", SPY, Side.SELL, 10, OrderType.MARKET, None,
                       datetime(2026, 11, 10, 16, 5, tzinfo=NY), TradingMode.PAPER))
        f2 = b.process_session(datetime(2026, 11, 11, 9, 30, tzinfo=NY), {"SPY": bar("510")})
        return f1 + f2, b.get_account()

    fills_a, acct_a = run("a.sqlite")
    fills_b, acct_b = run("b.sqlite")
    assert fills_a == fills_b and acct_a.cash == acct_b.cash
    assert fills_a[0].price == Decimal("500.25") and fills_a[0].fees == 0
    assert fills_a[1].price == Decimal("509.74") and fills_a[1].fees == Decimal("0.12")
    assert acct_a.cash == Decimal("100000") - Decimal("5002.50") + Decimal("5097.40") - Decimal("0.12")
    assert acct_a.currency == "USD"


def test_reopen_with_wrong_market_or_mode_fails(tmp_path):
    india(tmp_path).close()
    with pytest.raises(ValueError):
        PaperBroker(tmp_path / "paper.sqlite", market=Market.US, initial_cash=Decimal("1"))
    with pytest.raises(ValueError):
        india(tmp_path, mode=TradingMode.SANDBOX)


def test_naive_session_timestamp_rejected(tmp_path):
    with pytest.raises(ValueError):
        india(tmp_path).process_session(datetime(2026, 11, 10, 9, 15), {})


def test_mark_to_market_updates_equity(tmp_path):
    broker = india(tmp_path)
    broker.submit(mk("b", NB, Side.BUY, 100))
    broker.process_session(OPEN2, {"NIFTYBEES": bar("280")})
    broker.mark_to_market({"NIFTYBEES": Decimal("300")}, OPEN3)
    acct = broker.get_account()
    assert acct.equity == acct.cash + Decimal("30000")
