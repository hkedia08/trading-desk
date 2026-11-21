from datetime import UTC, datetime
from decimal import Decimal

import pytest

from trading_system.broker.audit import AuditIntegrityError, AuditLog
from trading_system.broker.costs import (
    IndiaCostModel,
    IndiaSecurityKind,
    USCostModel,
    USRates,
    cost_model_for,
)
from trading_system.broker.errors import OrderRejectedError
from trading_system.broker.ratelimit import RateLimiter
from trading_system.broker.rounding import floor_to_lot, is_on_tick, round_fill_price, round_to_tick
from trading_system.broker.safety import ensure_order_mode
from trading_system.core.models import (
    Instrument,
    Market,
    Order,
    OrderType,
    Side,
    TradingMode,
)

NOW = datetime(2026, 11, 7, 10, tzinfo=UTC)
REL = Instrument("RELIANCE", Market.IN, "NSE", "INR")
NB = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
GOLD = Instrument("GOLDBEES", Market.IN, "NSE", "INR")
LB = Instrument("LIQUIDBEES", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")


def order(cid="c1", qty=10, mode=TradingMode.PAPER, inst=SPY):
    return Order(cid, "momo", inst, Side.BUY, qty, OrderType.MOO, None, NOW, mode)


# ----------------------------------------------------------------------------- safety
def test_order_mode_must_match_broker_mode():
    ensure_order_mode(order(), TradingMode.PAPER)
    with pytest.raises(OrderRejectedError):
        ensure_order_mode(order(mode=TradingMode.LIVE), TradingMode.PAPER)


# ----------------------------------------------------------------------------- rounding
def test_rounding_helpers():
    assert round_to_tick(Decimal("100.123"), Decimal("0.05")) == Decimal("100.10")
    assert round_fill_price(Decimal("100.011"), SPY, Side.BUY) == Decimal("100.02")
    assert round_fill_price(Decimal("100.019"), SPY, Side.SELL) == Decimal("100.01")
    assert is_on_tick(Decimal("10.05"), Decimal("0.05")) and not is_on_tick(Decimal("10.03"), Decimal("0.05"))
    assert floor_to_lot(17, 5) == 15 and floor_to_lot(4, 5) == 0
    with pytest.raises(ValueError):
        floor_to_lot(1, 0)


# ----------------------------------------------------------------------------- costs
def test_india_stock_delivery_costs():
    model = IndiaCostModel()
    buy = model.fees(REL, Side.BUY, 100, Decimal("1002.50"))
    assert buy.items["stt"] == Decimal("100.00")         # 0.1%, rounded to rupee
    assert buy.items["stamp_duty"] == Decimal("15.04")   # 0.015% buy
    assert buy.items["exchange_txn"] == Decimal("3.08")  # 0.00307%
    assert buy.items["sebi_fee"] == Decimal("0.10")
    assert buy.items["dp_charge"] == 0
    assert buy.items["gst"] == Decimal("0.57")
    assert buy.total == Decimal("118.79")
    sell = model.fees(REL, Side.SELL, 100, Decimal("1097.25"))
    assert sell.items["stt"] == Decimal("110.00") and sell.items["stamp_duty"] == 0
    assert sell.items["dp_charge"] == Decimal("13.00")
    assert sell.total == Decimal("129.45")
    assert model.fees(REL, Side.SELL, 100, Decimal("1097.25"), first_sell_today=False).items["dp_charge"] == 0


def test_india_etf_classes():
    model = IndiaCostModel()
    assert model.fees(NB, Side.BUY, 1000, Decimal("280")).items["stt"] == 0
    assert model.fees(NB, Side.SELL, 1000, Decimal("290")).items["stt"] == Decimal("3.00")
    assert model.fees(GOLD, Side.SELL, 1000, Decimal("60")).items["stt"] == 0
    assert model.fees(LB, Side.SELL, 10, Decimal("1000")).items["dp_charge"] == Decimal("9.50")
    assert model.kind(REL) is IndiaSecurityKind.STOCK
    assert model.slippage_bps(NB, Side.BUY) == Decimal("10")
    assert model.slippage_bps(REL, Side.BUY) == Decimal("25")
    assert model.fees(REL, Side.BUY, 0, Decimal("10")).total == 0
    with pytest.raises(ValueError):
        model.fees(SPY, Side.BUY, 1, Decimal("1"))


def test_us_regulatory_fees():
    model = USCostModel()
    assert model.fees(SPY, Side.BUY, 10, Decimal("500.25")).total == 0
    sell = model.fees(SPY, Side.SELL, 10, Decimal("509.74"))
    assert sell.items["sec_fee"] == Decimal("0.11")    # 20.60/million, rounded up
    assert sell.items["finra_taf"] == Decimal("0.01")  # rounded up to a cent
    capped = model.fees(SPY, Side.SELL, 100_000, Decimal("10"))
    assert capped.items["finra_taf"] == USRates().finra_taf_max
    assert capped.items["sec_fee"] == Decimal("20.60")
    with pytest.raises(ValueError):
        model.fees(REL, Side.BUY, 1, Decimal("1"))
    assert isinstance(cost_model_for(Market.US), USCostModel)
    assert isinstance(cost_model_for(Market.IN), IndiaCostModel)


# ----------------------------------------------------------------------------- rate limiter
class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def test_rate_limiter_caps_below_sebi_threshold():
    clock = FakeClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    for _ in range(8):
        assert limiter.acquire() == 0
    assert limiter.acquire() == pytest.approx(1.0)
    stamps = []
    for _ in range(40):
        limiter.acquire()
        stamps.append(clock.t)
    for i in range(len(stamps)):
        assert sum(1 for s in stamps if stamps[i] <= s < stamps[i] + 1.0) <= 8
    with pytest.raises(ValueError):
        RateLimiter(10)
    with pytest.raises(ValueError):
        RateLimiter(0)


# ----------------------------------------------------------------------------- audit
def test_audit_log_is_hash_chained_and_tamper_evident(tmp_path):
    path = tmp_path / "audit" / "events.jsonl"
    log = AuditLog(path, clock=lambda: NOW)
    log.append("submit", client_order_id="c1", price=Decimal("1.5"), side=Side.BUY)
    log.append("fill", client_order_id="c1", qty=1)
    reopened = AuditLog(path, clock=lambda: NOW)
    reopened.append("cancel", client_order_id="c2")
    assert reopened.verify() == 3
    assert [r["event"] for r in reopened.read(client_order_id="c1")] == ["submit", "fill"]
    assert reopened.read(event="cancel")[0]["seq"] == 3
    assert reopened.read()[0]["payload"] == {"price": "1.5", "side": "BUY"}
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], lines[1].replace('"qty":1', '"qty":2'), lines[2]]) + "\n")
    with pytest.raises(AuditIntegrityError):
        AuditLog(path).verify()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    with pytest.raises(AuditIntegrityError):
        AuditLog(path).verify()


def test_audit_missing_file(tmp_path):
    log = AuditLog(tmp_path / "x.jsonl")
    assert log.verify() == 0 and log.read() == []


def test_rate_limiter_rejects_configs_that_could_exceed_sebi_rate():
    for kwargs in ({"max_per_second": 9, "window": 0.5}, {"max_per_second": 10, "window": 2.0},
                   {"max_per_second": 20, "window": 2.0}):
        with pytest.raises(ValueError):
            RateLimiter(**kwargs)
    RateLimiter(9, window=2.0)
