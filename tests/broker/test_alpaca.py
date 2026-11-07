from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from trading_system.broker import credentials
from trading_system.broker.alpaca import (
    LIVE_BASE_URL,
    PAPER_BASE_URL,
    AlpacaBroker,
    map_alpaca_status,
)
from trading_system.broker.audit import AuditLog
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
from trading_system.core.models import (
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Side,
    TradingMode,
)

KEY_ID = "PKTESTKEYID12345"
SECRET = "super-secret-value-XYZ987"
ENV = {"ALPACA_API_KEY_ID": KEY_ID, "ALPACA_API_SECRET_KEY": SECRET}
LIVE_ENV = {**ENV, "TS_LIVE_CONFIRM": "I_UNDERSTAND_LIVE_RISK"}
NOW = datetime(2026, 11, 6, 15, 0, tzinfo=UTC)
SPY = Instrument("SPY", Market.US, "ARCA", "USD")
AAPL = Instrument("AAPL", Market.US, "NASDAQ", "USD")

Responder = HttpResponse | Exception | Callable[[HttpRequest], HttpResponse]


class FakeTransport:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self.routes: dict[tuple[str, str], list[Responder]] = {}

    def add(self, method: str, path: str, *responses: Responder) -> None:
        self.routes.setdefault((method, path), []).extend(responses)

    def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        assert request.url.startswith(PAPER_BASE_URL) or request.url.startswith(LIVE_BASE_URL)
        path = request.url.split(".markets", 1)[1]
        queue = self.routes.get((request.method, path))
        if not queue:
            raise AssertionError(f"Unexpected request {request.method} {path}")
        responder = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(responder, Exception):
            raise responder
        if callable(responder):
            return responder(request)
        return responder

    def calls(self, method: str, path: str) -> list[HttpRequest]:
        return [r for r in self.requests
                if r.method == method and r.url.endswith(path)]


class CountingLimiter(RateLimiter):
    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def acquire(self) -> float:
        self.count += 1
        return 0.0


@pytest.fixture(autouse=True)
def no_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "_keyring_lookup", lambda service, name: None)


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def audit(tmp_path: Any) -> AuditLog:
    return AuditLog(tmp_path / "audit.jsonl", clock=lambda: NOW)


@pytest.fixture
def limiter() -> CountingLimiter:
    return CountingLimiter()


@pytest.fixture
def broker(transport: FakeTransport, audit: AuditLog, limiter: CountingLimiter) -> AlpacaBroker:
    return AlpacaBroker(env=ENV, transport=transport, audit=audit, rate_limiter=limiter,
                        clock=lambda: NOW)


def make_order(cid: str = "mom-20261106-SPY-B", *, instrument: Instrument = SPY,
               side: Side = Side.BUY, quantity: int = 10, order_type: OrderType = OrderType.MARKET,
               limit_price: Decimal | None = None,
               mode: TradingMode = TradingMode.PAPER) -> Order:
    return Order(cid, "momentum", instrument, side, quantity, order_type, limit_price, NOW, mode,
                 tag="rebalance")


def ok_order(broker_id: str, cid: str, *, status: str = "accepted", symbol: str = "SPY",
             side: str = "buy", qty: str = "10") -> HttpResponse:
    return HttpResponse(200, {"id": broker_id, "client_order_id": cid, "status": status,
                              "symbol": symbol, "side": side, "qty": qty})


# ---------------------------------------------------------------- construction / mode gating

def test_default_mode_is_paper_endpoint(broker: AlpacaBroker) -> None:
    assert broker.mode is TradingMode.PAPER
    assert broker.base_url == PAPER_BASE_URL


def test_sandbox_uses_paper_endpoint(transport: FakeTransport) -> None:
    b = AlpacaBroker(mode=TradingMode.SANDBOX, env=ENV, transport=transport)
    assert b.base_url == PAPER_BASE_URL


def test_live_without_allow_flag_refused(transport: FakeTransport) -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        AlpacaBroker(mode=TradingMode.LIVE, env=LIVE_ENV, transport=transport)


def test_live_without_env_confirmation_refused(transport: FakeTransport) -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        AlpacaBroker(mode=TradingMode.LIVE, allow_live=True, env=ENV, transport=transport)


