"""Interactive Brokers (IBKR) adapter: **PAPER only**, U.S. stocks/ETFs, via IB Gateway / TWS (TWS API).

Safety model (LIVE is not wired)
--------------------------------
* ``TradingMode.LIVE`` always raises :class:`LiveTradingNotAuthorizedError` (even with ``allow_live`` and
  ``TS_LIVE_CONFIRM``): there is no live IBKR path in this build. ``SANDBOX`` is treated as paper.
* Default endpoint: IB Gateway **paper** at ``127.0.0.1:4002`` (TWS paper: 7497). The live ports **4001**
  (Gateway) and **7496** (TWS) are refused at construction.
* After connecting, every managed account must be a paper account (IBKR paper account ids start with
  ``D``, e.g. ``DU1234567``); otherwise the session is refused and disconnected.
* Cash account only: the account type is read from ``TradingType-S`` (``STKCASH`` = cash; anything with
  ``MRGN``/``MARGIN``/``PM`` = margin), falling back to ``BuyingPower`` vs ``AvailableFunds`` (cash accounts
  have no leverage). Margin or unknown is refused unless ``allow_margin_paper_account=True`` (paper only, for
  IBKR free-trial paper accounts, which may be margin-type); buys are then still planned from cash only.
* Credential-free: authentication happens when *you* log into IB Gateway/TWS (no API key exists and this
  process never sees or stores your IBKR password). IB Gateway needs a manual re-login at least weekly.

Orders
------
``MARKET`` -> ``MKT``/``DAY``; ``MOO`` -> ``MKT`` + ``tif=OPG`` for whole shares. IBKR does not accept
fractional quantities with OPG/MOC, so a *fractional* MOO is sent as a ``DAY`` market order (like Alpaca):
submitted outside regular hours it waits for the next regular-session open and executes at market just after
the opening auction (not in it). LIMIT orders are not supported. ``outsideRth`` is always false.

Idempotency and recovery
------------------------
``orderRef`` = ``client_order_id`` (unique per order). The id is reserved in the :class:`OrderIdMap` before
placing; before every placement the adapter searches open + completed orders for that ``orderRef`` and adopts
an existing order instead of sending a second one. Fills are matched by ``orderRef`` too.

Connectivity watchdog
---------------------
TWS error codes 1100 (connectivity lost), 1101 (restored, data lost -> resubscribe by reconnecting) and 1102
(restored, data kept) are tracked; every call first ensures a healthy connection, reconnecting up to
``max_reconnect_attempts`` times with backoff, else :class:`TransientBrokerError` (the OMS retries later).

Base currency / FX (e.g. an IBKR India paper account in INR)
-----------------------------------------------------------
``fx_mode="usd_cash_only"`` (default) reports only the USD cash balance, so with INR-only cash nothing is bought
until USD exists (strict cash discipline). ``fx_mode="convert_base"`` (paper only) reports total cash converted
from the base currency; IBKR then books USD buys against the base-currency cash (a negative USD balance offset by
INR, or an automatic conversion where IBKR offers it). The USD rate comes from IBKR's own ``ExchangeRate`` account
value when present, else from :class:`~trading_system.broker.fx.FxRateProvider` (ECB reference rate, then Yahoo;
rejected when older than 5 days); the source and date of every rate used are audited (``ibkr_fx_rate``). See
docs/brokers-onboarding.md.

Order reads
-----------
``ib_async`` blocks without a timeout on order/execution requests; :class:`IbAsyncClient` bounds them
(``read_timeout``, default 8 s). Status/fills/check fall back to the session cache filled at connect time (an empty
paper account is fine). The duplicate check before placing an order is strict: if the order lookup times out the
order is NOT sent (:class:`TransientBrokerError`), because an incomplete cache could hide an earlier order.

Connection, Read-Only API and data farms
----------------------------------------
:class:`IbAsyncClient` connects with ``ib_async``'s ``readonly=True``, which only skips ib_async's own startup
open/completed-order sync; the adapter does those reads itself, bounded. (With the Gateway's "Read-Only API" setting
ticked, that startup sync is rejected with warning 321 and never completes, so a read-write connect would time out.)
A Read-Only API is detected from warning 321 and reported by ``check()``; order placement then refuses up front.
Data-farm warnings 2103/2105/2157 (market data / historical / sec-def farm broken) only degrade quotes and contract
lookups; account, cash, position and order reads do not use them, so they are reported, not fatal. Connection
errors always name the exception type (a bare ``TimeoutError`` has an empty message).
"""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol

from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from trading_system.core.quantity import as_quantity, is_valid_quantity

