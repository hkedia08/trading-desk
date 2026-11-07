"""Tests for the Zerodha Kite Connect adapter. No network: every request goes to FakeTransport."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.broker.audit import AuditLog
from trading_system.broker.costs import IndiaCostModel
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
from trading_system.broker.kite import (
    KiteBroker,
    exchange_request_token,
    kite_tag,
    login_url,
    map_kite_status,
    parse_kite_timestamp,
    synthetic_order_id,
)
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

API_KEY = "apikeyZZ9xq"
ACCESS_TOKEN = "accessTOKENsupersecret777"
API_SECRET = "apisecretVERYsecret555"
CREDS = {"KITE_API_KEY": API_KEY, "KITE_ACCESS_TOKEN": ACCESS_TOKEN}
LIVE_ENV = {**CREDS, "TS_LIVE_CONFIRM": "I_UNDERSTAND_LIVE_RISK", "KITE_USER_ID": "AB1234"}
BASE = "https://api.kite.trade"
NOW = datetime(2026, 11, 6, 3, 40, tzinfo=UTC)
IST = timezone(timedelta(hours=5, minutes=30))

RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR", isin="INE002A01018",
                      tick_size=Decimal("0.05"))
AAPL = Instrument("AAPL", Market.US, "NASDAQ", "USD")

Responder = HttpResponse | Exception | Callable[[HttpRequest], HttpResponse]


def ok(data: Any) -> HttpResponse:
    return HttpResponse(200, {"status": "success", "data": data})


class FakeTransport:
    """Records requests; answers from per-(method, path) queues. The last queued item repeats."""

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
        self._stamps.clear()  # never block in tests
        return super().acquire()


def make_order(cid: str = "c-1", *, order_type: OrderType = OrderType.MARKET, quantity: int = 10,
               limit: Decimal | None = None, mode: TradingMode = TradingMode.SANDBOX,
               instrument: Instrument = RELIANCE, side: Side = Side.BUY, strategy: str = "momentum",
               tag: str | None = None) -> Order:
    return Order(cid, strategy, instrument, side, quantity, order_type, limit, NOW, mode, tag)


def dry_broker(transport: FakeTransport | None = None, **kwargs: Any) -> KiteBroker:
    kwargs.setdefault("env", {})
    return KiteBroker(transport=transport or FakeTransport(), use_keyring=False, **kwargs)


def live_broker(transport: FakeTransport, **kwargs: Any) -> KiteBroker:
    kwargs.setdefault("id_map", OrderIdMap())
    # Live submit always consults today's order book by tag first; default to an empty book.
    transport.routes.setdefault(("GET", "/orders"), [ok([])])
    return KiteBroker(mode=TradingMode.LIVE, allow_live=True, env=LIVE_ENV, transport=transport,
                      use_keyring=False, **kwargs)


def test_live_requires_persistent_id_map() -> None:
    with pytest.raises(ValueError, match="OrderIdMap"):
        KiteBroker(mode=TradingMode.LIVE, allow_live=True, env=LIVE_ENV, transport=FakeTransport(),
                   use_keyring=False)


def test_restart_after_lost_response_recovers_by_tag_without_second_post() -> None:
    order = make_order("restart-1", mode=TradingMode.LIVE)
    first = FakeTransport().add("POST", "/orders/regular", TransientBrokerError("timeout"))
    with pytest.raises(TransientBrokerError):
        live_broker(first).submit(order)
    # Fresh process: new (empty) id map, but the order is already in Kite's book under its tag.
    second = FakeTransport().add("GET", "/orders", ok([{"order_id": "77", "tag": kite_tag(order)}]))
    assert live_broker(second).submit(order) == "77"
    assert second.calls("POST", "/orders/regular") == []


def live_order(cid: str = "c-1", **kwargs: Any) -> Order:
    return make_order(cid, mode=TradingMode.LIVE, **kwargs)


# ---------------------------------------------------------------- mode gating


def test_default_mode_is_sandbox_dry_run() -> None:
    broker = dry_broker()
    assert broker.mode is TradingMode.SANDBOX
    assert broker.dry_run


def test_paper_mode_is_dry_run() -> None:
    assert dry_broker(mode=TradingMode.PAPER).dry_run


def test_live_without_allow_live_fails() -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        KiteBroker(mode=TradingMode.LIVE, env=LIVE_ENV, transport=FakeTransport(), use_keyring=False)


def test_live_with_allow_live_but_without_env_confirm_fails() -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        KiteBroker(mode=TradingMode.LIVE, allow_live=True, env=dict(CREDS), transport=FakeTransport(),
                   use_keyring=False)


def test_live_with_both_opt_ins_succeeds() -> None:
    broker = live_broker(FakeTransport())
    assert broker.mode is TradingMode.LIVE
    assert not broker.dry_run


def test_live_requires_credentials() -> None:
    with pytest.raises(CredentialError):
        KiteBroker(mode=TradingMode.LIVE, allow_live=True, env={"TS_LIVE_CONFIRM": "I_UNDERSTAND_LIVE_RISK"},
                   transport=FakeTransport(), use_keyring=False)


def test_backtest_mode_is_rejected() -> None:
    with pytest.raises(ValueError):
        dry_broker(mode=TradingMode.BACKTEST)


# ---------------------------------------------------------------- dry-run submit


def test_dry_run_submit_never_calls_transport_and_audits_payload(tmp_path: Path) -> None:
    transport = FakeTransport()
    audit = AuditLog(tmp_path / "audit.jsonl")
    broker = dry_broker(transport, audit=audit, algo_id="ALGO42")
    order = make_order(order_type=OrderType.LIMIT, limit=Decimal("2500.05"))

    broker_id = broker.submit(order)

    assert transport.requests == []
    assert broker_id == synthetic_order_id("c-1")
    assert broker_id == "dryrun-" + hashlib.sha256(b"c-1").hexdigest()[:16]
    [event] = audit.read(event="kite_dry_run_submit")
    payload = event["payload"]
    assert event["client_order_id"] == "c-1"
    assert payload["path"] == "/orders/regular"
    assert payload["algo_id"] == "ALGO42"
    assert payload["params"] == {
        "tradingsymbol": "RELIANCE", "exchange": "NSE", "transaction_type": "BUY",
        "order_type": "LIMIT", "quantity": "10", "product": "CNC", "validity": "DAY",
        "tag": kite_tag(order), "price": "2500.05",
    }
    assert broker.id_map.get("c-1") is not None
    assert audit.verify() == 1


def test_dry_run_id_is_deterministic_across_instances() -> None:
    assert dry_broker().submit(make_order()) == dry_broker().submit(make_order())


def test_dry_run_resubmit_is_idempotent_and_detects_duplicates() -> None:
    broker = dry_broker()
    first = broker.submit(make_order())
    assert broker.submit(make_order()) == first
    with pytest.raises(DuplicateOrderError):
        broker.submit(make_order(quantity=20))


def test_dry_run_moo_uses_amo_variety(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    dry_broker(audit=audit).submit(make_order(order_type=OrderType.MOO))
    [event] = audit.read(event="kite_dry_run_submit")
    assert event["payload"]["variety"] == "amo"
    assert event["payload"]["params"]["order_type"] == "MARKET"
    assert "price" not in event["payload"]["params"]


# ---------------------------------------------------------------- tagging


def test_tag_format() -> None:
    order = make_order("client-xyz", strategy="mom_entum-strategy!!long")
    tag = kite_tag(order)
    assert len(tag) <= 20 and tag.isalnum()
    assert tag.startswith("momentumstra")
    assert tag == "momentumstra" + hashlib.sha256(b"client-xyz").hexdigest()[:8]
    assert kite_tag(order) == tag


def test_tag_prefers_order_tag_and_differs_per_client_id() -> None:
    a = make_order("a", tag="rebal 2026")
    assert kite_tag(a).startswith("rebal2026")
    assert kite_tag(a) != kite_tag(make_order("b", tag="rebal 2026"))
    assert len(kite_tag(make_order("c", strategy="!!!"))) == 8


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize("order", [
    make_order(quantity=15, instrument=Instrument("NIFTYX", Market.IN, "NSE", "INR", lot_size=10)),
    make_order(quantity=0),
    make_order(order_type=OrderType.LIMIT, limit=Decimal("2500.03")),
    make_order(order_type=OrderType.LIMIT, limit=None),
    make_order(order_type=OrderType.MARKET, limit=Decimal("2500")),
    make_order(order_type=OrderType.MOO, limit=Decimal("2500")),
    make_order(instrument=AAPL),
    make_order(instrument=Instrument("GOLD", Market.IN, "MCX", "INR")),
    make_order(mode=TradingMode.LIVE),
    make_order(mode=TradingMode.PAPER),
], ids=["lot", "zero-qty", "off-tick", "limit-missing", "market-with-price", "moo-with-price",
        "us-instrument", "bad-exchange", "live-order-on-sandbox", "paper-order-on-sandbox"])
def test_validation_failures(order: Order, tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    broker = dry_broker(audit=audit)
    with pytest.raises(OrderRejectedError):
        broker.submit(order)
    assert broker.id_map.get(order.client_order_id) is None
    assert audit.read(event="kite_validation_error")


def test_lot_multiple_and_bse_accepted() -> None:
    instrument = Instrument("SBIN", Market.IN, "bse", "INR", lot_size=5)
    assert dry_broker().submit(make_order(quantity=15, instrument=instrument)).startswith("dryrun-")


# ---------------------------------------------------------------- live submit


def test_live_market_submit_posts_form_and_headers(tmp_path: Path) -> None:
    transport = FakeTransport().add("POST", "/orders/regular", ok({"order_id": "151220000000000"}))
    audit = AuditLog(tmp_path / "audit.jsonl")
    broker = live_broker(transport, audit=audit)
    order = live_order()

    assert broker.submit(order) == "151220000000000"

    assert len(transport.calls("GET", "/orders")) == 1  # tag lookup always precedes a live POST
    [request] = transport.calls("POST", "/orders/regular")
    assert request.method == "POST"
    assert request.url == f"{BASE}/orders/regular"
    assert request.headers == {"X-Kite-Version": "3",
                               "Authorization": f"token {API_KEY}:{ACCESS_TOKEN}"}
    assert request.form == {
        "tradingsymbol": "RELIANCE", "exchange": "NSE", "transaction_type": "BUY",
        "order_type": "MARKET", "quantity": "10", "product": "CNC", "validity": "DAY",
        "tag": kite_tag(order),
    }
    record = broker.id_map.get("c-1")
    assert record is not None and record.broker_order_id == "151220000000000"
    assert [e["event"] for e in audit.read(client_order_id="c-1")] == ["kite_submit", "kite_submit_ok"]
    # Idempotent: no second POST.
    assert broker.submit(order) == "151220000000000"
    assert len(transport.calls("POST", "/orders/regular")) == 1


def test_live_limit_submit_sends_price() -> None:
    transport = FakeTransport().add("POST", "/orders/regular", ok({"order_id": "1"}))
    live_broker(transport).submit(live_order(order_type=OrderType.LIMIT, limit=Decimal("2499.95"),
                                             side=Side.SELL))
    form = transport.calls("POST", "/orders/regular")[0].form
    assert form is not None
    assert form["order_type"] == "LIMIT" and form["price"] == "2499.95"
    assert form["transaction_type"] == "SELL"


def test_live_moo_submit_posts_amo() -> None:
    transport = FakeTransport().add("POST", "/orders/amo", ok({"order_id": "2"}))
    assert live_broker(transport).submit(live_order(order_type=OrderType.MOO)) == "2"
    [request] = transport.calls("POST", "/orders/amo")
    assert request.url == f"{BASE}/orders/amo"
    assert request.form is not None and request.form["order_type"] == "MARKET"
    assert "price" not in request.form


def test_live_retry_after_transient_error_recovers_by_tag() -> None:
    order = live_order()
    transport = (FakeTransport()
                 .add("POST", "/orders/regular", TransientBrokerError("timeout"))
                 .add("GET", "/orders", ok([]), ok([{"order_id": "999", "tag": "other"},
                                                    {"order_id": "777", "tag": kite_tag(order)}])))
    broker = live_broker(transport)
    with pytest.raises(TransientBrokerError):
        broker.submit(order)

    assert broker.submit(order) == "777"
    assert len(transport.calls("POST", "/orders/regular")) == 1
    assert broker.id_map.by_broker_id("777") is not None


def test_live_retry_resends_when_tag_not_found() -> None:
    transport = (FakeTransport()
                 .add("POST", "/orders/regular", TransientBrokerError("timeout"), ok({"order_id": "5"}))
                 .add("GET", "/orders", ok([])))
    broker = live_broker(transport)
    with pytest.raises(TransientBrokerError):
        broker.submit(live_order())
    assert broker.submit(live_order()) == "5"
    assert len(transport.calls("POST", "/orders/regular")) == 2
    assert len(transport.calls("GET", "/orders")) == 2


def test_recovery_after_crash_with_persistent_id_map(tmp_path: Path) -> None:
    db = tmp_path / "ids.sqlite"
    order = live_order()
    OrderIdMap(db).reserve(order)  # simulate a crash after reserve, before bind
    transport = FakeTransport().add("GET", "/orders", ok([{"order_id": "42", "tag": kite_tag(order)}]))
    assert live_broker(transport, id_map=OrderIdMap(db)).submit(order) == "42"
    assert transport.calls("POST", "/orders/regular") == []


@pytest.mark.parametrize("response", [
    HttpResponse(400, {"status": "error", "message": "Insufficient funds", "error_type": "MarginException"}),
    HttpResponse(200, {"status": "error", "message": "Weird", "error_type": "GeneralException"}),
])
def test_kite_error_json_is_rejection(response: HttpResponse, tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    transport = FakeTransport().add("POST", "/orders/regular", response)
    with pytest.raises(OrderRejectedError, match=response.body["message"]):
        live_broker(transport, audit=audit).submit(live_order())
    [event] = audit.read(event="kite_submit_error")
    assert event["payload"]["error_type"] == "OrderRejectedError"


def test_http_errors_map_to_broker_errors() -> None:
    token_error = HttpResponse(403, {"status": "error", "message": "Invalid token",
                                     "error_type": "TokenException"})
    with pytest.raises(BrokerHttpError):
        live_broker(FakeTransport().add("POST", "/orders/regular", token_error)).submit(live_order())
    with pytest.raises(TransientBrokerError):
        live_broker(FakeTransport().add("POST", "/orders/regular", HttpResponse(503, "busy"))).submit(
            live_order())


# ---------------------------------------------------------------- status


@pytest.mark.parametrize(("status", "filled", "expected"), [
    ("COMPLETE", 10, OrderStatus.FILLED),
    ("CANCELLED", 0, OrderStatus.CANCELLED),
    ("CANCELLED", 4, OrderStatus.CANCELLED),
    ("REJECTED", 0, OrderStatus.REJECTED),
    ("OPEN", 3, OrderStatus.PARTIALLY_FILLED),
    ("TRIGGER PENDING", 1, OrderStatus.PARTIALLY_FILLED),
    ("OPEN", 0, OrderStatus.SUBMITTED),
    ("TRIGGER PENDING", 0, OrderStatus.SUBMITTED),
    ("OPEN PENDING", 0, OrderStatus.SUBMITTED),
    ("VALIDATION PENDING", 0, OrderStatus.SUBMITTED),
    ("PUT ORDER REQ RECEIVED", 0, OrderStatus.SUBMITTED),
    ("AMO REQ RECEIVED", 0, OrderStatus.SUBMITTED),
    ("MODIFY PENDING", 0, OrderStatus.SUBMITTED),
    ("CANCEL PENDING", 2, OrderStatus.SUBMITTED),
    ("complete", 10, OrderStatus.FILLED),
    ("SOMETHING NEW", 0, OrderStatus.SUBMITTED),
])
def test_map_kite_status(status: str, filled: int, expected: OrderStatus) -> None:
    assert map_kite_status(status, filled) is expected


def test_live_status_uses_last_history_entry_and_warns_on_unknown(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    history = [{"status": "PUT ORDER REQ RECEIVED", "filled_quantity": 0},
               {"status": "OPEN", "filled_quantity": 4}]
    transport = (FakeTransport().add("POST", "/orders/regular", ok({"order_id": "11"}))
                 .add("GET", "/orders/11", ok(history), ok([*history, {"status": "MYSTERY"}])))
    broker = live_broker(transport, audit=audit)
    broker.submit(live_order())
    assert broker.get_order_status("c-1") is OrderStatus.PARTIALLY_FILLED
    assert audit.read(event="kite_status_warning") == []
    assert broker.get_order_status("c-1") is OrderStatus.SUBMITTED
    [warning] = audit.read(event="kite_status_warning")
    assert warning["payload"]["kite_status"] == "MYSTERY"
    with pytest.raises(UnknownOrderError):
        broker.get_order_status("nope")


def test_dry_run_status_and_cancel(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    transport = FakeTransport()
    broker = dry_broker(transport, audit=audit)
    broker.submit(make_order())
    assert broker.get_order_status("c-1") is OrderStatus.SUBMITTED
    broker.cancel("c-1")
    assert broker.get_order_status("c-1") is OrderStatus.CANCELLED
    assert audit.read(event="kite_dry_run_cancel")
    with pytest.raises(UnknownOrderError):
        broker.cancel("missing")
    with pytest.raises(UnknownOrderError):
        broker.get_order_status("missing")
    assert transport.requests == []


# ---------------------------------------------------------------- cancel (live)


@pytest.mark.parametrize(("order_type", "variety"), [(OrderType.MARKET, "regular"), (OrderType.MOO, "amo")])
def test_live_cancel_deletes_correct_variety(order_type: OrderType, variety: str) -> None:
    transport = (FakeTransport().add("POST", f"/orders/{variety}", ok({"order_id": "31"}))
                 .add("GET", "/orders/31", ok([{"status": "OPEN", "filled_quantity": 0}]))
                 .add("DELETE", f"/orders/{variety}/31", ok({"order_id": "31"})))
    broker = live_broker(transport)
    broker.submit(live_order(order_type=order_type))
    broker.cancel("c-1")
    [delete] = transport.calls("DELETE", f"/orders/{variety}/31")
    assert delete.headers["Authorization"] == f"token {API_KEY}:{ACCESS_TOKEN}"


def test_live_cancel_terminal_states() -> None:
    transport = (FakeTransport().add("POST", "/orders/regular", ok({"order_id": "1"}), ok({"order_id": "2"}))
                 .add("GET", "/orders/1", ok([{"status": "COMPLETE", "filled_quantity": 10}]))
                 .add("GET", "/orders/2", ok([{"status": "CANCELLED", "filled_quantity": 0}])))
    broker = live_broker(transport)
    broker.submit(live_order("a"))
    broker.submit(live_order("b"))
    with pytest.raises(OrderNotCancellableError):
        broker.cancel("a")
    broker.cancel("b")  # already cancelled: no-op
    assert [r for r in transport.requests if r.method == "DELETE"] == []
    with pytest.raises(UnknownOrderError):
        broker.cancel("zzz")


# ---------------------------------------------------------------- fills


def _trade(order_id: str, trade_id: str, side: str, qty: int, price: float, ts: str,
           symbol: str = "RELIANCE") -> dict[str, Any]:
    return {"order_id": order_id, "trade_id": trade_id, "tradingsymbol": symbol, "exchange": "NSE",
            "transaction_type": side, "quantity": qty, "average_price": price, "fill_timestamp": ts,
            "product": "CNC"}


def test_get_fills_parses_ist_estimates_fees_filters_and_skips_foreign(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    trades = [
        _trade("S1", "T4", "SELL", 3, 2510.1, "2026-11-06 10:00:00"),
        _trade("B1", "T2", "BUY", 4, 2500.5, "2026-11-06 09:15:03"),
        _trade("B1", "T1", "BUY", 6, 2500.5, "2026-11-06 09:15:03"),
        _trade("X9", "T3", "BUY", 1, 100.0, "2026-11-06 09:20:00", symbol="INFY"),
        _trade("S1", "T5", "SELL", 2, 2510.1, "2026-11-06 10:00:01"),
        _trade("B0", "T0", "BUY", 10, 2400, "2026-11-06 09:15:00"),
    ]
    transport = (FakeTransport()
                 .add("POST", "/orders/regular", ok({"order_id": "B0"}), ok({"order_id": "B1"}),
                      ok({"order_id": "S1"}))
                 .add("GET", "/trades", ok(trades)))
    broker = live_broker(transport, audit=audit)
    broker.submit(live_order("b0"))
    broker.submit(live_order("b1"))
    broker.submit(live_order("s1", side=Side.SELL, quantity=5))

    since = datetime(2026, 11, 6, 9, 15, 1, tzinfo=IST)
    fills = broker.get_fills(since)

    assert [(f.client_order_id, f.quantity) for f in fills] == [("b1", 6), ("b1", 4), ("s1", 3), ("s1", 2)]
    first = fills[0]
    assert first.filled_at == datetime(2026, 11, 6, 3, 45, 3, tzinfo=UTC)
    assert first.filled_at.utcoffset() is not None
    assert first.price == Decimal("2500.5")
    assert first.instrument == RELIANCE
    assert first.broker_order_id == "B1"
    model = IndiaCostModel()
    assert first.fees == model.fees(RELIANCE, Side.BUY, 6, Decimal("2500.5")).total
    # DP charge applies only to the first sell of the scrip that day.
    assert fills[2].fees == model.fees(RELIANCE, Side.SELL, 3, Decimal("2510.1")).total
    assert fills[3].fees == model.fees(RELIANCE, Side.SELL, 2, Decimal("2510.1"),
                                       first_sell_today=False).total
    assert fills[2].fees > fills[3].fees
    [foreign] = audit.read(event="kite_foreign_trade")
    assert foreign["payload"]["trade_id"] == "T3"
    broker.get_fills(since)
    assert len(audit.read(event="kite_foreign_trade")) == 1


def test_parse_kite_timestamp_is_fixed_ist_offset() -> None:
    parsed = parse_kite_timestamp("2026-11-06 15:29:59")
    assert parsed.utcoffset() == timedelta(hours=5, minutes=30)
    assert parsed == datetime(2026, 11, 6, 9, 59, 59, tzinfo=UTC)


def test_get_fills_dry_run_is_empty_without_network() -> None:
    transport = FakeTransport()
    assert dry_broker(transport, env=dict(CREDS)).get_fills(NOW) == []
    assert transport.requests == []


# ---------------------------------------------------------------- account


def _account_transport() -> FakeTransport:
    margins = {"net": 99999.0, "available": {"live_balance": 100000.25, "cash": 120000}}
    holdings = [
        {"tradingsymbol": "RELIANCE", "exchange": "NSE", "isin": "INE002A01018", "quantity": 10,
         "t1_quantity": 2, "average_price": 2400.5, "last_price": 2500.0},
        {"tradingsymbol": "INFY", "exchange": "BSE", "isin": "INE009A01021", "quantity": 5,
         "t1_quantity": 0, "average_price": 1500, "last_price": 1600.1},
    ]
    positions = {"net": [
        {"tradingsymbol": "TCS", "exchange": "NSE", "product": "CNC", "quantity": 3,
         "average_price": 4000, "last_price": 4100},
        {"tradingsymbol": "INFY", "exchange": "BSE", "product": "CNC", "quantity": -5,
         "average_price": 1590, "last_price": 1600.1},
        {"tradingsymbol": "SBIN", "exchange": "NSE", "product": "MIS", "quantity": 50,
         "average_price": 800, "last_price": 810},
    ], "day": []}
    return (FakeTransport().add("GET", "/user/margins/equity", ok(margins))
            .add("GET", "/portfolio/holdings", ok(holdings))
            .add("GET", "/portfolio/positions", ok(positions)))


def test_get_account_parses_margins_holdings_and_positions() -> None:
    limiter = CountingLimiter()
    transport = _account_transport()
    broker = live_broker(transport, rate_limiter=limiter, clock=lambda: NOW)
    snapshot = broker.get_account()

    assert snapshot.account_id == "AB1234"
    assert snapshot.mode is TradingMode.LIVE
    assert snapshot.currency == "INR"
    assert snapshot.cash == Decimal("100000.25")
    assert snapshot.as_of == NOW
    by_symbol = {p.instrument.symbol: p for p in snapshot.positions}
    assert list(by_symbol) == ["RELIANCE", "TCS"]  # INFY sold out today; MIS ignored
    reliance = by_symbol["RELIANCE"]
    assert reliance.quantity == 12 and reliance.avg_cost == Decimal("2400.5")
    assert reliance.instrument == Instrument("RELIANCE", Market.IN, "NSE", "INR", isin="INE002A01018")
    assert by_symbol["TCS"].quantity == 3 and by_symbol["TCS"].instrument.isin is None
    assert snapshot.equity == Decimal("100000.25") + 12 * Decimal("2500.0") + 3 * Decimal("4100")
    assert limiter.count == len(transport.requests) == 3


def test_get_account_falls_back_to_net_and_default_account_id() -> None:
    transport = (FakeTransport().add("GET", "/user/margins/equity", ok({"net": 500.5, "available": {}}))
                 .add("GET", "/portfolio/holdings", ok([]))
                 .add("GET", "/portfolio/positions", ok({"net": [], "day": []})))
    snapshot = dry_broker(transport, env=dict(CREDS)).get_account()
    assert snapshot.cash == snapshot.equity == Decimal("500.5")
    assert snapshot.account_id == "kite"
    assert snapshot.mode is TradingMode.SANDBOX


def test_get_account_requires_credentials_in_dry_run() -> None:
    transport = FakeTransport()
    with pytest.raises(CredentialError):
        dry_broker(transport).get_account()
    with pytest.raises(CredentialError):
        dry_broker(transport, env=dict(CREDS), allow_reads_in_dry_run=False).get_account()
    assert transport.requests == []


# ---------------------------------------------------------------- login helpers


def test_login_url() -> None:
    assert login_url("abc123") == "https://kite.zerodha.com/connect/login?v=3&api_key=abc123"


def test_exchange_request_token_checksum_and_env_secret() -> None:
    def respond(request: HttpRequest) -> HttpResponse:
        return ok({"access_token": "newtoken", "user_id": "AB1234"})

    transport = FakeTransport().add("POST", "/session/token", respond)
    token = exchange_request_token("reqtok", transport=transport,
                                   env={"KITE_API_KEY": API_KEY, "KITE_API_SECRET": API_SECRET},
                                   use_keyring=False)
    assert token == "newtoken"
    [request] = transport.requests
    expected = hashlib.sha256((API_KEY + "reqtok" + API_SECRET).encode()).hexdigest()
    assert request.form == {"api_key": API_KEY, "request_token": "reqtok", "checksum": expected}
    assert request.headers["X-Kite-Version"] == "3"
    assert API_SECRET not in repr(request.form)


def test_exchange_request_token_errors() -> None:
    with pytest.raises(CredentialError):
        exchange_request_token("r", api_key="k", transport=FakeTransport(), env={}, use_keyring=False)
    bad = FakeTransport().add("POST", "/session/token", ok({}))
    with pytest.raises(CredentialError):
        exchange_request_token("r", api_key="k", api_secret="s", transport=bad)
    denied = FakeTransport().add("POST", "/session/token",
                                 HttpResponse(403, {"status": "error", "message": "Token is invalid"}))
    with pytest.raises(BrokerHttpError):
        exchange_request_token("r", api_key="k", api_secret="s", transport=denied)


# ---------------------------------------------------------------- secrets & rate limiting


def test_secrets_never_in_audit_or_repr(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    audit = AuditLog(audit_path)
    transport = (FakeTransport()
                 .add("POST", "/orders/regular", ok({"order_id": "1"}),
                      HttpResponse(400, {"status": "error", "message": "bad", "error_type": "InputException"}))
                 .add("GET", "/orders/1", ok([{"status": "OPEN", "filled_quantity": 0}]))
                 .add("DELETE", "/orders/regular/1", ok({"order_id": "1"})))
    broker = live_broker(transport, audit=audit, algo_id="ALGO1")
    broker.submit(live_order("a"))
    broker.cancel("a")
    with pytest.raises(OrderRejectedError):
        broker.submit(live_order("b"))
    dry_broker(audit=audit, env=dict(CREDS)).submit(make_order("c"))

    text = audit_path.read_text(encoding="utf-8")
    assert audit.verify() >= 6
    for secret in (API_KEY, ACCESS_TOKEN):
        assert secret not in text
        assert secret not in repr(broker)
        assert secret not in str(broker)
    assert "access_token=<set>" in repr(broker)
    assert "api_key=<unset>" in repr(dry_broker())


def test_rate_limiter_invoked_before_every_request() -> None:
    limiter = CountingLimiter()
    order = live_order()
    transport = (FakeTransport()
                 .add("POST", "/orders/regular", TransientBrokerError("t"))
                 .add("GET", "/orders", ok([]), ok([{"order_id": "8", "tag": kite_tag(order)}]))
                 .add("GET", "/orders/8", ok([{"status": "COMPLETE", "filled_quantity": 10}]))
                 .add("GET", "/trades", ok([])))
    broker = live_broker(transport, rate_limiter=limiter)
    with pytest.raises(TransientBrokerError):
        broker.submit(order)
    broker.submit(order)
    broker.get_order_status("c-1")
    broker.get_fills(NOW)
    assert limiter.count == len(transport.requests) == 5


def test_real_rate_limiter_throttles_with_fake_clock() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(2, clock=lambda: now[0], sleep=sleep)
    transport = FakeTransport().add("GET", "/orders/1", ok([{"status": "OPEN", "filled_quantity": 0}]))
    broker = live_broker(transport, rate_limiter=limiter)
    broker.id_map.reserve(live_order())
    broker.id_map.bind("c-1", "1")
    for _ in range(3):
        broker.get_order_status("c-1")
    assert len(transport.requests) == 3
    assert sleeps and sum(sleeps) == pytest.approx(1.0)