def test_live_with_both_opt_ins_uses_live_url(transport: FakeTransport) -> None:
    with pytest.raises(ValueError, match="OrderIdMap"):
        AlpacaBroker(mode=TradingMode.LIVE, allow_live=True, env=LIVE_ENV, transport=transport)
    b = AlpacaBroker(mode=TradingMode.LIVE, allow_live=True, env=LIVE_ENV, transport=transport,
                     id_map=OrderIdMap())
    assert b.mode is TradingMode.LIVE
    assert b.base_url == LIVE_BASE_URL


def test_backtest_mode_rejected(transport: FakeTransport) -> None:
    with pytest.raises(ValueError):
        AlpacaBroker(mode=TradingMode.BACKTEST, env=ENV, transport=transport)


@pytest.mark.parametrize("url", ["https://api.alpaca.markets", "https://API.alpaca.markets/",
                                 "http://api.alpaca.markets/v2"])
def test_paper_mode_refuses_live_base_url(url: str, transport: FakeTransport) -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        AlpacaBroker(env=ENV, transport=transport, base_url=url)


def test_paper_mode_accepts_custom_paper_url(transport: FakeTransport) -> None:
    b = AlpacaBroker(env=ENV, transport=transport, base_url="https://paper-api.alpaca.markets/")
    assert b.base_url == PAPER_BASE_URL