from .audit import AuditLog
from .costs import USCostModel
from .errors import (
    BrokerError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from .fx import FxQuote, FxRateProvider
from .idmap import OrderIdMap
from .safety import ensure_order_mode, resolve_mode
from .serialization import order_from_dict

DEFAULT_HOST: Final = "127.0.0.1"
PAPER_PORT: Final = 4002          # IB Gateway paper
TWS_PAPER_PORT: Final = 7497      # TWS paper
LIVE_PORT: Final = 4001           # IB Gateway live (refused)
TWS_LIVE_PORT: Final = 7496       # TWS live (refused)
LIVE_PORTS: Final = frozenset({LIVE_PORT, TWS_LIVE_PORT})
DEFAULT_CLIENT_ID: Final = 17
FX_MODES: Final = ("usd_cash_only", "convert_base")

CONNECTIVITY_LOST: Final = 1100
RESTORED_DATA_LOST: Final = 1101
RESTORED_DATA_KEPT: Final = 1102
API_VALIDATION_WARNING: Final = 321  # incl. "The API interface is currently in Read-Only mode"
# TWS data-farm status codes -> (farm kind, state).
DATA_FARM_CODES: Final[Mapping[int, tuple[str, str]]] = {
    2103: ("market data", "broken"), 2104: ("market data", "ok"), 2108: ("market data", "inactive"),
    2105: ("historical data", "broken"), 2106: ("historical data", "ok"), 2107: ("historical data", "inactive"),
    2157: ("sec-def", "broken"), 2158: ("sec-def", "ok"),
}
READ_ONLY_API_HINT: Final = ("IB Gateway's API is in Read-Only mode, so orders cannot be placed: in IB Gateway open "
                             "Configure > Settings > API > Settings and untick 'Read-Only API'")


def is_read_only_api_message(code: int, message: str) -> bool:
    return code == API_VALIDATION_WARNING and "read-only" in message.lower()


def describe_exception(exc: BaseException) -> str:
    """``TypeName: message`` (just ``TypeName`` when the message is empty, e.g. a bare ``TimeoutError``)."""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__

_STATUS_MAP: Final[Mapping[str, OrderStatus]] = {
    "pendingsubmit": OrderStatus.SUBMITTED,
    "apipending": OrderStatus.SUBMITTED,
    "presubmitted": OrderStatus.SUBMITTED,
    "submitted": OrderStatus.SUBMITTED,
    "pendingcancel": OrderStatus.SUBMITTED,
    "filled": OrderStatus.FILLED,
    "cancelled": OrderStatus.CANCELLED,
    "apicancelled": OrderStatus.CANCELLED,
    "inactive": OrderStatus.REJECTED,
}
_TERMINAL_NOT_CANCELLABLE: Final = frozenset({OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.EXPIRED})
_ACTION = {Side.BUY: "BUY", Side.SELL: "SELL"}
_SIDE_FROM_EXEC = {"BOT": Side.BUY, "BUY": Side.BUY, "SLD": Side.SELL, "SELL": Side.SELL}


def map_ibkr_status(status: str, filled: Decimal | int = 0) -> OrderStatus:
    """IBKR order status -> :class:`OrderStatus` (unknown -> SUBMITTED; working with fills -> PARTIALLY_FILLED)."""
    mapped = _STATUS_MAP.get(status.strip().lower(), OrderStatus.SUBMITTED)
    if mapped is OrderStatus.SUBMITTED and Decimal(filled) > 0:
        return OrderStatus.PARTIALLY_FILLED
    return mapped


# ---------------------------------------------------------------------------- client protocol

@dataclass(frozen=True)
class IBAccountValue:
    tag: str
    value: str
    currency: str = ""


@dataclass(frozen=True)
class IBPosition:
    symbol: str
    sec_type: str
    currency: str
    exchange: str
    quantity: Decimal
    avg_cost: Decimal
    market_value: Decimal | None = None


@dataclass(frozen=True)
class IBOrderRequest:
    symbol: str
    action: str
    quantity: Decimal
    order_type: str
    tif: str
    order_ref: str
    account: str
    outside_rth: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"symbol": self.symbol, "action": self.action, "totalQuantity": str(self.quantity),
                "orderType": self.order_type, "tif": self.tif, "orderRef": self.order_ref,
                "account": self.account, "outsideRth": self.outside_rth}


@dataclass(frozen=True)
class IBOrderInfo:
    order_ref: str
    order_id: int
    perm_id: int
    status: str
    filled: Decimal = Decimal(0)
    remaining: Decimal = Decimal(0)
    symbol: str = ""
    action: str = ""
    quantity: Decimal = Decimal(0)
    errors: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class IBExecution:
    exec_id: str
    order_ref: str
    perm_id: int
    symbol: str
    side: str
    shares: Decimal
    price: Decimal
    time: datetime
    commission: Decimal | None = None


class IBClient(Protocol):
    """The slice of the TWS API the adapter needs (real: :class:`IbAsyncClient`; tests: a fake)."""

    def connect(self, host: str, port: int, client_id: int, timeout: float) -> None: ...

    def disconnect(self) -> None: ...

    def is_connected(self) -> bool: ...

    def set_error_handler(self, handler: Callable[[int, int, str], None]) -> None: ...

    def managed_accounts(self) -> list[str]: ...

    def account_values(self, account: str) -> list[IBAccountValue]: ...

    def positions(self, account: str) -> list[IBPosition]: ...

    def find_orders(self, order_ref: str, *, strict: bool = False) -> list[IBOrderInfo]: ...

    def place_order(self, request: IBOrderRequest) -> IBOrderInfo: ...

    def cancel_order(self, order_ref: str) -> None: ...

    def executions(self) -> list[IBExecution]: ...

    # True/False, or None when the contract lookup timed out (e.g. a broken sec-def data farm).
    def qualify_stock(self, symbol: str) -> bool | None: ...


# ---------------------------------------------------------------------------- account classification

