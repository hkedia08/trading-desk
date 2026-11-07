from datetime import datetime, timezone
from decimal import Decimal

import pytest

from trading_system.broker.audit import AuditIntegrityError, AuditLog
from trading_system.broker.costs import (
    IndiaCostModel, IndiaSecurityKind, USCostModel, USRates, cost_model_for,
)
from trading_system.broker.credentials import get_secret, redact
from trading_system.broker.errors import (
    CredentialError, LiveTradingNotAuthorizedError, OrderRejectedError,
)
from trading_system.broker.http import HttpResponse, raise_for_status
from trading_system.broker.errors import BrokerHttpError, TransientBrokerError
from trading_system.broker.idmap import OrderIdMap
from trading_system.broker.ratelimit import RateLimiter
from trading_system.broker.rounding import floor_to_lot, is_on_tick, round_fill_price, round_to_tick
from trading_system.broker.safety import (
    LIVE_CONFIRM_ENV, LIVE_CONFIRM_VALUE, ensure_order_mode, resolve_mode,
)
from trading_system.broker.errors import DuplicateOrderError
from trading_system.core.models import (
    Instrument, Market, Order, OrderType, Side, TradingMode,
)

NOW = datetime(2026, 11, 7, 10, tzinfo=timezone.utc)
REL = Instrument("RELIANCE", Market.IN, "NSE", "INR")
NB = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
GOLD = Instrument("GOLDBEES", Market.IN, "NSE", "INR")
LB = Instrument("LIQUIDBEES", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")
CONFIRM = {LIVE_CONFIRM_ENV: LIVE_CONFIRM_VALUE}


def order(cid="c1", qty=10, mode=TradingMode.PAPER, inst=SPY):
    return Order(cid, "momo", inst, Side.BUY, qty, OrderType.MOO, None, NOW, mode)


# ----------------------------------------------------------------------------- safety
@pytest.mark.parametrize("mode", [TradingMode.PAPER, TradingMode.SANDBOX])
def test_non_live_modes_always_resolve(mode):
    assert resolve_mode(mode, env={}) is mode


def test_live_requires_flag_and_env():
    with pytest.raises(LiveTradingNotAuthorizedError, match="allow_live"):
        resolve_mode(TradingMode.LIVE, env=CONFIRM)
    with pytest.raises(LiveTradingNotAuthorizedError, match=LIVE_CONFIRM_ENV):
        resolve_mode(TradingMode.LIVE, allow_live=True, env={})
    with pytest.raises(LiveTradingNotAuthorizedError):
        resolve_mode(TradingMode.LIVE, allow_live=True, env={LIVE_CONFIRM_ENV: "yes"})
    assert resolve_mode(TradingMode.LIVE, allow_live=True, env=CONFIRM) is TradingMode.LIVE


def test_unsupported_modes():
    with pytest.raises(ValueError):
        resolve_mode(TradingMode.BACKTEST, env={})
    with pytest.raises(LiveTradingNotAuthorizedError):
        resolve_mode(TradingMode.LIVE, allow_live=True, env=CONFIRM, supported=(TradingMode.PAPER,))


def test_order_mode_must_match_broker_mode():
    ensure_order_mode(order(), TradingMode.PAPER)
    with pytest.raises(OrderRejectedError):
        ensure_order_mode(order(mode=TradingMode.LIVE), TradingMode.PAPER)


# ----------------------------------------------------------------------------- credentials
def test_secret_from_env_and_missing(monkeypatch):
    monkeypatch.setattr("trading_system.broker.credentials._keyring_lookup", lambda s, n: None)
    assert get_secret("K", env={"K": "abc"}) == "abc"
    assert get_secret("K", env={}, required=False) is None
    with pytest.raises(CredentialError) as exc:
        get_secret("K", env={})
    assert "K" in str(exc.value)


def test_secret_falls_back_to_keyring(monkeypatch):
    monkeypatch.setattr("trading_system.broker.credentials._keyring_lookup",
                        lambda service, name: f"{service}:{name}")
    assert get_secret("K", env={}) == "trading_system:K"
    assert get_secret("K", env={}, use_keyring=False, required=False) is None


def test_redact():
    assert redact("supersecretvalue") == "************alue"
    assert redact(None) == "<unset>"
    assert redact("ab") == "**"


# ----------------------------------------------------------------------------- http helpers
def test_raise_for_status():
    raise_for_status(HttpResponse(200, {}), "ok")
    with pytest.raises(TransientBrokerError):
        raise_for_status(HttpResponse(429, "slow down"), "x")
    with pytest.raises(BrokerHttpError) as exc:
        raise_for_status(HttpResponse(400, "bad"), "x")
    assert exc.value.status == 400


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


# ----------------------------------------------------------------------------- id map
def test_id_map_reserve_bind_and_duplicates(tmp_path):
    ids = OrderIdMap(tmp_path / "ids.sqlite")
    rec = ids.reserve(order())
    assert rec.broker_order_id is None
    ids.bind("c1", "B1")
    assert ids.reserve(order()).broker_order_id == "B1"
    assert ids.by_broker_id("B1").client_order_id == "c1"
    with pytest.raises(DuplicateOrderError):
        ids.reserve(order(qty=11))
    ids.close()
    again = OrderIdMap(tmp_path / "ids.sqlite")
    assert [r.client_order_id for r in again.all()] == ["c1"]
    assert again.get("missing") is None and again.by_broker_id("nope") is None


def test_rate_limiter_rejects_configs_that_could_exceed_sebi_rate():
    for kwargs in ({"max_per_second": 9, "window": 0.5}, {"max_per_second": 10, "window": 2.0},
                   {"max_per_second": 20, "window": 2.0}):
        with pytest.raises(ValueError):
            RateLimiter(**kwargs)
    RateLimiter(9, window=2.0)
