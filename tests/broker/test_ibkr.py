"""IBKRBroker tests with a fake IB client (no gateway, no ib_async needed)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.broker.audit import AuditLog
from trading_system.broker.errors import (
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from trading_system.broker.ibkr import (
    LIVE_PORT,
    PAPER_PORT,
    TWS_LIVE_PORT,
    TWS_PAPER_PORT,
    IBAccountValue,
    IBExecution,
    IBKRBroker,
    IBOrderInfo,
    IBOrderRequest,
    IBPosition,
    classify_account,
    ib_symbol,
    map_ibkr_status,
)
from trading_system.core.models import Instrument, Market, Order, OrderStatus, OrderType, Side, TradingMode

NOW = datetime(2026, 11, 10, 15, tzinfo=UTC)
SPY = Instrument("SPY", Market.US, "ARCA", "USD")
SPY_FRAC = replace(SPY, fractionable=True)
RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")
CASH_VALUES = [IBAccountValue("TradingType-S", "STKCASH"), IBAccountValue("CashBalance", "25000", "USD"),
               IBAccountValue("NetLiquidation", "25000", "USD"), IBAccountValue("TotalCashValue", "25000", "USD")]


class FakeIB:
    def __init__(self, *, accounts: list[str] | None = None, values: list[IBAccountValue] | None = None,
                 fail_connects: int = 0) -> None:
        self.accounts = accounts if accounts is not None else ["DU1234567"]
        self.values = values if values is not None else list(CASH_VALUES)
        self.fail_connects = fail_connects
        self.connected = False
        self.connect_calls: list[tuple[str, int, int]] = []
        self.handler: Callable[[int, int, str], None] | None = None
        self.orders: list[IBOrderInfo] = []
        self.placed: list[IBOrderRequest] = []
        self.cancelled: list[str] = []
        self.execs: list[IBExecution] = []
        self.pos: list[IBPosition] = []
        self.next_status = "PreSubmitted"
        self.place_error: Exception | None = None
        self.find_calls: list[tuple[str, bool]] = []
        self.find_timeout = False
        self.read_notes: list[str] = []
        self.connect_error: Exception | None = None
        self.qualify_result: bool | None = True
        self.connect_messages: list[tuple[int, int, str]] = []

    def connect(self, host: str, port: int, client_id: int, timeout: float) -> None:
        self.connect_calls.append((host, port, client_id))
        if self.connect_error is not None:
            raise self.connect_error
        if self.fail_connects > 0:
            self.fail_connects -= 1
            raise ConnectionRefusedError("refused")
        self.connected = True
        for message in self.connect_messages:
            assert self.handler is not None
            self.handler(*message)

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def set_error_handler(self, handler: Callable[[int, int, str], None]) -> None:
        self.handler = handler

    def managed_accounts(self) -> list[str]:
        return list(self.accounts)

    def account_values(self, account: str) -> list[IBAccountValue]:
        return list(self.values)

    def positions(self, account: str) -> list[IBPosition]:
        return list(self.pos)

    def find_orders(self, order_ref: str, *, strict: bool = False) -> list[IBOrderInfo]:
        self.find_calls.append((order_ref, strict))
        if self.find_timeout:
            if strict:
                raise TransientBrokerError("open-orders read timed out; not sent")
            self.read_notes.append("open-orders read timed out after 8s")
        return [o for o in self.orders if o.order_ref == order_ref]

    def place_order(self, request: IBOrderRequest) -> IBOrderInfo:
        if self.place_error is not None:
            raise self.place_error
        self.placed.append(request)
        info = IBOrderInfo(request.order_ref, len(self.placed), 9000 + len(self.placed), self.next_status,
                           symbol=request.symbol, action=request.action, quantity=request.quantity)
        self.orders.append(info)
        return info

    def cancel_order(self, order_ref: str) -> None:
        self.cancelled.append(order_ref)

    def executions(self) -> list[IBExecution]:
        return list(self.execs)

    def qualify_stock(self, symbol: str) -> bool | None:
        return self.qualify_result

    def set_status(self, order_ref: str, status: str, filled: str = "0") -> None:
        self.orders = [replace(o, status=status, filled=Decimal(filled)) if o.order_ref == order_ref else o
                       for o in self.orders]


def make(fake: FakeIB | None = None, **kwargs: Any) -> tuple[IBKRBroker, FakeIB]:
    fake = fake or FakeIB()
    kwargs.setdefault("env", {})
    return IBKRBroker(client=fake, clock=lambda: NOW, sleep=lambda _: None, **kwargs), fake


def order(cid: str = "US-core-20261110-B-SPY-abc", *, qty: Any = 10, order_type: OrderType = OrderType.MOO,
          instrument: Instrument = SPY, side: Side = Side.BUY, mode: TradingMode = TradingMode.PAPER) -> Order:
    return Order(cid, "US-core", instrument, side, qty, order_type, None, NOW, mode, "US-core")


# ---------------------------------------------------------------- safety

def test_defaults_paper_gateway_port() -> None:
    b, fake = make()
    assert b.mode is TradingMode.PAPER and b.port == PAPER_PORT == 4002 and b.host == "127.0.0.1"
    assert fake.connect_calls == []  # construction never connects


def test_live_never_possible_even_with_both_opt_ins() -> None:
    with pytest.raises(LiveTradingNotAuthorizedError, match="not wired"):
        IBKRBroker(mode=TradingMode.LIVE, allow_live=True, env={"TS_LIVE_CONFIRM": "I_UNDERSTAND_LIVE_RISK"})


@pytest.mark.parametrize("port", [LIVE_PORT, TWS_LIVE_PORT])
def test_live_ports_refused(port: int) -> None:
    with pytest.raises(LiveTradingNotAuthorizedError, match="LIVE port"):
        IBKRBroker(port=port, env={})


def test_tws_paper_port_and_sandbox_mode_allowed() -> None:
    b, _ = make(port=TWS_PAPER_PORT, mode=TradingMode.SANDBOX)
    assert b.port == 7497 and b.mode is TradingMode.SANDBOX


def test_backtest_and_bad_fx_mode_rejected() -> None:
    with pytest.raises(ValueError):
        IBKRBroker(mode=TradingMode.BACKTEST, env={})
    with pytest.raises(ValueError):
        IBKRBroker(fx_mode="magic", env={})


def test_non_paper_account_refused_and_disconnected() -> None:
    b, fake = make(FakeIB(accounts=["U7654321"]))
    with pytest.raises(LiveTradingNotAuthorizedError, match="non-paper"):
        b.get_account()
    assert not fake.connected


def test_margin_account_refused_unless_explicitly_allowed() -> None:
    margin = [IBAccountValue("TradingType-S", "STKMRGN"), IBAccountValue("CashBalance", "1000", "USD")]
    b, _ = make(FakeIB(values=margin))
    with pytest.raises(LiveTradingNotAuthorizedError, match="margin-type"):
        b.get_account()
    b2, _ = make(FakeIB(values=margin), allow_margin_paper_account=True)
    assert b2.get_account().cash == Decimal(1000) and b2.account_type == "margin"


def test_unknown_account_type_refused() -> None:
    b, _ = make(FakeIB(values=[IBAccountValue("CashBalance", "1", "USD")]))
    with pytest.raises(LiveTradingNotAuthorizedError, match="unknown-type"):
        b.get_account()


def test_several_accounts_need_explicit_choice() -> None:
    b, _ = make(FakeIB(accounts=["DU1", "DU2"]))
    with pytest.raises(LiveTradingNotAuthorizedError, match="several"):
        b.get_account()
    b2, _ = make(FakeIB(accounts=["DU1", "DU2"]), account="DU2")
    assert b2.get_account().account_id == "DU2"
    b3, _ = make(FakeIB(accounts=["DU1"]), account="DU9")
    with pytest.raises(LiveTradingNotAuthorizedError, match="not in this session"):
        b3.get_account()


@pytest.mark.parametrize(("values", "expected"), [
    ([IBAccountValue("TradingType-S", "STKCASH")], "cash"),
    ([IBAccountValue("TradingType-S", "STKMRGN")], "margin"),
    ([IBAccountValue("TradingType-S", "PMRGN")], "margin"),
    ([IBAccountValue("BuyingPower", "400000"), IBAccountValue("AvailableFunds", "100000")], "margin"),
    ([IBAccountValue("BuyingPower", "100000"), IBAccountValue("AvailableFunds", "100000")], "cash"),
    ([], "unknown"),
])
def test_classify_account(values: list[IBAccountValue], expected: str) -> None:
    assert classify_account(values) == expected


# ---------------------------------------------------------------- watchdog

def test_reconnects_with_backoff_then_gives_up(tmp_path: Path) -> None:
    sleeps: list[float] = []
    fake = FakeIB(fail_connects=2)
    b = IBKRBroker(client=fake, sleep=sleeps.append, env={}, audit=AuditLog(tmp_path / "a.jsonl"))
    assert b.get_account().cash == Decimal(25000)
    assert len(fake.connect_calls) == 3 and sleeps == [2.0, 4.0]
    dead = IBKRBroker(client=FakeIB(fail_connects=99), sleep=lambda _: None, env={}, max_reconnect_attempts=2)
    with pytest.raises(TransientBrokerError, match="weekly"):
        dead.get_account()


def test_connectivity_codes_trigger_reconnect(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    b, fake = make(audit=audit)
    b.get_account()
    assert fake.handler is not None
    fake.handler(-1, 1100, "Connectivity between IB and TWS has been lost")
    fake.handler(-1, 1102, "restored - data maintained")
    b.get_account()
    assert len(fake.connect_calls) == 1  # 1102: nothing to resubscribe
    fake.handler(-1, 1101, "restored - data lost")
    b.get_account()
    assert len(fake.connect_calls) == 2  # 1101: reconnect to resubscribe
    fake.handler(-1, 1100, "lost")
    b.get_account()
    assert len(fake.connect_calls) == 3
    assert audit.read(event="ibkr_connectivity_lost") and audit.read(event="ibkr_connectivity_restored")


def test_connect_error_names_the_exception_type() -> None:
    fake = FakeIB()
    fake.connect_error = TimeoutError()  # what ib_async raises when the API handshake/startup sync stalls
    b, _ = make(fake, max_reconnect_attempts=1)
    with pytest.raises(TransientBrokerError, match=r"\(TimeoutError\)\. If IB Gateway is running.*client id 17"):
        b.get_account()


def test_broken_data_farms_degrade_check_but_reads_work(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    fake = FakeIB()
    fake.connect_messages = [(-1, 2103, "Market data farm connection is broken:hfarm"),
                             (-1, 2105, "HMDS data farm connection is broken:apachmds"),
                             (-1, 2157, "Sec-def data farm connection is broken:secdefhk"),
                             (-1, 2104, "Market data farm connection is OK:usfarm")]
    fake.qualify_result = None  # contract lookup timed out
    b, _ = make(fake, audit=audit)
    report = b.check()
    assert report["data_farms"].startswith("DEGRADED - broken: apachmds (historical data), hfarm (market data), "
                                           "secdefhk (sec-def). Account, cash, position and order reads")
    assert report["us_stock_contract_ok"].startswith("unknown") and report["positions"] == 0
    assert b.get_account().cash == Decimal(25000)
    assert len(audit.read(event="ibkr_data_farm_broken")) == 3
    assert fake.handler is not None
    fake.handler(-1, 2158, "Sec-def data farm connection is OK:secdefhk")
    assert b.data_farms["secdefhk"] == ("sec-def", "ok")


def test_read_only_api_reported_and_orders_refused_before_any_lookup(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    b, fake = make(audit=audit)
    assert b.check()["api_mode"].startswith("read-write")
    assert fake.handler is not None
    fake.handler(-1, 321, "Error validating request.-'bZ' : cause - The API interface is currently in Read-Only mode.")
    assert b.check()["api_mode"].startswith("READ-ONLY") and audit.read(event="ibkr_api_read_only")
    fake.find_calls.clear()
    with pytest.raises(TransientBrokerError, match="Read-Only API"):
        b.submit(order())
    assert fake.placed == [] and fake.find_calls == []
    fake.connected = False  # a fresh session re-learns the API mode
    b.get_account()
    assert not b.api_read_only

# ---------------------------------------------------------------- orders

def test_whole_share_moo_uses_opg() -> None:
    b, fake = make()
    assert b.submit(order()) == "ibkr-perm-9001"
    [req] = fake.placed
    assert (req.symbol, req.action, req.quantity, req.order_type, req.tif, req.account, req.outside_rth) == \
        ("SPY", "BUY", Decimal(10), "MKT", "OPG", "DU1234567", False)
    assert req.order_ref == order().client_order_id


def test_fractional_moo_is_sent_as_day_market() -> None:
    b, fake = make()
    b.submit(order(qty=Decimal("1.234567"), instrument=SPY_FRAC))
    assert fake.placed[0].tif == "DAY" and fake.placed[0].quantity == Decimal("1.234567")


def test_market_order_is_day() -> None:
    b, fake = make()
    b.submit(order(order_type=OrderType.MARKET))
    assert fake.placed[0].tif == "DAY"


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"instrument": RELIANCE}, "U.S."),
    ({"qty": Decimal("1.5")}, "fractionable"),
    ({"qty": Decimal("1.0000001"), "instrument": SPY_FRAC}, "qty_step"),
    ({"qty": 0}, "positive"),
    ({"order_type": OrderType.LIMIT}, "not supported"),
    ({"mode": TradingMode.SANDBOX}, "mode"),
])
def test_validation(kwargs: dict[str, Any], match: str) -> None:
    b, fake = make()
    with pytest.raises(OrderRejectedError, match=match):
        b.submit(order(**kwargs))
    assert fake.placed == [] and fake.connect_calls == []


def test_idempotent_replay_and_order_ref_recovery() -> None:
    b, fake = make()
    first = b.submit(order())
    assert b.submit(order()) == first and len(fake.placed) == 1
    # Fresh process (new id map) but the order exists at IBKR under its orderRef -> adopted, not resent.
    b2, _ = make(fake)
    assert b2.submit(order()) == first and len(fake.placed) == 1


def test_place_exception_is_transient_and_audited(tmp_path: Path) -> None:
    fake = FakeIB()
    fake.place_error = RuntimeError("socket closed")
    b, _ = make(fake, audit=AuditLog(tmp_path / "a.jsonl"))
    with pytest.raises(TransientBrokerError, match="orderRef"):
        b.submit(order())
    assert b.audit is not None and b.audit.read(event="ibkr_submit_error")


def test_immediate_inactive_is_rejection_with_errors() -> None:
    fake = FakeIB()
    fake.next_status = "Inactive"
    b, _ = make(fake)
    b.get_account()
    assert fake.handler is not None
    fake.handler(1, 10243, "Fractional-sized order cannot be placed with OPG")
    with pytest.raises(OrderRejectedError, match="10243"):
        b.submit(order())


def test_status_mapping_and_lookup() -> None:
    b, fake = make()
    cid = order().client_order_id
    b.submit(order())
    assert b.get_order_status(cid) is OrderStatus.SUBMITTED
    fake.set_status(cid, "Submitted", "3")
    assert b.get_order_status(cid) is OrderStatus.PARTIALLY_FILLED
    fake.set_status(cid, "Filled", "10")
    assert b.get_order_status(cid) is OrderStatus.FILLED
    with pytest.raises(UnknownOrderError):
        b.get_order_status("nope")


@pytest.mark.parametrize(("raw", "expected"), [
    ("PendingSubmit", OrderStatus.SUBMITTED), ("PreSubmitted", OrderStatus.SUBMITTED),
    ("Filled", OrderStatus.FILLED), ("Cancelled", OrderStatus.CANCELLED), ("ApiCancelled", OrderStatus.CANCELLED),
    ("Inactive", OrderStatus.REJECTED), ("Mystery", OrderStatus.SUBMITTED),
])
def test_map_status(raw: str, expected: OrderStatus) -> None:
    assert map_ibkr_status(raw) is expected


def test_status_when_order_not_visible_uses_executions() -> None:
    b, fake = make()
    cid = order().client_order_id
    b.submit(order())
    fake.orders = []
    fake.execs = [IBExecution("e1", cid, 9001, "SPY", "BOT", Decimal(10), Decimal("500"), NOW)]
    assert b.get_order_status(cid) is OrderStatus.FILLED
    fake.execs = []
    assert b.get_order_status(cid) is OrderStatus.SUBMITTED


def test_unsent_reserved_order_is_new() -> None:
    b, _ = make()
    b.id_map.reserve(order())
    assert b.get_order_status(order().client_order_id) is OrderStatus.NEW


def test_cancel_paths() -> None:
    b, fake = make()
    cid = order().client_order_id
    b.submit(order())
    b.cancel(cid)
    assert fake.cancelled == [cid]
    fake.set_status(cid, "Filled", "10")
    with pytest.raises(OrderNotCancellableError):
        b.cancel(cid)
    fake.set_status(cid, "Cancelled")
    b.cancel(cid)
    assert fake.cancelled == [cid]
    with pytest.raises(UnknownOrderError):
        b.cancel("nope")


# ---------------------------------------------------------------- fills / account

def test_fills_use_order_ref_and_commission(tmp_path: Path) -> None:
    b, fake = make(audit=AuditLog(tmp_path / "a.jsonl"))
    cid = order().client_order_id
    b.submit(order())
    fake.execs = [
        IBExecution("e2", cid, 9001, "SPY", "BOT", Decimal(4), Decimal("501"), NOW + timedelta(seconds=2),
                    Decimal("0.35")),
        IBExecution("e1", cid, 9001, "SPY", "BOT", Decimal(6), Decimal("500"), NOW + timedelta(seconds=1), None),
        IBExecution("e9", "manual", 1, "QQQ", "SLD", Decimal(1), Decimal("400"), NOW, Decimal(1)),
    ]
    fills = b.get_fills(NOW)
    assert [(f.quantity, f.price, f.fees) for f in fills] == [(6, Decimal(500), Decimal(0)),
                                                              (4, Decimal(501), Decimal("0.35"))]
    assert fills[0].broker_order_id == "ibkr-perm-9001" and fills[0].instrument == SPY
    b.get_fills(NOW)
    assert b.audit is not None and len(b.audit.read(event="ibkr_foreign_execution")) == 1
    assert b.get_fills(NOW + timedelta(minutes=1)) == []


def test_fractional_fill_quantity_is_decimal() -> None:
    b, fake = make()
    o = order(qty=Decimal("0.5"), instrument=SPY_FRAC)
    b.submit(o)
    fake.execs = [IBExecution("e1", o.client_order_id, 9001, "SPY", "BOT", Decimal("0.5"), Decimal(500), NOW)]
    [fill] = b.get_fills(NOW)
    assert fill.quantity == Decimal("0.5") and isinstance(fill.quantity, Decimal)


def test_account_positions_and_usd_cash() -> None:
    fake = FakeIB()
    fake.pos = [IBPosition("SPY", "STK", "USD", "ARCA", Decimal(10), Decimal(480), Decimal(5000)),
                IBPosition("BRK B", "STK", "USD", "NYSE", Decimal("0.5"), Decimal(400), None),
                IBPosition("EUR", "CASH", "USD", "IDEALPRO", Decimal(100), Decimal(1), None),
                IBPosition("SAP", "STK", "EUR", "IBIS", Decimal(1), Decimal(100), None)]
    b, _ = make(fake)
    account = b.get_account()
    assert account.account_id == "DU1234567" and account.currency == "USD" and account.cash == Decimal(25000)
    assert [(p.instrument.symbol, p.quantity) for p in account.positions] == [("BRK.B", Decimal("0.5")), ("SPY", 10)]
    assert account.equity == Decimal(25000) + Decimal(5000) + Decimal(200)


INR_VALUES = [IBAccountValue("TradingType-S", "STKMRGN"), IBAccountValue("NetLiquidation", "1000000", "INR"),
              IBAccountValue("CashBalance", "1000000", "INR"), IBAccountValue("CashBalance", "1000000", "BASE"),
              IBAccountValue("ExchangeRate", "1.00", "INR"), IBAccountValue("ExchangeRate", "88.50", "USD")]


def test_inr_base_usd_cash_only_reports_zero_usd() -> None:
    b, _ = make(FakeIB(values=INR_VALUES, accounts=["DUR346129"]), allow_margin_paper_account=True)
    assert b.get_account().cash == Decimal(0)


def test_inr_base_convert_base_mode() -> None:
    b, _ = make(FakeIB(values=INR_VALUES, accounts=["DUR346129"]), allow_margin_paper_account=True,
                fx_mode="convert_base")
    assert b.get_account().cash == (Decimal(1000000) / Decimal("88.50")).quantize(Decimal("0.01"))
    detail = b.check()
    assert detail["base_currency"] == "INR" and detail["account"] == "DUR346129"
    assert detail["us_stock_contract_ok"] is True and detail["cash_by_currency"]["INR"] == "1000000"


def test_ib_symbol() -> None:
    assert ib_symbol("brk.b") == "BRK B" and ib_symbol("SPY") == "SPY"


def test_repr_and_close() -> None:
    b, fake = make()
    b.get_account()
    assert "4002" in repr(b)
    b.close()
    assert not fake.connected



def test_ib_async_client_treats_none_slot_as_unqualified() -> None:
    pytest.importorskip("ib_async")
    from trading_system.broker.ibkr import IbAsyncClient

    class Stub:
        def __init__(self, result: list[Any]) -> None:
            self.result = result

        def qualifyContracts(self, *contracts: Any) -> list[Any]:
            return self.result

    client = IbAsyncClient()
    client.ib = Stub([None])  # type: ignore[assignment]
    assert client.qualify_stock("NOPE") is False
    with pytest.raises(OrderRejectedError, match="unknown or ambiguous"):
        client.place_order(IBOrderRequest("NOPE", "BUY", Decimal(1), "MKT", "DAY", "ref", "DU1"))
    client.ib = Stub([object()])  # type: ignore[assignment]
    assert client.qualify_stock("SPY") is True



# ---------------------------------------------------------------- FX fallback / bounded reads (free trial)

FREE_TRIAL_VALUES = [IBAccountValue(tag, "1000000", "INR")
                     for tag in ("BuyingPower", "AvailableFunds", "NetLiquidation", "TotalCashValue")]


class StubFx:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, Decimal | None]] = []

    def usd_rate(self, currency: str, *, ibkr_rate: Decimal | None = None, ibkr_as_of: Any = None) -> Any:
        from trading_system.broker.fx import FxQuote

        self.calls.append((currency, ibkr_rate))
        if self.error is not None:
            raise self.error
        if ibkr_rate:
            return FxQuote(currency, ibkr_rate, NOW.date(), "ibkr", "IBKR", NOW)
        return FxQuote(currency, Decimal("93.928393"), NOW.date(), "ecb", "https://ecb", NOW)


def test_free_trial_without_fx_rows_uses_fallback_rate_and_audits(tmp_path: Path) -> None:
    fx = StubFx()
    b, _ = make(FakeIB(values=FREE_TRIAL_VALUES, accounts=["DUR346129"]), fx_mode="convert_base", fx_provider=fx,
                audit=AuditLog(tmp_path / "a.jsonl"))
    account = b.get_account()
    assert b.account_type == "cash"
    assert account.cash == (Decimal(1000000) / Decimal("93.928393")).quantize(Decimal("0.01"))
    assert fx.calls == [("INR", None)]
    b.get_account()
    assert b.audit is not None
    [event] = b.audit.read(event="ibkr_fx_rate")  # audited once per distinct (source, date, rate)
    assert event["payload"]["source"] == "ecb" and event["payload"]["as_of"] == NOW.date().isoformat()
    detail = b.check()
    assert detail["fx_rate"].startswith("93.928393 INR/USD from ecb")
    assert detail["total_cash_value"] == {"INR": "1000000"} and detail["order_reads"] == "ok"


def test_ibkr_exchange_rate_is_passed_first() -> None:
    fx = StubFx()
    b, _ = make(FakeIB(values=INR_VALUES, accounts=["DUR346129"]), allow_margin_paper_account=True,
                fx_mode="convert_base", fx_provider=fx)
    b.get_account()
    assert fx.calls == [("INR", Decimal("88.50"))]


def test_no_fx_rate_fails_clearly(tmp_path: Path) -> None:
    from trading_system.broker.errors import BrokerError
    from trading_system.broker.fx import FxRateUnavailableError

    fx = StubFx(FxRateUnavailableError("no USD/INR rate within 5 days: ecb: OSError"))
    b, _ = make(FakeIB(values=FREE_TRIAL_VALUES, accounts=["DUR346129"]), fx_mode="convert_base", fx_provider=fx,
                audit=AuditLog(tmp_path / "a.jsonl"))
    with pytest.raises(BrokerError, match=r"cannot convert INR cash to USD.*ecb: OSError"):
        b.get_account()
    assert b.audit is not None and b.audit.read(event="ibkr_fx_unavailable")


def test_order_lookup_timeout_blocks_send_but_not_reads() -> None:
    fake = FakeIB()
    b, _ = make(fake)
    fake.find_timeout = True
    with pytest.raises(TransientBrokerError, match="not sent"):
        b.submit(order())
    assert fake.placed == [] and fake.find_calls[-1] == (order().client_order_id, True)
    detail = b.check()  # empty account: non-strict reads fall back to the session cache
    assert detail["order_reads"].startswith("session cache used: open-orders read timed out")
    assert detail["api_mode"].startswith("read-write")


def test_ib_async_client_bounds_reads_and_falls_back_to_cache() -> None:
    pytest.importorskip("ib_async")
    from trading_system.broker.ibkr import IbAsyncClient

    class SlowIB:
        RequestTimeout = 0.0

        def trades(self) -> list[Any]:
            return []

        def fills(self) -> list[Any]:
            return []

        def reqAllOpenOrders(self) -> list[Any]:
            raise TimeoutError

        def reqCompletedOrders(self, apiOnly: bool) -> list[Any]:
            raise TimeoutError

        def reqExecutions(self) -> list[Any]:
            raise TimeoutError

    client = IbAsyncClient(read_timeout=3)
    assert client.ib.RequestTimeout == 3
    client.ib = SlowIB()  # type: ignore[assignment]
    assert client.find_orders("x") == [] and client.executions() == []
    assert any("open-orders read timed out after 3s" in n for n in client.read_notes)
    with pytest.raises(TransientBrokerError, match="not sent"):
        client.find_orders("x", strict=True)


def test_ib_async_client_read_only_api_skips_completed_orders() -> None:
    pytest.importorskip("ib_async")
    from trading_system.broker.ibkr import IbAsyncClient

    class ReadOnlyIB:
        completed_calls = 0

        def trades(self) -> list[Any]:
            return []

        def reqAllOpenOrders(self) -> list[Any]:
            return []

        def reqCompletedOrders(self, apiOnly: bool) -> list[Any]:
            self.completed_calls += 1
            raise TimeoutError

    client = IbAsyncClient(read_timeout=3)
    stub = ReadOnlyIB()
    client.ib = stub  # type: ignore[assignment]
    seen: list[int] = []
    client.set_error_handler(lambda _r, code, _m: seen.append(code))
    client._on_error(-1, 321, "Error validating request.-'bZ' : cause - The API interface is currently in "
                              "Read-Only mode.")
    assert client.api_read_only and seen == [321]
    assert client.find_orders("x") == [] and stub.completed_calls == 0
    assert any("Read-Only" in n for n in client.read_notes)
    with pytest.raises(TransientBrokerError, match="Read-Only API"):
        client.find_orders("x", strict=True)