def classify_account(values: list[IBAccountValue]) -> str:
    """``"cash"``, ``"margin"`` or ``"unknown"`` from TWS account values (see module docstring)."""
    tags: dict[str, str] = {}
    for v in values:
        tags.setdefault(v.tag, v.value)
    trading_type = (tags.get("TradingType-S") or tags.get("TradingType") or "").upper()
    if trading_type:
        if "CASH" in trading_type:
            return "cash"
        if any(word in trading_type for word in ("MRGN", "MARGIN", "PM", "REGT")):
            return "margin"
    try:
        buying_power = Decimal(tags["BuyingPower"])
        available = Decimal(tags["AvailableFunds"])
    except (KeyError, InvalidOperation):
        return "unknown"
    if available > 0 and buying_power > available * Decimal("1.05"):
        return "margin"
    if available >= 0 and buying_power <= available * Decimal("1.05"):
        return "cash"
    return "unknown"


def _value(values: list[IBAccountValue], tag: str, currency: str | None = None) -> Decimal | None:
    for v in values:
        if v.tag == tag and (currency is None or v.currency == currency):
            try:
                return Decimal(v.value)
            except InvalidOperation:
                return None
    return None


def _base_currency(values: list[IBAccountValue]) -> str:
    for v in values:
        if v.tag in ("NetLiquidation", "TotalCashValue") and v.currency and v.currency != "BASE":
            return v.currency
    for v in values:
        if v.tag == "ExchangeRate" and v.currency not in ("", "BASE") and v.value.strip() in ("1", "1.0", "1.00"):
            return v.currency
    return "USD"


def ib_symbol(symbol: str) -> str:
    """IBKR uses a space for share classes (``BRK B``) where most feeds use a dot (``BRK.B``)."""
    return symbol.strip().upper().replace(".", " ").replace("-", " ")


def _gateway_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------- adapter

