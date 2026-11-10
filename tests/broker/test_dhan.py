"""DhanBroker tests. No network: every request goes to FakeTransport; instruments come from a static master."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.broker.audit import AuditLog
from trading_system.broker.dhan import (
    SANDBOX_BASE_URL,
    DhanBroker,
    DhanEndpoint,
    dhan_correlation_id,
    dhan_exception,
    map_dhan_status,
    parse_dhan_timestamp,
    synthetic_order_id,
)
from trading_system.broker.dhan_instruments import DhanInstrumentMaster, DhanSecurity
from trading_system.broker.errors import (
    BrokerHttpError,
    CredentialError,
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from trading_system.broker.http import HttpRequest, HttpResponse
from trading_system.broker.idmap import OrderIdMap
from trading_system.broker.ratelimit import RateLimiter
from trading_system.core.models import Instrument, Market, Order, OrderStatus, OrderType, Side, TradingMode

BASE = SANDBOX_BASE_URL
CLIENT_ID = "1100223344"
TOKEN = "eyJsandbox.token.SECRET999"
CREDS = {"TS_DHAN_CLIENT_ID": CLIENT_ID, "TS_DHAN_ACCESS_TOKEN": TOKEN}
NOW = datetime(2026, 11, 10, 3, 40, tzinfo=UTC)

RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR", isin="INE002A01018")
NIFTYBEES = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
AAPL = Instrument("AAPL", Market.US, "NASDAQ", "USD")
MASTER = DhanInstrumentMaster.from_securities([
    DhanSecurity("2885", "RELIANCE", "NSE", "NSE_EQ", "INE002A01018", "EQ", "ES", 1, "Reliance Industries"),
    DhanSecurity("10576", "NIFTYBEES", "NSE", "NSE_EQ", "INF204KB14I2", "EQ", "ETF", 1, "Nippon Nifty 50 ETF"),
])

Responder = HttpResponse | Exception | Callable[[HttpRequest], HttpResponse]


class FakeTransport:
    """Answers from per-(method, path) queues (last item repeats); records every request."""

    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self.routes: dict[tuple[str, str], list[Responder]] = {}

    def add(self, method: str, path: str, *responses: Responder) -> FakeTransport:
        self.routes.setdefault((method, path), []).extend(responses)
        return self

    def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        assert request.url.startswith(BASE), request.url
        key = (request.method, request.url[len(BASE):])
        queue = self.routes.get(key)
        if not queue:
            raise AssertionError(f"unexpected request {key}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(request)
        return item

    def calls(self, method: str, path: str) -> list[HttpRequest]:
        return [r for r in self.requests if r.method == method and r.url == BASE + path]


class CountingLimiter(RateLimiter):
    def __init__(self) -> None:
        super().__init__(8, clock=lambda: 0.0, sleep=lambda _: None)
        self.count = 0

    def acquire(self) -> float:
        self.count += 1
        self._stamps.clear()
        return 0.0


def ok(body: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, body)


def err(code: str, message: str, status: int = 400) -> HttpResponse:
    return HttpResponse(status, {"errorType": "Error", "errorCode": code, "errorMessage": message})


def make_order(cid: str = "IN-core-20261110-B-RELIANCE-abc", *, quantity: Any = 10,
               order_type: OrderType = OrderType.MOO, instrument: Instrument = RELIANCE, side: Side = Side.BUY,
               mode: TradingMode = TradingMode.SANDBOX, limit: Decimal | None = None) -> Order:
    return Order(cid, "IN-core", instrument, side, quantity, order_type, limit, NOW, mode, "IN-core")


def broker(transport: FakeTransport | None = None, **kwargs: Any) -> DhanBroker:
    kwargs.setdefault("env", CREDS)
    kwargs.setdefault("instruments", MASTER)
    kwargs.setdefault("order_rate_limiter", CountingLimiter())
    kwargs.setdefault("read_rate_limiter", CountingLimiter())
    return DhanBroker(transport=transport or FakeTransport(), use_keyring=False, clock=lambda: NOW, **kwargs)


def not_found(transport: FakeTransport, order: Order) -> FakeTransport:
    corr = dhan_correlation_id(order)
    return transport.add("GET", f"/orders/external/{corr}", err("DH-907", "No order found", 404)) \
        .add("GET", "/orders", ok([]))


# ---------------------------------------------------------------- safety / construction

def test_default_is_sandbox_endpoint() -> None:
    b = broker()
    assert b.mode is TradingMode.SANDBOX and b.endpoint is DhanEndpoint.SANDBOX and not b.dry_run
    assert b.base_url == "https://sandbox.dhan.co/v2"


def test_live_is_never_possible() -> None:
    env = {**CREDS, "TS_LIVE_CONFIRM": "I_UNDERSTAND_LIVE_RISK"}
    with pytest.raises(LiveTradingNotAuthorizedError, match="not wired"):
        DhanBroker(mode=TradingMode.LIVE, env=env, use_keyring=False)


@pytest.mark.parametrize("url", ["https://api.dhan.co/v2", "https://API.DHAN.CO/v2/"])
def test_production_host_refused(url: str) -> None:
    with pytest.raises(LiveTradingNotAuthorizedError, match="production"):
        broker(base_url=url)


def test_backtest_mode_rejected() -> None:
    with pytest.raises(ValueError):
        broker(mode=TradingMode.BACKTEST)


def test_repr_redacts_credentials() -> None:
    text = repr(broker())
    assert TOKEN not in text and CLIENT_ID not in text and "<set>" in text


def test_bad_amo_time() -> None:
    with pytest.raises(ValueError):
        broker(amo_time="CLOSE")


# ---------------------------------------------------------------- helpers

def test_correlation_id_is_short_deterministic_and_allowed_chars() -> None:
    order = make_order("x" * 80)
    corr = dhan_correlation_id(order)
    assert corr == dhan_correlation_id(order)
    assert len(corr) <= 30 and re.fullmatch(r"[A-Za-z0-9_-]+", corr)
    assert corr != dhan_correlation_id(make_order("y" * 80))


@pytest.mark.parametrize(("raw", "filled", "expected"), [
    ("TRANSIT", 0, OrderStatus.SUBMITTED), ("PENDING", 0, OrderStatus.SUBMITTED),
    ("PENDING", 3, OrderStatus.PARTIALLY_FILLED), ("PART_TRADED", 3, OrderStatus.PARTIALLY_FILLED),
    ("TRADED", 10, OrderStatus.FILLED), ("REJECTED", 0, OrderStatus.REJECTED),
    ("CANCELLED", 0, OrderStatus.CANCELLED), ("EXPIRED", 0, OrderStatus.EXPIRED),
    ("CLOSED", 0, OrderStatus.SUBMITTED), ("weird", 0, OrderStatus.SUBMITTED),
])
def test_status_mapping(raw: str, filled: int, expected: OrderStatus) -> None:
    assert map_dhan_status(raw, filled) is expected


def test_timestamp_parsing() -> None:
    parsed = parse_dhan_timestamp("2026-11-10 09:15:03")
    assert parsed is not None and parsed.utcoffset() == timedelta(hours=5, minutes=30)
    assert parse_dhan_timestamp("NA") is None and parse_dhan_timestamp(None) is None


@pytest.mark.parametrize(("status", "code", "write", "exc"), [
    (401, "DH-901", True, CredentialError), (403, "DH-902", False, CredentialError),
    (429, "DH-904", True, TransientBrokerError), (500, "DH-908", False, TransientBrokerError),
    (502, None, True, TransientBrokerError), (400, "DH-909", True, TransientBrokerError),
    (400, "DH-905", True, OrderRejectedError), (400, "DH-906", True, OrderRejectedError),
    (400, "DH-903", True, OrderRejectedError), (400, "DH-905", False, BrokerHttpError),
    (400, "DH-910", True, BrokerHttpError), (400, None, True, OrderRejectedError),
])
def test_error_mapping(status: int, code: str | None, write: bool, exc: type[Exception]) -> None:
    body = {"errorCode": code, "errorType": "t", "errorMessage": "m"} if code else "boom"
    assert type(dhan_exception(status, body, "ctx", order_write=write)) is exc


def test_credential_error_explains_token_renewal() -> None:
    assert "24 h" in str(dhan_exception(401, {"errorCode": "DH-901", "errorMessage": "expired"}, "ctx"))


# ---------------------------------------------------------------- request building / validation

def test_moo_becomes_cnc_amo_market_with_security_id() -> None:
    req = broker().build_order_request(make_order())
    assert req.body == {
        "dhanClientId": CLIENT_ID, "correlationId": dhan_correlation_id(make_order()), "transactionType": "BUY",
        "exchangeSegment": "NSE_EQ", "productType": "CNC", "orderType": "MARKET", "validity": "DAY",
        "securityId": "2885", "quantity": 10, "disclosedQuantity": 0, "price": 0, "triggerPrice": 0,
        "afterMarketOrder": True, "amoTime": "OPEN"}
    assert CLIENT_ID not in str(req.redacted())


def test_market_order_is_not_amo() -> None:
    body = broker(amo_time="PRE_OPEN").build_order_request(make_order(order_type=OrderType.MARKET)).body
    assert body["afterMarketOrder"] is False and "amoTime" not in body


def test_amo_time_option() -> None:
    assert broker(amo_time="pre_open").build_order_request(make_order()).body["amoTime"] == "PRE_OPEN"


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"instrument": AAPL}, "Indian"),
    ({"quantity": Decimal("1.5")}, "whole shares"),
    ({"quantity": 0}, "positive"),
    ({"order_type": OrderType.LIMIT, "limit": Decimal("100")}, "not supported"),
    ({"instrument": Instrument("NOPE", Market.IN, "NSE", "INR")}, "not found"),
    ({"instrument": Instrument("RELIANCE", Market.IN, "NSE", "INR", isin="INE000000000")}, "ISIN mismatch"),
    ({"instrument": Instrument("RELIANCE", Market.IN, "MCX", "INR")}, "exchange"),
])
def test_validation_rejects(kwargs: dict[str, Any], match: str, tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    transport = FakeTransport()
    with pytest.raises(OrderRejectedError, match=match):
        broker(transport, audit=audit).submit(make_order(**kwargs))
    assert transport.requests == []
    assert audit.read(event="dhan_validation_error")


def test_mode_mismatch_rejected() -> None:
    with pytest.raises(OrderRejectedError, match="mode"):
        broker().submit(make_order(mode=TradingMode.PAPER))


# ---------------------------------------------------------------- dry run

def test_dry_run_never_sends_writes(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    transport = FakeTransport()
    b = broker(transport, endpoint=DhanEndpoint.DRY_RUN, audit=audit)
    order = make_order()
    assert b.submit(order) == synthetic_order_id(order.client_order_id)
    assert b.submit(order) == synthetic_order_id(order.client_order_id)
    assert b.get_order_status(order.client_order_id) is OrderStatus.SUBMITTED
    b.cancel(order.client_order_id)
    assert b.get_order_status(order.client_order_id) is OrderStatus.CANCELLED
    assert b.get_fills(NOW) == []
    assert transport.requests == []
    [event] = audit.read(event="dhan_dry_run_submit")
    assert event["payload"]["body"]["securityId"] == "2885"
    assert TOKEN not in (tmp_path / "a.jsonl").read_text() and CLIENT_ID not in (tmp_path / "a.jsonl").read_text()


def test_dry_run_without_credentials_still_validates_but_reads_fail() -> None:
    b = broker(FakeTransport(), endpoint=DhanEndpoint.DRY_RUN, env={})
    assert b.submit(make_order()).startswith("dhan-dryrun-")
    with pytest.raises(CredentialError):
        b.get_account()


# ---------------------------------------------------------------- sandbox submit / idempotency

def test_sandbox_submit_checks_correlation_then_posts(tmp_path: Path) -> None:
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders",
                                                      ok({"orderId": "5501", "orderStatus": "PENDING"}))
    limiter = CountingLimiter()
    b = broker(transport, audit=AuditLog(tmp_path / "a.jsonl"), order_rate_limiter=limiter)
    assert b.submit(order) == "5501"
    [post] = transport.calls("POST", "/orders")
    assert post.json_body is not None and post.json_body["correlationId"] == dhan_correlation_id(order)
    assert post.headers["access-token"] == TOKEN and post.headers["client-id"] == CLIENT_ID
    assert limiter.count == 1  # only the write used the order limiter
    # Replay: bound locally -> no second POST and no lookups.
    assert b.submit(order) == "5501"
    assert len(transport.calls("POST", "/orders")) == 1


def test_restart_recovers_by_correlation_without_second_post() -> None:
    order = make_order()
    first = FakeTransport().add("GET", f"/orders/external/{dhan_correlation_id(order)}", ok({}, 404)) \
        .add("GET", "/orders", ok([])).add("POST", "/orders", TransientBrokerError("timeout"))
    with pytest.raises(TransientBrokerError):
        broker(first).submit(order)
    second = FakeTransport().add("GET", f"/orders/external/{dhan_correlation_id(order)}",
                                 ok({"orderId": "77", "correlationId": dhan_correlation_id(order)}))
    assert broker(second).submit(order) == "77"
    assert second.calls("POST", "/orders") == []


def test_recovery_via_order_book_scan() -> None:
    order = make_order()
    corr = dhan_correlation_id(order)
    transport = FakeTransport().add("GET", f"/orders/external/{corr}", ok([])) \
        .add("GET", "/orders", ok([{"orderId": "88", "correlationId": corr}]))
    assert broker(transport).submit(order) == "88"
    assert transport.calls("POST", "/orders") == []


def test_ambiguous_lookup_refuses_to_send() -> None:
    order = make_order()
    transport = FakeTransport().add("GET", f"/orders/external/{dhan_correlation_id(order)}",
                                    err("DH-910", "something odd", 400))
    with pytest.raises(TransientBrokerError, match="not resending"):
        broker(transport).submit(order)
    assert transport.calls("POST", "/orders") == []


def test_expired_token_on_lookup_is_credential_error() -> None:
    order = make_order()
    transport = FakeTransport().add("GET", f"/orders/external/{dhan_correlation_id(order)}",
                                    err("DH-901", "Invalid token", 401))
    with pytest.raises(CredentialError):
        broker(transport).submit(order)


def test_submit_rejection_mapped(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders", err("DH-906", "Insufficient funds"))
    with pytest.raises(OrderRejectedError, match="DH-906"):
        broker(transport, audit=audit).submit(order)
    assert audit.read(event="dhan_submit_error")


def test_submit_rate_limited_is_transient() -> None:
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders", err("DH-904", "Too many requests", 429))
    with pytest.raises(TransientBrokerError):
        broker(transport).submit(order)


def test_submit_without_order_id_is_transient() -> None:
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders", ok({"orderStatus": "TRANSIT"}))
    with pytest.raises(TransientBrokerError, match="correlationId"):
        broker(transport).submit(order)


def test_immediate_rejected_status_raises_but_binds() -> None:
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders",
                                                      ok({"orderId": "9", "orderStatus": "REJECTED"}))
    b = broker(transport)
    with pytest.raises(OrderRejectedError):
        b.submit(order)
    record = b.id_map.get(order.client_order_id)
    assert record is not None and record.broker_order_id == "9"


def test_reusing_client_id_with_different_payload() -> None:
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders", ok({"orderId": "1"}))
    b = broker(transport)
    b.submit(order)
    with pytest.raises(DuplicateOrderError):
        b.submit(make_order(quantity=11))


# ---------------------------------------------------------------- status / cancel

def submitted(order: Order, broker_id: str = "5501") -> tuple[DhanBroker, FakeTransport]:
    transport = not_found(FakeTransport(), order).add("POST", "/orders", ok({"orderId": broker_id}))
    b = broker(transport)
    b.submit(order)
    return b, transport


def test_status_and_partial() -> None:
    order = make_order()
    b, transport = submitted(order)
    transport.add("GET", "/orders/5501", ok({"orderId": "5501", "orderStatus": "PENDING", "filledQty": 4}),
                  ok({"orderId": "5501", "orderStatus": "TRADED", "filledQty": 10}))
    assert b.get_order_status(order.client_order_id) is OrderStatus.PARTIALLY_FILLED
    assert b.get_order_status(order.client_order_id) is OrderStatus.FILLED


def test_status_of_unknown_and_unsent() -> None:
    with pytest.raises(UnknownOrderError):
        broker().get_order_status("nope")
    order = make_order()
    id_map = OrderIdMap()
    id_map.reserve(order)  # crashed before the POST
    assert broker(not_found(FakeTransport(), order), id_map=id_map).get_order_status(
        order.client_order_id) is OrderStatus.NEW


def test_cancel_paths() -> None:
    order = make_order()
    b, transport = submitted(order)
    transport.add("GET", "/orders/5501", ok({"orderStatus": "PENDING"}))
    transport.add("DELETE", "/orders/5501", ok({"orderId": "5501", "orderStatus": "CANCELLED"}, 202))
    b.cancel(order.client_order_id)
    assert len(transport.calls("DELETE", "/orders/5501")) == 1

    other = make_order("other-1")
    b2, t2 = submitted(other, "6")
    t2.add("GET", "/orders/6", ok({"orderStatus": "TRADED"}))
    with pytest.raises(OrderNotCancellableError):
        b2.cancel(other.client_order_id)
    t3_order = make_order("other-2")
    b3, t3 = submitted(t3_order, "7")
    t3.add("GET", "/orders/7", ok({"orderStatus": "CANCELLED"}))
    b3.cancel(t3_order.client_order_id)
    assert t3.calls("DELETE", "/orders/7") == []


# ---------------------------------------------------------------- fills / account

def test_fills_map_known_orders_and_audit_foreign(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders", ok({"orderId": "5501"}))
    b = broker(transport, audit=audit)
    b.submit(order)
    transport.add("GET", "/trades", ok([
        {"orderId": "5501", "exchangeTradeId": "t1", "transactionType": "BUY", "tradingSymbol": "RELIANCE",
         "tradedQuantity": 6, "tradedPrice": 1300.5, "exchangeTime": "2026-11-10 09:15:01"},
        {"orderId": "5501", "exchangeTradeId": "t2", "transactionType": "BUY", "tradingSymbol": "RELIANCE",
         "tradedQuantity": 4, "tradedPrice": 1301, "exchangeTime": "2026-11-10 09:15:02"},
        {"orderId": "999", "exchangeTradeId": "t9", "transactionType": "SELL", "tradingSymbol": "TCS",
         "tradedQuantity": 1, "tradedPrice": 3000, "exchangeTime": "2026-11-10 09:15:03"},
    ]))
    fills = b.get_fills(NOW - timedelta(days=1))
    assert [(f.quantity, f.price) for f in fills] == [(6, Decimal("1300.5")), (4, Decimal("1301"))]
    assert all(f.client_order_id == order.client_order_id and f.fees > 0 for f in fills)
    assert fills[0].instrument == RELIANCE
    b.get_fills(NOW - timedelta(days=1))
    assert len(audit.read(event="dhan_foreign_trade")) == 1
    assert b.get_fills(datetime(2026, 11, 11, tzinfo=UTC)) == []
    with pytest.raises(ValueError):
        b.get_fills(datetime(2026, 11, 10))


def test_account_merges_holdings_and_cnc_positions() -> None:
    transport = FakeTransport() \
        .add("GET", "/fundlimit", ok({"availabelBalance": 50000.5, "sodLimit": 60000})) \
        .add("GET", "/holdings", ok([
            {"exchange": "ALL", "tradingSymbol": "RELIANCE", "isin": "INE002A01018", "totalQty": 10,
             "dpQty": 10, "t1Qty": 0, "avgCostPrice": 1200},
            {"exchange": "NSE", "tradingSymbol": "NIFTYBEES", "totalQty": 5, "avgCostPrice": 280}])) \
        .add("GET", "/positions", ok([
            {"tradingSymbol": "RELIANCE", "exchangeSegment": "NSE_EQ", "productType": "CNC", "netQty": 5,
             "buyAvg": 1300},
            {"tradingSymbol": "NIFTYBEES", "exchangeSegment": "NSE_EQ", "productType": "CNC", "netQty": -5},
            {"tradingSymbol": "SBIN", "exchangeSegment": "NSE_EQ", "productType": "INTRADAY", "netQty": 3},
            {"tradingSymbol": "NIFTY25NOV", "exchangeSegment": "NSE_FNO", "productType": "CNC", "netQty": 1}]))
    account = broker(transport).get_account()
    assert account.cash == Decimal("50000.5") and account.currency == "INR"
    [pos] = account.positions
    assert pos.instrument.symbol == "RELIANCE" and pos.quantity == 15
    assert pos.avg_cost == (Decimal(1200) * 10 + Decimal(1300) * 5) / 15
    assert account.equity == Decimal("50000.5") + pos.avg_cost * 15
    assert CLIENT_ID not in account.account_id


def test_empty_holdings_error_is_empty_list() -> None:
    transport = FakeTransport().add("GET", "/fundlimit", ok({"availableBalance": "10"})) \
        .add("GET", "/holdings", err("DH-1111", "No holdings available", 400)).add("GET", "/positions", ok([]))
    account = broker(transport).get_account()
    assert account.positions == () and account.cash == Decimal(10)


def test_account_requires_credentials() -> None:
    with pytest.raises(CredentialError):
        broker(env={}).get_account()


def test_check_is_read_only() -> None:
    transport = FakeTransport().add("GET", "/fundlimit", ok({"availabelBalance": 1})) \
        .add("GET", "/holdings", ok([])).add("GET", "/positions", ok([])).add("GET", "/orders", ok([]))
    out = broker(transport).check()
    assert out["credentials"] and out["instruments_nse"] == 2
    assert {r.method for r in transport.requests} == {"GET"}


# ---------------------------------------------------------------- official documentation samples
# Response bodies copied from https://dhanhq.co/docs/v2 (orders, portfolio, funds pages; fetched 2026-11-10).
# Live sandbox access needs a KYC'd Dhan account, so these documented shapes are the recorded fixtures.

DOC_PLACE = {"orderId": "112111182198", "orderStatus": "PENDING"}
DOC_ORDER = {
    "dhanClientId": "1000000003", "orderId": "112111182198", "correlationId": "123abc678", "orderStatus": "PENDING",
    "transactionType": "BUY", "exchangeSegment": "NSE_EQ", "productType": "INTRADAY", "orderType": "MARKET",
    "validity": "DAY", "tradingSymbol": "", "securityId": "11536", "quantity": 5, "disclosedQuantity": 0,
    "price": 0.0, "triggerPrice": 0.0, "afterMarketOrder": False, "boProfitValue": 0.0, "boStopLossValue": 0.0,
    "legName": None, "createTime": "2021-11-24 13:33:03", "updateTime": "2021-11-24 13:33:03",
    "exchangeTime": "2021-11-24 13:33:03", "drvExpiryDate": None, "drvOptionType": None, "drvStrikePrice": 0.0,
    "omsErrorCode": None, "omsErrorDescription": None, "algoId": "string", "remainingQuantity": 5,
    "averageTradedPrice": 0, "filledQty": 0}
DOC_TRADE = {
    "dhanClientId": "1000000009", "orderId": "112111182045", "exchangeOrderId": "15112111182045",
    "exchangeTradeId": "15112111182045", "transactionType": "BUY", "exchangeSegment": "NSE_EQ",
    "productType": "INTRADAY", "orderType": "LIMIT", "tradingSymbol": "TCS", "securityId": "11536",
    "tradedQuantity": 40, "tradedPrice": 3345.8, "createTime": "2021-03-10 11:20:06",
    "updateTime": "2021-11-25 17:35:12", "exchangeTime": "2021-11-25 17:35:12", "drvExpiryDate": None,
    "drvOptionType": None, "drvStrikePrice": 0.0}
DOC_HOLDING = {"exchange": "ALL", "tradingSymbol": "HDFC", "securityId": "1330", "isin": "INE001A01036",
               "totalQty": 1000, "dpQty": 1000, "t1Qty": 0, "availableQty": 1000, "collateralQty": 0,
               "avgCostPrice": 2655.0}
DOC_POSITION = {
    "dhanClientId": "1000000009", "tradingSymbol": "TCS", "securityId": "11536", "positionType": "LONG",
    "exchangeSegment": "NSE_EQ", "productType": "CNC", "buyAvg": 3345.8, "buyQty": 40, "costPrice": 3215.0,
    "sellAvg": 0.0, "sellQty": 0, "netQty": 40, "realizedProfit": 0.0, "unrealizedProfit": 6122.0,
    "rbiReferenceRate": 1.0, "multiplier": 1, "carryForwardBuyQty": 0, "carryForwardSellQty": 0,
    "carryForwardBuyValue": 0.0, "carryForwardSellValue": 0.0, "dayBuyQty": 40, "daySellQty": 0,
    "dayBuyValue": 133832.0, "daySellValue": 0.0, "drvExpiryDate": "0001-01-01", "drvOptionType": None,
    "drvStrikePrice": 0.0, "crossCurrency": False}
DOC_FUNDS = {"dhanClientId": "1000000009", "availabelBalance": 98440.0, "sodLimit": 113642, "collateralAmount": 0.0,
             "receiveableAmount": 0.0, "utilizedAmount": 15202.0, "blockedPayoutAmount": 0.0,
             "withdrawableBalance": 98310.0}


def test_documented_place_status_and_lookup_shapes() -> None:
    order = make_order()
    transport = not_found(FakeTransport(), order).add("POST", "/orders", ok(DOC_PLACE))
    b = broker(transport)
    assert b.submit(order) == "112111182198"
    transport.add("GET", "/orders/112111182198", ok(DOC_ORDER))
    assert b.get_order_status(order.client_order_id) is OrderStatus.SUBMITTED
    # The documented by-correlation response is a single order object.
    corr = dhan_correlation_id(order)
    other = FakeTransport().add("GET", f"/orders/external/{corr}", ok({**DOC_ORDER, "correlationId": corr}))
    assert broker(other).submit(order) == "112111182198"


def test_documented_trade_maps_to_fill() -> None:
    order = make_order(instrument=Instrument("TCS", Market.IN, "NSE", "INR"), order_type=OrderType.MARKET,
                       quantity=40)
    master = DhanInstrumentMaster.from_securities([DhanSecurity("11536", "TCS", "NSE", "NSE_EQ", "INE467B01029",
                                                                "EQ", "ES", 1, "TCS")])
    transport = not_found(FakeTransport(), order).add("POST", "/orders", ok({"orderId": "112111182045"}))
    b = broker(transport, instruments=master)
    b.submit(order)
    transport.add("GET", "/trades", ok([DOC_TRADE]))
    [fill] = b.get_fills(datetime(2021, 11, 25, tzinfo=UTC))
    assert (fill.quantity, fill.price, fill.side) == (40, Decimal("3345.8"), Side.BUY)
    assert fill.filled_at == datetime(2021, 11, 25, 12, 5, 12, tzinfo=UTC)


def test_documented_account_shapes() -> None:
    transport = FakeTransport().add("GET", "/fundlimit", ok(DOC_FUNDS)).add("GET", "/holdings", ok([DOC_HOLDING])) \
        .add("GET", "/positions", ok([DOC_POSITION]))
    account = broker(transport).get_account()
    assert account.cash == Decimal("98440.0")
    assert [(p.instrument.symbol, p.quantity, p.instrument.exchange) for p in account.positions] == \
        [("HDFC", 1000, "NSE"), ("TCS", 40, "NSE")]
    assert account.positions[0].instrument.isin == "INE001A01036"



# ---------------------------------------------------------------- cross-day resend guard (review finding)

def test_send_attempted_on_earlier_day_is_never_resent(tmp_path: Path) -> None:
    from trading_system.broker.errors import AmbiguousOrderStateError

    order = make_order()
    id_map = OrderIdMap(tmp_path / "ids.sqlite")
    day1 = not_found(FakeTransport(), order).add("POST", "/orders", TransientBrokerError("timeout"))
    with pytest.raises(TransientBrokerError):
        broker(day1, id_map=id_map).submit(order)
    # Same day: Dhan's book is authoritative for today, so a retry after "not found" may send again.
    same_day = not_found(FakeTransport(), order).add("POST", "/orders", ok({"orderId": "42"}))
    other = make_order("other-same-day")
    broker(not_found(same_day, other), id_map=id_map).submit(other)
    # Next IST day: the earlier attempt is invisible to Dhan's lookups -> ambiguous, never resent.
    next_day = not_found(FakeTransport(), order)
    later = DhanBroker(transport=next_day, env=CREDS, use_keyring=False, instruments=MASTER, id_map=id_map,
                       order_rate_limiter=CountingLimiter(), read_rate_limiter=CountingLimiter(),
                       clock=lambda: NOW + timedelta(days=1))
    with pytest.raises(AmbiguousOrderStateError, match="NOT resent"):
        later.submit(order)
    with pytest.raises(AmbiguousOrderStateError):
        later.get_order_status(order.client_order_id)
    with pytest.raises(AmbiguousOrderStateError):
        later.cancel(order.client_order_id)
    assert next_day.calls("POST", "/orders") == []


def test_oms_keeps_cross_day_ambiguous_order_unresolved(tmp_path: Path) -> None:
    from trading_system.broker.errors import AmbiguousOrderStateError

    order = make_order()
    id_map = OrderIdMap()
    id_map.reserve(order)
    id_map.mark_attempted(order.client_order_id, NOW - timedelta(days=1))
    b = broker(not_found(FakeTransport(), order), id_map=id_map)
    with pytest.raises(AmbiguousOrderStateError):
        b.submit(order)
    assert id_map.attempted_at(order.client_order_id) == NOW - timedelta(days=1)