@pytest.mark.parametrize("missing", ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"])
def test_missing_credentials(missing: str, transport: FakeTransport) -> None:
    env = {k: v for k, v in ENV.items() if k != missing}
    with pytest.raises(CredentialError) as info:
        AlpacaBroker(env=env, transport=transport)
    assert missing in str(info.value)
    assert SECRET not in str(info.value)


def test_repr_redacts_secrets(broker: AlpacaBroker) -> None:
    text = repr(broker)
    assert SECRET not in text
    assert KEY_ID not in text
    assert "PAPER" in text


# ---------------------------------------------------------------- submit

def test_submit_market_body_and_headers(broker: AlpacaBroker, transport: FakeTransport) -> None:
    order = make_order()
    transport.add("POST", "/v2/orders", ok_order("b-1", order.client_order_id))
    assert broker.submit(order) == "b-1"
    (req,) = transport.requests
    assert req.url == f"{PAPER_BASE_URL}/v2/orders"
    assert req.json_body == {"symbol": "SPY", "qty": "10", "side": "buy", "type": "market",
                             "time_in_force": "day", "client_order_id": order.client_order_id}
    assert req.headers["APCA-API-KEY-ID"] == KEY_ID
    assert req.headers["APCA-API-SECRET-KEY"] == SECRET
    assert broker.id_map.get(order.client_order_id) is not None
    record = broker.id_map.get(order.client_order_id)
    assert record is not None and record.broker_order_id == "b-1"


def test_submit_limit_body(broker: AlpacaBroker, transport: FakeTransport) -> None:
    order = make_order("lim-1", side=Side.SELL, order_type=OrderType.LIMIT,
                       limit_price=Decimal("512.35"))
    transport.add("POST", "/v2/orders", ok_order("b-2", "lim-1", side="sell"))
    broker.submit(order)
    body = transport.requests[0].json_body
    assert body is not None
    assert body["type"] == "limit" and body["limit_price"] == "512.35"
    assert body["side"] == "sell" and body["time_in_force"] == "day"
    assert isinstance(body["qty"], str)


def test_submit_moo_uses_opg(broker: AlpacaBroker, transport: FakeTransport) -> None:
    order = make_order("moo-1", order_type=OrderType.MOO)
    transport.add("POST", "/v2/orders", ok_order("b-3", "moo-1"))
    broker.submit(order)
    body = transport.requests[0].json_body
    assert body is not None
    assert body["type"] == "market" and body["time_in_force"] == "opg"
    assert "limit_price" not in body


def test_idempotent_resubmit_skips_http(broker: AlpacaBroker, transport: FakeTransport) -> None:
    order = make_order()
    transport.add("POST", "/v2/orders", ok_order("b-1", order.client_order_id))
    assert broker.submit(order) == "b-1"
    assert broker.submit(order) == "b-1"
    assert len(transport.requests) == 1


def test_payload_mismatch_raises_duplicate(broker: AlpacaBroker, transport: FakeTransport) -> None:
    transport.add("POST", "/v2/orders", ok_order("b-1", "dup"))
    broker.submit(make_order("dup"))
    with pytest.raises(DuplicateOrderError):
        broker.submit(make_order("dup", quantity=11))
    assert len(transport.requests) == 1


def test_422_duplicate_client_id_recovers_via_lookup(broker: AlpacaBroker,
                                                     transport: FakeTransport) -> None:
    order = make_order("dup-422")
    transport.add("POST", "/v2/orders", HttpResponse(
        422, {"code": 40010001, "message": "client_order_id must be unique"}))
    transport.add("GET", "/v2/orders:by_client_order_id", ok_order("b-existing", "dup-422"))
    assert broker.submit(order) == "b-existing"
    lookup = transport.calls("GET", "/v2/orders:by_client_order_id")
    assert lookup[0].params == {"client_order_id": "dup-422"}
    record = broker.id_map.get("dup-422")
    assert record is not None and record.broker_order_id == "b-existing"


def test_422_lookup_with_different_order_is_duplicate(broker: AlpacaBroker,
                                                      transport: FakeTransport) -> None:
    transport.add("POST", "/v2/orders", HttpResponse(422, {"message": "client_order_id must be unique"}))
    transport.add("GET", "/v2/orders:by_client_order_id",
                  ok_order("b-other", "x", symbol="TSLA"))
    with pytest.raises(DuplicateOrderError):
        broker.submit(make_order("x"))


def test_422_without_existing_order_is_rejected(broker: AlpacaBroker,
                                                transport: FakeTransport) -> None:
    transport.add("POST", "/v2/orders", HttpResponse(422, {"message": "qty must be > 0"}))
    transport.add("GET", "/v2/orders:by_client_order_id", HttpResponse(404, {"message": "not found"}))
    with pytest.raises(OrderRejectedError, match="qty must be > 0"):
        broker.submit(make_order("bad"))


def test_transient_error_then_retry_without_duplicate(broker: AlpacaBroker,
                                                      transport: FakeTransport) -> None:
    order = make_order("retry-1")
    transport.add("POST", "/v2/orders", TransientBrokerError("timeout"),
                  HttpResponse(422, {"message": "client_order_id must be unique"}))
    transport.add("GET", "/v2/orders:by_client_order_id", ok_order("b-r", "retry-1"))
    with pytest.raises(TransientBrokerError):
        broker.submit(order)
    assert broker.submit(order) == "b-r"
    posts = transport.calls("POST", "/v2/orders")
    assert len(posts) == 2
    assert all(p.json_body is not None and p.json_body["client_order_id"] == "retry-1"
               for p in posts)
    assert broker.submit(order) == "b-r"
    assert len(transport.calls("POST", "/v2/orders")) == 2


@pytest.mark.parametrize("status", [429, 500, 503])
def test_retryable_status_raises_transient(status: int, broker: AlpacaBroker,
                                           transport: FakeTransport) -> None:
    transport.add("POST", "/v2/orders", HttpResponse(status, {"message": "busy"}))
    with pytest.raises(TransientBrokerError):
        broker.submit(make_order())


@pytest.mark.parametrize("status", [400, 403])
def test_client_errors_rejected_with_alpaca_message(status: int, broker: AlpacaBroker,
                                                    transport: FakeTransport,
                                                    audit: AuditLog) -> None:
    transport.add("POST", "/v2/orders",
                  HttpResponse(status, {"code": 40310000, "message": "insufficient buying power"}))
    with pytest.raises(OrderRejectedError, match="insufficient buying power"):
        broker.submit(make_order())
    assert audit.read(event="alpaca_submit_error")


@pytest.mark.parametrize("order", [
    make_order(instrument=Instrument("RELIANCE", Market.IN, "NSE", "INR")),
    make_order(order_type=OrderType.LIMIT, limit_price=Decimal("100.005")),
    make_order(order_type=OrderType.LIMIT, limit_price=None),
    make_order(order_type=OrderType.MARKET, limit_price=Decimal("100")),
    make_order(order_type=OrderType.MOO, limit_price=Decimal("100")),
    make_order(quantity=0),
    make_order(quantity=-5),
    make_order(quantity=1.5),  # type: ignore[arg-type]
    make_order(cid="x" * 129),
], ids=["india", "off-tick", "limit-no-price", "market-with-price", "moo-with-price", "zero",
        "negative", "fractional", "long-id"])
def test_validation_errors(order: Order, broker: AlpacaBroker, transport: FakeTransport) -> None:
    with pytest.raises(OrderRejectedError):
        broker.submit(order)
    assert transport.requests == []
    assert broker.id_map.get(order.client_order_id) is None


def test_mode_mismatch_rejected(broker: AlpacaBroker, transport: FakeTransport) -> None:
    with pytest.raises(OrderRejectedError):
        broker.submit(make_order(mode=TradingMode.LIVE))
    assert transport.requests == []


def test_secrets_never_in_audit_and_strategy_tagged(broker: AlpacaBroker,
                                                    transport: FakeTransport,
                                                    audit: AuditLog) -> None:
    order = make_order()
    transport.add("POST", "/v2/orders", ok_order("b-1", order.client_order_id))
    broker.submit(order)
    raw = audit.path.read_text(encoding="utf-8")
    assert SECRET not in raw and KEY_ID not in raw
    events = [r["event"] for r in audit.read(client_order_id=order.client_order_id)]
    assert events == ["alpaca_submit", "alpaca_submit_ok"]
    submit_rec = audit.read(event="alpaca_submit")[0]
    assert submit_rec["payload"]["strategy_id"] == "momentum"
    assert submit_rec["payload"]["tag"] == "rebalance"
    assert submit_rec["payload"]["request"]["symbol"] == "SPY"
    assert audit.verify() == 2


def test_rate_limiter_invoked_per_request(broker: AlpacaBroker, transport: FakeTransport,
                                          limiter: CountingLimiter) -> None:
    transport.add("POST", "/v2/orders", HttpResponse(422, {"message": "client_order_id must be unique"}))
    transport.add("GET", "/v2/orders:by_client_order_id", ok_order("b-1", "mom-20261106-SPY-B"))
    broker.submit(make_order())
    assert limiter.count == len(transport.requests) == 2


# ---------------------------------------------------------------- status

@pytest.mark.parametrize("raw,expected", [
    ("new", OrderStatus.SUBMITTED), ("accepted", OrderStatus.SUBMITTED),
    ("pending_new", OrderStatus.SUBMITTED), ("accepted_for_bidding", OrderStatus.SUBMITTED),
    ("pending_cancel", OrderStatus.SUBMITTED), ("pending_replace", OrderStatus.SUBMITTED),
    ("done_for_day", OrderStatus.SUBMITTED), ("calculated", OrderStatus.SUBMITTED),
    ("stopped", OrderStatus.SUBMITTED), ("held", OrderStatus.SUBMITTED),
    ("replaced", OrderStatus.SUBMITTED), ("partially_filled", OrderStatus.PARTIALLY_FILLED),
    ("filled", OrderStatus.FILLED), ("canceled", OrderStatus.CANCELLED),
    ("expired", OrderStatus.EXPIRED), ("rejected", OrderStatus.REJECTED),
    ("suspended", OrderStatus.REJECTED), ("FILLED", OrderStatus.FILLED),
    ("something_new", OrderStatus.SUBMITTED),
])
def test_status_mapping(raw: str, expected: OrderStatus) -> None:
    assert map_alpaca_status(raw) is expected


def test_get_order_status_by_bound_id(broker: AlpacaBroker, transport: FakeTransport) -> None:
    order = make_order()
    transport.add("POST", "/v2/orders", ok_order("b-1", order.client_order_id))
    transport.add("GET", "/v2/orders/b-1", ok_order("b-1", order.client_order_id,
                                                    status="partially_filled"))
    broker.submit(order)
    assert broker.get_order_status(order.client_order_id) is OrderStatus.PARTIALLY_FILLED


def test_get_order_status_falls_back_to_client_id(broker: AlpacaBroker,
                                                  transport: FakeTransport) -> None:
    transport.add("GET", "/v2/orders:by_client_order_id", ok_order("b-9", "ext"))
    transport.add("GET", "/v2/orders/b-9", ok_order("b-9", "ext", status="filled"))
    assert broker.get_order_status("ext") is OrderStatus.FILLED


def test_get_order_status_unknown(broker: AlpacaBroker, transport: FakeTransport) -> None:
    transport.add("GET", "/v2/orders:by_client_order_id", HttpResponse(404, {"message": "nf"}))
    with pytest.raises(UnknownOrderError):
        broker.get_order_status("nope")


# ---------------------------------------------------------------- cancel

@pytest.fixture
def submitted(broker: AlpacaBroker, transport: FakeTransport) -> str:
    order = make_order("c-1")
    transport.add("POST", "/v2/orders", ok_order("b-c", "c-1"))
    broker.submit(order)
    return "c-1"


def test_cancel_unknown(broker: AlpacaBroker, transport: FakeTransport) -> None:
    with pytest.raises(UnknownOrderError):
        broker.cancel("never-submitted")
    assert transport.requests == []


def test_cancel_ok(broker: AlpacaBroker, transport: FakeTransport, submitted: str) -> None:
    transport.add("DELETE", "/v2/orders/b-c", HttpResponse(204, None))
    broker.cancel(submitted)
    assert transport.calls("DELETE", "/v2/orders/b-c")


def test_cancel_already_filled(broker: AlpacaBroker, transport: FakeTransport,
                               submitted: str) -> None:
    transport.add("DELETE", "/v2/orders/b-c", HttpResponse(422, {"message": "order is filled"}))
    transport.add("GET", "/v2/orders/b-c", ok_order("b-c", submitted, status="filled"))
    with pytest.raises(OrderNotCancellableError):
        broker.cancel(submitted)


def test_cancel_already_cancelled_is_noop(broker: AlpacaBroker, transport: FakeTransport,
                                          submitted: str) -> None:
    transport.add("DELETE", "/v2/orders/b-c", HttpResponse(404, {"message": "not found"}))
    transport.add("GET", "/v2/orders/b-c", ok_order("b-c", submitted, status="canceled"))
    broker.cancel(submitted)


def test_cancel_transient(broker: AlpacaBroker, transport: FakeTransport, submitted: str) -> None:
    transport.add("DELETE", "/v2/orders/b-c", HttpResponse(503, None))
    with pytest.raises(TransientBrokerError):
        broker.cancel(submitted)


def test_cancel_other_error(broker: AlpacaBroker, transport: FakeTransport, submitted: str) -> None:
    transport.add("DELETE", "/v2/orders/b-c", HttpResponse(403, {"message": "forbidden"}))
    with pytest.raises(BrokerHttpError):
        broker.cancel(submitted)


# ---------------------------------------------------------------- fills

def activity(aid: str, order_id: str, *, side: str = "buy", qty: str = "10",
             price: str = "500.00", ts: str = "2026-11-06T15:30:00.123Z",
             symbol: str = "SPY") -> dict[str, Any]:
    return {"id": aid, "activity_type": "FILL", "order_id": order_id, "symbol": symbol,
            "side": side, "qty": qty, "price": price, "transaction_time": ts, "type": "fill"}


def submit_ok(broker: AlpacaBroker, transport: FakeTransport, order: Order, broker_id: str) -> None:
    transport.routes.pop(("POST", "/v2/orders"), None)
    transport.add("POST", "/v2/orders", ok_order(broker_id, order.client_order_id))
    broker.submit(order)


def test_get_fills_paginates_and_maps(broker: AlpacaBroker, transport: FakeTransport,
                                      audit: AuditLog) -> None:
    buy = make_order("f-buy")
    sell = make_order("f-sell", instrument=AAPL, side=Side.SELL, quantity=100)
    submit_ok(broker, transport, buy, "o-buy")
    submit_ok(broker, transport, sell, "o-sell")
    page1 = [activity(f"a{i:03d}", "o-buy", qty="1", ts=f"2026-11-06T15:{i // 60:02d}:{i % 60:02d}Z")
             for i in range(99)]
    page1.append(activity("a099", "o-foreign", ts="2026-11-06T16:00:00Z"))
    page2 = [activity("a100", "o-sell", side="sell", qty="100", price="250.00", symbol="AAPL",
                      ts="2026-11-06T16:30:00.123456789Z")]
    transport.add("GET", "/v2/account/activities/FILL", HttpResponse(200, page1),
                  HttpResponse(200, page2))

    fills = broker.get_fills(NOW)

    calls = transport.calls("GET", "/v2/account/activities/FILL")
    assert len(calls) == 2
    assert calls[0].params is not None and "page_token" not in calls[0].params
    assert calls[0].params["direction"] == "asc" and calls[0].params["page_size"] == "100"
    assert calls[0].params["after"].endswith("Z")
    assert calls[1].params is not None and calls[1].params["page_token"] == "a099"
    assert len(fills) == 100
    assert [f.filled_at for f in fills] == sorted(f.filled_at for f in fills)
    buys = [f for f in fills if f.client_order_id == "f-buy"]
    assert len(buys) == 99 and all(f.fees == Decimal("0") for f in buys)
    assert buys[0].instrument == SPY and buys[0].broker_order_id == "o-buy"
    (sale,) = [f for f in fills if f.client_order_id == "f-sell"]
    assert sale.side is Side.SELL and sale.quantity == 100 and sale.price == Decimal("250.00")
    assert sale.instrument == AAPL
    assert sale.filled_at.tzinfo is not None
    # SEC: 25,000 * 20.60 / 1e6 = 0.515 -> 0.52; TAF: 100 * 0.000195 = 0.0195 -> 0.02
    assert sale.fees == Decimal("0.54") and sale.fees > 0
    foreign = audit.read(event="alpaca_foreign_fill")
    assert len(foreign) == 1 and foreign[0]["payload"]["broker_order_id"] == "o-foreign"


def test_get_fills_since_filter_and_sell_short(broker: AlpacaBroker,
                                               transport: FakeTransport) -> None:
    order = make_order("f-s", side=Side.SELL, quantity=5)
    submit_ok(broker, transport, order, "o-s")
    since = datetime(2026, 11, 6, 15, 30, tzinfo=UTC)
    transport.add("GET", "/v2/account/activities/FILL", HttpResponse(200, [
        activity("x1", "o-s", side="sell_short", qty="2", ts="2026-11-06T15:29:59.999Z"),
        activity("x2", "o-s", side="sell_short", qty="3", ts="2026-11-06T15:30:00Z"),
    ]))
    fills = broker.get_fills(since)
    assert [(f.quantity, f.side) for f in fills] == [(3, Side.SELL)]
    assert fills[0].fees > 0
    (call,) = transport.calls("GET", "/v2/account/activities/FILL")
    assert call.params is not None
    after = datetime.fromisoformat(call.params["after"].replace("Z", "+00:00"))
    assert after <= since


def test_get_fills_requires_aware_since(broker: AlpacaBroker) -> None:
    with pytest.raises(ValueError):
        broker.get_fills(datetime(2026, 11, 6))


def test_get_fills_transient(broker: AlpacaBroker, transport: FakeTransport) -> None:
    transport.add("GET", "/v2/account/activities/FILL", HttpResponse(429, None))
    with pytest.raises(TransientBrokerError):
        broker.get_fills(NOW - timedelta(days=1))


# ---------------------------------------------------------------- account

def test_get_account(broker: AlpacaBroker, transport: FakeTransport) -> None:
    transport.add("GET", "/v2/account", HttpResponse(200, {
        "id": "uuid-1", "account_number": "PA123", "cash": "10000.5", "equity": 15000.25,
        "currency": "USD", "status": "ACTIVE"}))
    transport.add("GET", "/v2/positions", HttpResponse(200, [
        {"symbol": "SPY", "qty": "10", "avg_entry_price": "499.12", "exchange": "ARCA"},
        {"symbol": "AAPL", "qty": "-3", "avg_entry_price": 210.1, "exchange": ""},
    ]))
    snap = broker.get_account()
    assert snap.account_id == "PA123" and snap.mode is TradingMode.PAPER
    assert snap.currency == "USD" and snap.as_of == NOW
    assert snap.cash == Decimal("10000.5") and snap.equity == Decimal("15000.25")
    by_symbol = {p.instrument.symbol: p for p in snap.positions}
    assert by_symbol["SPY"].quantity == 10 and by_symbol["SPY"].avg_cost == Decimal("499.12")
    assert by_symbol["SPY"].instrument == Instrument("SPY", Market.US, "ARCA", "USD")
    assert by_symbol["AAPL"].quantity == -3 and by_symbol["AAPL"].avg_cost == Decimal("210.1")
    assert by_symbol["AAPL"].instrument.exchange == "US"


def test_get_account_falls_back_to_id(broker: AlpacaBroker, transport: FakeTransport) -> None:
    transport.add("GET", "/v2/account", HttpResponse(200, {"id": "uuid-1", "cash": "1",
                                                           "equity": "1"}))
    transport.add("GET", "/v2/positions", HttpResponse(200, []))
    snap = broker.get_account()
    assert snap.account_id == "uuid-1" and snap.positions == () and snap.currency == "USD"