class IBKRBroker:
    """IBKR PAPER adapter implementing the :class:`~trading_system.core.interfaces.Broker` protocol."""

    # IBKR moves cash without fills (FX revaluation of a non-USD base under ``convert_base``, dividends,
    # withholding, interest): the OMS adopts it when positions agree (OrderManager.sync_ledger_cash).
    ledger_cash_sync = True

    def __init__(
        self,
        *,
        mode: TradingMode = TradingMode.PAPER,
        allow_live: bool = False,
        env: Mapping[str, str] | None = None,
        host: str = DEFAULT_HOST,
        port: int | None = None,
        client_id: int = DEFAULT_CLIENT_ID,
        account: str | None = None,
        client: IBClient | None = None,
        client_factory: Callable[[], IBClient] | None = None,
        id_map: OrderIdMap | None = None,
        audit: AuditLog | None = None,
        cost_model: USCostModel | None = None,
        clock: Callable[[], datetime] | None = None,
        connect_timeout: float = 10.0,
        allow_margin_paper_account: bool = False,
        fx_mode: str = "usd_cash_only",
        max_reconnect_attempts: int = 3,
        reconnect_backoff: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        fx_provider: FxRateProvider | None = None,
        read_timeout: float = 8.0,
    ) -> None:
        del allow_live  # accepted for signature compatibility; LIVE is refused regardless
        if mode is TradingMode.LIVE:
            raise LiveTradingNotAuthorizedError(
                "IBKR LIVE is not wired in this build: IBKRBroker connects to a PAPER account only.")
        self.mode: TradingMode = resolve_mode(mode, env=env, supported=(TradingMode.PAPER, TradingMode.SANDBOX))
        self.host = host
        self.port = PAPER_PORT if port is None else int(port)
        if self.port in LIVE_PORTS:
            raise LiveTradingNotAuthorizedError(
                f"port {self.port} is an IBKR LIVE port (Gateway 4001 / TWS 7496); use the paper port "
                f"{PAPER_PORT} (Gateway) or {TWS_PAPER_PORT} (TWS). IBKR LIVE is not wired.")
        if fx_mode not in FX_MODES:
            raise ValueError(f"fx_mode must be one of {FX_MODES}")
        self.client_id = int(client_id)
        self.account = account
        self.fx_mode = fx_mode
        self.allow_margin_paper_account = allow_margin_paper_account
        self._client = client
        self._client_factory = client_factory
        self.id_map = id_map if id_map is not None else OrderIdMap()
        self.audit = audit
        self.cost_model = cost_model if cost_model is not None else USCostModel()
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self.connect_timeout = connect_timeout
        self.max_reconnect_attempts = max(1, max_reconnect_attempts)
        self.reconnect_backoff = reconnect_backoff
        self._sleep = sleep
        self._connectivity_lost = False
        self._needs_resubscribe = False
        self._verified = False
        self.account_type: str | None = None
        self._order_errors: dict[int, list[str]] = {}
        self._reported_foreign: set[str] = set()
        self.fx_provider = fx_provider if fx_provider is not None else FxRateProvider()
        self.read_timeout = read_timeout
        self.last_fx: FxQuote | None = None
        self._audited_fx: tuple[str, str, str] | None = None
        self.data_farms: dict[str, tuple[str, str]] = {}  # farm name -> (kind, state)
        self.api_read_only = False

    def __repr__(self) -> str:
        return (f"IBKRBroker(mode={self.mode.value}, host={self.host!r}, port={self.port}, "
                f"client_id={self.client_id}, account={self.account!r})")

    # ------------------------------------------------------------------ connection / watchdog

    def _audit(self, event: str, client_order_id: str | None = None, **payload: Any) -> None:
        if self.audit is not None:
            payload.setdefault("mode", self.mode.value)
            self.audit.append(event, client_order_id=client_order_id, **payload)

    def _on_error(self, req_id: int, code: int, message: str) -> None:
        if code == CONNECTIVITY_LOST:
            self._connectivity_lost = True
            self._audit("ibkr_connectivity_lost", None, code=code, message=message)
        elif code in (RESTORED_DATA_LOST, RESTORED_DATA_KEPT):
            self._connectivity_lost = False
            self._needs_resubscribe = self._needs_resubscribe or code == RESTORED_DATA_LOST
            self._audit("ibkr_connectivity_restored", None, code=code, message=message)
        elif code in DATA_FARM_CODES:
            kind, state = DATA_FARM_CODES[code]
            name = message.rsplit(":", 1)[-1].strip() if ":" in message else kind
            if self.data_farms.get(name) != (kind, state) and state == "broken":
                self._audit("ibkr_data_farm_broken", None, code=code, farm=name, kind=kind)
            self.data_farms[name] = (kind, state)
        elif is_read_only_api_message(code, message):
            if not self.api_read_only:
                self._audit("ibkr_api_read_only", None, code=code, message=message[:300])
            self.api_read_only = True
        elif req_id and req_id > 0:
            self._order_errors.setdefault(req_id, []).append(f"{code}: {message}")

    def _new_client(self) -> IBClient:
        if self._client_factory is not None:
            return self._client_factory()
        return IbAsyncClient(read_timeout=self.read_timeout)

    def _connect_once(self) -> None:
        if self._client is None:
            self._client = self._new_client()
        client = self._client
        client.set_error_handler(self._on_error)
        self.api_read_only = False
        self.data_farms = {}
        client.connect(self.host, self.port, self.client_id, self.connect_timeout)
        self._connectivity_lost = False
        self._needs_resubscribe = False

    def _ensure_connected(self) -> IBClient:
        healthy = (self._client is not None and self._client.is_connected() and not self._connectivity_lost
                   and not self._needs_resubscribe)
        if not healthy:
            last: Exception | None = None
            for attempt in range(1, self.max_reconnect_attempts + 1):
                try:
                    if self._client is not None and self._client.is_connected():
                        self._client.disconnect()
                    self._connect_once()
                    last = None
                    break
                except Exception as exc:  # connection refused, timeouts, API errors
                    last = exc
                    self._audit("ibkr_connect_error", None, attempt=attempt, error_type=type(exc).__name__,
                                error=str(exc)[:300])
                    if attempt < self.max_reconnect_attempts:
                        self._sleep(self.reconnect_backoff * attempt)
            if last is not None:
                start = ("start IB Gateway, log into the PAPER account (re-login is required at least weekly) and "
                         "enable the API socket.")
                if isinstance(last, ConnectionRefusedError):
                    hint = "Nothing is accepting connections: " + start
                else:
                    hint = (f"If IB Gateway is running and logged in, the API handshake or session start failed: "
                            f"check that client id {self.client_id} is not used by another API session, that "
                            "127.0.0.1 is a trusted IP in Gateway's API settings, and the Gateway log. Otherwise "
                            + start)
                raise TransientBrokerError(
                    f"IB Gateway/TWS not reachable at {self.host}:{self.port} ({describe_exception(last)}). "
                    + hint) from last
            self._verified = False
        client = self._client
        if client is None:  # pragma: no cover - _connect_once always sets it
            raise TransientBrokerError("IBKR client was not created")
        if not self._verified:
            self._verify_session(client)
        return client

    def _verify_session(self, client: IBClient) -> None:
        accounts = [a for a in client.managed_accounts() if a]
        if not accounts:
            raise TransientBrokerError("IBKR session reports no managed accounts yet; retry after login completes")
        non_paper = [a for a in accounts if not a.upper().startswith("D")]
        if non_paper:
            client.disconnect()
            raise LiveTradingNotAuthorizedError(
                f"IBKR session exposes non-paper account(s) {non_paper}: paper account ids start with 'D' "
                "(e.g. DU1234567). Log IB Gateway into the PAPER account. IBKR LIVE is not wired.")
        if self.account is None:
            if len(accounts) != 1:
                raise LiveTradingNotAuthorizedError(f"several IBKR accounts {accounts}: set broker_options.account")
            self.account = accounts[0]
        elif self.account not in accounts:
            raise LiveTradingNotAuthorizedError(f"IBKR account {self.account} is not in this session ({accounts})")
        kind = classify_account(client.account_values(self.account))
        self.account_type = kind
        if kind != "cash" and not self.allow_margin_paper_account:
            raise LiveTradingNotAuthorizedError(
                f"IBKR paper account {self.account} is {kind}-type; this adapter trades cash accounts only. For an "
                "IBKR free-trial paper account (often margin-type) set broker_options.allow_margin_paper_account = "
                "true: buys are still planned from cash only.")
        self._verified = True
        self._audit("ibkr_session_verified", None, account=self.account, account_type=kind, port=self.port)

    def close(self) -> None:
        if self._client is not None and self._client.is_connected():
            self._client.disconnect()

    # ------------------------------------------------------------------ validation / request

    def build_order_request(self, order: Order) -> IBOrderRequest:
        cid = order.client_order_id
        instrument = order.instrument
        if instrument.market is not Market.US:
            raise OrderRejectedError(f"IBKR adapter trades U.S. instruments only; {instrument.symbol} is "
                                     f"{instrument.market.value}")
        quantity: object = order.quantity
        if isinstance(quantity, bool) or not isinstance(quantity, (int, Decimal)) or quantity <= 0:
            raise OrderRejectedError(f"Order {cid}: quantity must be positive (got {order.quantity!r})")
        fractional = not isinstance(quantity, int)
        if fractional and not (instrument.fractionable and is_valid_quantity(quantity, instrument)):
            raise OrderRejectedError(f"Order {cid}: fractional quantity {quantity} needs a fractionable instrument "
                                     "and a multiple of its qty_step")
        if order.order_type not in (OrderType.MARKET, OrderType.MOO):
            raise OrderRejectedError(f"Order {cid}: {order.order_type.value} is not supported (MARKET or MOO)")
        if order.limit_price is not None:
            raise OrderRejectedError(f"Order {cid}: {order.order_type.value} orders must not carry a limit_price")
        # IBKR rejects fractional quantities with OPG/MOC: a fractional MOO goes out as a DAY market order.
        tif = "OPG" if order.order_type is OrderType.MOO and not fractional else "DAY"
        return IBOrderRequest(symbol=ib_symbol(instrument.symbol), action=_ACTION[order.side],
                              quantity=Decimal(quantity), order_type="MKT", tif=tif, order_ref=cid,
                              account=self.account or "")

    @staticmethod
    def _broker_id(info: IBOrderInfo) -> str:
        return f"ibkr-perm-{info.perm_id}" if info.perm_id else f"ibkr-ref-{info.order_ref}"

    def _latest(self, client: IBClient, order_ref: str, *, strict: bool = False) -> IBOrderInfo | None:
        found = [o for o in client.find_orders(order_ref, strict=strict) if o.order_ref == order_ref]
        if not found:
            return None
        return max(found, key=lambda o: (o.perm_id, o.order_id))

    # ------------------------------------------------------------------ Broker protocol

    def submit(self, order: Order) -> str:
        cid = order.client_order_id
        try:
            ensure_order_mode(order, self.mode)
            self.build_order_request(order)
        except OrderRejectedError as exc:
            self._audit("ibkr_validation_error", cid, reason=str(exc))
            raise
        record = self.id_map.reserve(order)
        if record.broker_order_id:
            self._audit("ibkr_submit_idempotent", cid, broker_order_id=record.broker_order_id)
            return record.broker_order_id
        client = self._ensure_connected()
        request = self.build_order_request(order)
        if self.api_read_only:
            self._audit("ibkr_submit_blocked_read_only_api", cid)
            raise TransientBrokerError(f"IBKR order {cid} not sent: {READ_ONLY_API_HINT}")
        existing = self._latest(client, cid, strict=True)
        if existing is not None:
            broker_id = self._broker_id(existing)
            self.id_map.bind(cid, broker_id)
            self._audit("ibkr_recovered_by_order_ref", cid, broker_order_id=broker_id, ib_status=existing.status)
            return broker_id
        self._audit("ibkr_submit", cid, request=request.as_dict())
        try:
            info = client.place_order(request)
        except Exception as exc:
            self._audit("ibkr_submit_error", cid, error_type=type(exc).__name__, error=str(exc)[:500])
            if isinstance(exc, BrokerError):
                raise
            raise TransientBrokerError(f"IBKR place order {cid}: {exc}; will look it up by orderRef before "
                                       "any resend") from exc
        broker_id = self._broker_id(info)
        self.id_map.bind(cid, broker_id)
        errors = list(info.errors) + self._order_errors.pop(info.order_id, [])
        self._audit("ibkr_submit_ok", cid, broker_order_id=broker_id, ib_status=info.status, errors=errors)
        if map_ibkr_status(info.status) in (OrderStatus.REJECTED, OrderStatus.CANCELLED) and not info.filled:
            raise OrderRejectedError(f"IBKR rejected order {cid}: {info.status} {'; '.join(errors)}".strip())
        return broker_id

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        record = self.id_map.get(client_order_id)
        if record is None:
            raise UnknownOrderError(f"Unknown client_order_id {client_order_id}")
        client = self._ensure_connected()
        info = self._latest(client, client_order_id)
        if info is None:
            if record.broker_order_id is None:
                return OrderStatus.NEW
            filled = sum((e.shares for e in client.executions() if e.order_ref == client_order_id), Decimal(0))
            ordered = Decimal(self._stored_order(record).quantity)
            if filled >= ordered > 0:
                return OrderStatus.FILLED
            self._audit("ibkr_status_warning", client_order_id, broker_order_id=record.broker_order_id,
                        warning="order not visible in this session", filled=str(filled))
            return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.SUBMITTED
        if record.broker_order_id is None:
            self.id_map.bind(client_order_id, self._broker_id(info))
        return map_ibkr_status(info.status, info.filled)

    def cancel(self, client_order_id: str) -> None:
        if self.id_map.get(client_order_id) is None:
            raise UnknownOrderError(f"Unknown client_order_id {client_order_id}")
        client = self._ensure_connected()
        info = self._latest(client, client_order_id)
        if info is None:
            raise UnknownOrderError(f"IBKR has no order with orderRef {client_order_id}")
        status = map_ibkr_status(info.status, info.filled)
        if status is OrderStatus.CANCELLED:
            return
        if status in _TERMINAL_NOT_CANCELLABLE:
            raise OrderNotCancellableError(f"Order {client_order_id} is already {status.value}")
        self._audit("ibkr_cancel", client_order_id, broker_order_id=self._broker_id(info))
        try:
            client.cancel_order(client_order_id)
        except Exception as exc:
            self._audit("ibkr_cancel_error", client_order_id, error=str(exc)[:300])
            raise TransientBrokerError(f"IBKR cancel {client_order_id}: {exc}") from exc
        self._audit("ibkr_cancel_ok", client_order_id)

    @staticmethod
    def _stored_order(record: Any) -> Order:
        return order_from_dict(json.loads(record.order_json))

    def get_fills(self, since: datetime) -> list[Fill]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        client = self._ensure_connected()
        keyed: list[tuple[datetime, str, Fill]] = []
        for ex in client.executions():
            record = self.id_map.get(ex.order_ref) if ex.order_ref else None
            if record is None:
                if ex.exec_id not in self._reported_foreign:
                    self._reported_foreign.add(ex.exec_id)
                    self._audit("ibkr_foreign_execution", None, exec_id=ex.exec_id, symbol=ex.symbol,
                                order_ref=ex.order_ref)
                continue
            filled_at = ex.time if ex.time.tzinfo else ex.time.replace(tzinfo=UTC)
            if filled_at < since:
                continue
            side = _SIDE_FROM_EXEC.get(ex.side.upper())
            if side is None:
                raise BrokerError(f"IBKR execution {ex.exec_id}: unknown side {ex.side!r}")
            instrument = self._stored_order(record).instrument
            quantity = as_quantity(ex.shares)
            fees = (ex.commission if ex.commission is not None and ex.commission >= 0
                    else self.cost_model.fees(instrument, side, quantity, ex.price).total)
            broker_id = record.broker_order_id or (f"ibkr-perm-{ex.perm_id}" if ex.perm_id else "")
            keyed.append((filled_at, ex.exec_id, Fill(record.client_order_id, broker_id, instrument, side, quantity,
                                                      ex.price, fees, filled_at)))
        keyed.sort(key=lambda item: (item[0], item[2].client_order_id, item[1]))
        return [fill for _, _, fill in keyed]

    # ------------------------------------------------------------------ account

    def _usd_cash(self, values: list[IBAccountValue]) -> Decimal:
        base = _base_currency(values)
        usd = _value(values, "CashBalance", "USD")
        if base == "USD":
            return usd if usd is not None else (_value(values, "TotalCashValue") or Decimal(0))
        if self.fx_mode == "usd_cash_only":
            return usd or Decimal(0)
        total_base = _value(values, "CashBalance", "BASE")
        if total_base is None:
            total_base = _value(values, "TotalCashValue", base) or _value(values, "TotalCashValue") or Decimal(0)
        quote = self._fx_quote(base, _value(values, "ExchangeRate", "USD"))
        return (total_base / quote.rate).quantize(Decimal("0.01"))

    def _fx_quote(self, base: str, ibkr_rate: Decimal | None) -> FxQuote:
        try:
            quote = self.fx_provider.usd_rate(base, ibkr_rate=ibkr_rate if ibkr_rate and ibkr_rate > 0 else None)
        except BrokerError as exc:
            self._audit("ibkr_fx_unavailable", None, base_currency=base, error=str(exc)[:500])
            raise BrokerError(f"IBKR: cannot convert {base} cash to USD (fx_mode=convert_base): {exc}") from exc
        self.last_fx = quote
        key = (quote.source, quote.as_of.isoformat(), str(quote.rate))
        if key != self._audited_fx:
            self._audited_fx = key
            self._audit("ibkr_fx_rate", None, **quote.provenance())
        return quote

    def get_account(self) -> AccountSnapshot:
        client = self._ensure_connected()
        account = str(self.account)
        values = client.account_values(account)
        cash = self._usd_cash(values)
        positions: list[Position] = []
        equity = cash
        for item in client.positions(account):
            if item.sec_type.upper() != "STK" or item.currency.upper() != "USD" or item.quantity == 0:
                continue
            instrument = Instrument(item.symbol.replace(" ", "."), Market.US, item.exchange or "SMART", "USD")
            quantity = as_quantity(item.quantity)
            positions.append(Position(instrument, quantity, item.avg_cost))
            equity += item.market_value if item.market_value is not None else item.avg_cost * item.quantity
        positions.sort(key=lambda p: p.instrument.symbol)
        return AccountSnapshot(account_id=account, mode=self.mode, currency="USD", cash=cash,
                               positions=tuple(positions), equity=equity, as_of=self._clock())

    def check(self) -> dict[str, Any]:
        """Read-only check: gateway reachable, paper account, account type, currencies, US stock permission."""
        out: dict[str, Any] = {"broker": "ibkr_paper", "host": self.host, "port": self.port,
                               "gateway_listening": _gateway_listening(self.host, self.port)}
        client = self._ensure_connected()
        values = client.account_values(str(self.account))
        base = _base_currency(values)
        out.update(account=self.account, account_type=self.account_type, base_currency=base,
                   fx_mode=self.fx_mode,
                   cash_by_currency={v.currency: v.value for v in values if v.tag == "CashBalance"},
                   total_cash_value={v.currency: v.value for v in values if v.tag == "TotalCashValue"},
                   usd_cash_reported=str(self._usd_cash(values)))
        if self.last_fx is not None and base != "USD" and self.fx_mode == "convert_base":
            q = self.last_fx
            out["fx_rate"] = f"{q.rate} {base}/USD from {q.source} dated {q.as_of} ({q.url})"
        out["positions"] = len(client.positions(str(self.account)))
        orders = client.find_orders("__broker_check__")
        out["order_reads"] = "ok" if not orders else f"ok ({len(orders)} unexpected match)"
        out["executions_today"] = len(client.executions())
        notes = list(getattr(client, "read_notes", []) or [])
        if notes:
            out["order_reads"] = ("session cache used: " + "; ".join(sorted(set(notes)))
                                  + " - fine for an empty account")
        qualified = client.qualify_stock("SPY")
        out["us_stock_contract_ok"] = (qualified if qualified is not None
                                       else "unknown (contract lookup timed out; see data_farms)")
        out["api_mode"] = (f"READ-ONLY - {READ_ONLY_API_HINT}. Reads work." if self.api_read_only
                           else "read-write (no Read-Only API rejection seen)")
        out["data_farms"] = self._data_farm_summary()
        return out

    def _data_farm_summary(self) -> str:
        if not self.data_farms:
            return "no farm status reported"
        broken = sorted(f"{name} ({kind})" for name, (kind, state) in self.data_farms.items() if state == "broken")
        if not broken:
            return "ok: " + ", ".join(sorted(f"{n} {s}" for n, (_, s) in self.data_farms.items()))
        return ("DEGRADED - broken: " + ", ".join(broken) + ". Account, cash, position and order reads do not use "
                "data farms; quotes and contract lookups may be slow or fail. Usually this network blocks IB "
                "Gateway's outbound connections to IBKR's data servers; try another network/VPN and watch the "
                "Gateway status bar")


# ---------------------------------------------------------------------------- ib_async implementation

class IbAsyncClient:
    """:class:`IBClient` over ``ib_async`` (``pip install -e ".[ibkr]"``). Not exercised by unit tests."""

    def __init__(self, *, read_timeout: float = 8.0) -> None:
        try:
            import ib_async
        except ImportError as exc:  # pragma: no cover - depends on the optional extra
            raise BrokerError('ib_async is not installed: pip install -c requirements.lock -e ".[ibkr]"') from exc
        self._mod = ib_async
        self.ib = ib_async.IB()
        # ib_async's blocking calls wait forever by default (RequestTimeout=0); bound every request.
        self.read_timeout = read_timeout
        self.ib.RequestTimeout = read_timeout
        self.read_notes: list[str] = []
        self.api_read_only = False
        self._handler: Callable[[int, int, str], None] | None = None
        self.ib.errorEvent += self._on_error

    def _on_error(self, req_id: int, code: int, message: str, *_: Any) -> None:  # pragma: no cover
        if is_read_only_api_message(int(code), str(message)):
            self.api_read_only = True
        if self._handler is not None:
            self._handler(int(req_id or 0), int(code), str(message))

    def set_error_handler(self, handler: Callable[[int, int, str], None]) -> None:
        self._handler = handler

    def connect(self, host: str, port: int, client_id: int, timeout: float) -> None:  # pragma: no cover
        # readonly=True skips ib_async's unbounded startup open/completed-order sync (rejected with warning 321 when
        # the Gateway's 'Read-Only API' is ticked); this client reads orders itself, bounded. It does not stop
        # order placement. connectAsync bounds the handshake and each startup step with ``timeout`` (up to 3
        # steps), so lift RequestTimeout meanwhile: otherwise it cuts connect() short with a bare TimeoutError.
        self.api_read_only = False
        self.read_notes.clear()
        self.ib.RequestTimeout = 3 * timeout + 5
        try:
            self.ib.connect(host, port, clientId=client_id, timeout=timeout, readonly=True)
        finally:
            self.ib.RequestTimeout = self.read_timeout

    def disconnect(self) -> None:  # pragma: no cover
        self.ib.disconnect()

    def is_connected(self) -> bool:  # pragma: no cover
        return bool(self.ib.isConnected())

    def managed_accounts(self) -> list[str]:  # pragma: no cover
        return list(self.ib.managedAccounts())

    def account_values(self, account: str) -> list[IBAccountValue]:  # pragma: no cover
        summary = self._bounded("account-summary read", lambda: self.ib.accountSummary(account), strict=False)
        rows = list(summary or []) + list(self.ib.accountValues(account))
        return [IBAccountValue(r.tag, str(r.value), r.currency or "") for r in rows]

    def positions(self, account: str) -> list[IBPosition]:  # pragma: no cover
        market_values = {p.contract.conId: p.marketValue for p in self.ib.portfolio(account)}
        out = []
        for p in self.ib.positions(account):
            c = p.contract
            mv = market_values.get(c.conId)
            out.append(IBPosition(c.symbol, c.secType, c.currency, c.primaryExchange or c.exchange,
                                  Decimal(str(p.position)), Decimal(str(p.avgCost)),
                                  Decimal(str(mv)) if mv is not None else None))
        return out

    @staticmethod
    def _info(trade: Any) -> IBOrderInfo:  # pragma: no cover
        status = trade.orderStatus
        errors = tuple(f"{e.errorCode}: {e.message}" for e in trade.log if getattr(e, "errorCode", 0))
        return IBOrderInfo(order_ref=trade.order.orderRef or "", order_id=int(trade.order.orderId),
                           perm_id=int(trade.order.permId or status.permId or 0), status=status.status,
                           filled=Decimal(str(status.filled or 0)), remaining=Decimal(str(status.remaining or 0)),
                           symbol=trade.contract.symbol, action=trade.order.action,
                           quantity=Decimal(str(trade.order.totalQuantity)), errors=errors)

    def _bounded(self, what: str, call: Callable[[], Any], *, strict: bool) -> list[Any] | None:
        """``call()`` under ``RequestTimeout``; on timeout: raise if ``strict`` else note it and return None."""
        try:
            return list(call())
        except TimeoutError as exc:  # asyncio.TimeoutError is TimeoutError on Python >= 3.11
            message = f"{what} timed out after {self.read_timeout:g}s"
            if self.api_read_only:
                message = f"{what} rejected (Gateway API is in Read-Only mode)"
            if strict:
                raise TransientBrokerError(f"IBKR {message}; cannot confirm whether this order already exists, "
                                           "so it is not sent") from exc
            self.read_notes.append(message)
            return None

    def _trades(self, *, strict: bool = False) -> list[Any]:
        # Live refresh of open + completed orders; on timeout fall back to ib.trades(), the session cache kept
        # current by order events.
        trades = list(self.ib.trades())
        trades += self._bounded("open-orders read", self.ib.reqAllOpenOrders, strict=strict) or []
        if self.api_read_only:
            # The Gateway rejects completed-order requests in Read-Only API mode; don't wait for the timeout again.
            if strict:
                raise TransientBrokerError(f"IBKR completed-orders read unavailable; {READ_ONLY_API_HINT}")
            self.read_notes.append("completed-orders read skipped (Gateway API is in Read-Only mode)")
        else:
            trades += self._bounded("completed-orders read", lambda: self.ib.reqCompletedOrders(apiOnly=False),
                                    strict=strict) or []
        seen: dict[tuple[int, int, str], Any] = {}
        for trade in trades:
            key = (int(trade.order.permId or 0), int(trade.order.orderId), trade.order.orderRef or "")
            seen[key] = trade
        return list(seen.values())

    def find_orders(self, order_ref: str, *, strict: bool = False) -> list[IBOrderInfo]:
        return [self._info(t) for t in self._trades(strict=strict) if (t.order.orderRef or "") == order_ref]

    def place_order(self, request: IBOrderRequest) -> IBOrderInfo:  # pragma: no cover
        stock = self._mod.Stock(request.symbol, "SMART", "USD")
        qualified = self._bounded("contract lookup", lambda: self.ib.qualifyContracts(stock), strict=False)
        if qualified is None:
            raise TransientBrokerError(f"IBKR contract lookup for {request.symbol} timed out (sec-def data farm "
                                       "down?); order not sent")
        # ib_async returns one slot per input; an unknown/ambiguous contract leaves ``None`` in its slot.
        if not qualified or qualified[0] is None:
            raise OrderRejectedError(f"IBKR: cannot qualify U.S. stock {request.symbol} (unknown or ambiguous)")
        contract = qualified[0]
        order = self._mod.Order(action=request.action, totalQuantity=float(request.quantity),
                                orderType=request.order_type, tif=request.tif, orderRef=request.order_ref,
                                account=request.account, outsideRth=request.outside_rth, transmit=True)
        trade = self.ib.placeOrder(contract, order)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and trade.orderStatus.status in ("", "PendingSubmit", "ApiPending"):
            self.ib.sleep(0.2)
        while time.monotonic() < deadline and not (trade.order.permId or trade.orderStatus.permId):
            self.ib.sleep(0.2)
        return self._info(trade)

    def cancel_order(self, order_ref: str) -> None:  # pragma: no cover
        for trade in self._trades():
            if (trade.order.orderRef or "") == order_ref and not trade.isDone():
                self.ib.cancelOrder(trade.order)

    def executions(self) -> list[IBExecution]:
        fills = self._bounded("executions read", self.ib.reqExecutions, strict=False)
        if fills is None:
            fills = list(self.ib.fills())
        out = []
        for f in fills:
            ex = f.execution
            commission = f.commissionReport.commission if f.commissionReport and f.commissionReport.execId else None
            out.append(IBExecution(ex.execId, ex.orderRef or "", int(ex.permId or 0), f.contract.symbol, ex.side,
                                   Decimal(str(ex.shares)), Decimal(str(ex.price)), ex.time,
                                   Decimal(str(commission)) if commission is not None else None))
        return out

    def qualify_stock(self, symbol: str) -> bool | None:  # pragma: no cover
        stock = self._mod.Stock(ib_symbol(symbol), "SMART", "USD")
        qualified = self._bounded("contract lookup", lambda: self.ib.qualifyContracts(stock), strict=False)
        if qualified is None:
            return None
        return bool(qualified and qualified[0] is not None)


__all__ = [
    "DEFAULT_HOST", "FX_MODES", "IBAccountValue", "IBClient", "IBExecution", "IBKRBroker", "IBOrderInfo",
    "IBOrderRequest", "IBPosition", "IbAsyncClient", "LIVE_PORT", "LIVE_PORTS", "PAPER_PORT", "TWS_LIVE_PORT",
    "TWS_PAPER_PORT", "classify_account", "ib_symbol", "map_ibkr_status",
]
