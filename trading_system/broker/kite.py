"""Zerodha Kite Connect v3 broker adapter (Indian cash equity, delivery/CNC).

Daily login flow
----------------
Kite access tokens expire every day (around 06:00 IST), so a fresh token is needed each session:

1. Open :func:`login_url` (``https://kite.zerodha.com/connect/login?v=3&api_key=...``) in a
   browser and log in; Zerodha redirects to the app's registered URL with ``request_token=...``.
2. Call :func:`exchange_request_token` with that request token. It POSTs ``/session/token`` with
   ``checksum = sha256(api_key + request_token + api_secret)`` and returns the access token.
   The API secret is read from ``KITE_API_SECRET`` (environment, then OS keyring) when omitted.
3. Export the token as ``KITE_ACCESS_TOKEN`` or store it in the OS keyring (service
   ``trading_system``). This module never writes tokens to disk, logs or the audit trail.

Modes and dry-run semantics
---------------------------
Zerodha offers no official sandbox, so ``SANDBOX`` (the default) and ``PAPER`` both mean
*dry-run*: every order is validated and turned into the exact Kite request payload, which is
written to the audit log as ``kite_dry_run_submit``; a deterministic synthetic id
(``dryrun-<16 hex>``) is returned and **no write request ever reaches the transport**. Read-only
calls (``get_account``) may still hit the API in dry-run when credentials are present and
``allow_reads_in_dry_run`` is true. ``LIVE`` requires ``allow_live=True`` *and*
``TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`` (see :mod:`trading_system.broker.safety`); otherwise
construction raises :class:`LiveTradingNotAuthorizedError`.

Tagging and idempotency
-----------------------
Kite has no client order id. Every order carries a Kite ``tag`` (max 20 alphanumeric chars):
up to 12 alphanumerics of ``order.tag`` (or ``strategy_id``) followed by 8 hex chars of
``sha256(client_order_id)``. The tag identifies the originating strategy (SEBI algo-order
tagging) and lets crash recovery locate an order that was sent but never recorded locally: a
``client_order_id`` that is reserved in the :class:`OrderIdMap` but unbound is looked up by tag in
``GET /orders`` before any new POST, so OMS retries with the same ``client_order_id`` cannot
create duplicates. ``GET /orders`` only covers the current trading day.

Order type mapping
------------------
``MARKET`` -> variety ``regular``/``MARKET``; ``LIMIT`` -> ``regular``/``LIMIT`` with ``price``;
``MOO`` -> variety ``amo``/``MARKET``. An after-market order is queued by Zerodha and sent to the
exchange for the next session's pre-open/open, which approximates market-on-open; it is not an
exchange-native MOO, and Kite rejects AMOs placed during market hours.

Fees on fills are *estimates* from :class:`IndiaCostModel`; Zerodha contract notes are
authoritative.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Final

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

from .audit import AuditLog
from .costs import IndiaCostModel
from .credentials import get_secret
from .errors import (
    BrokerHttpError,
    CredentialError,
    OrderNotCancellableError,
    OrderRejectedError,
    UnknownOrderError,
)
from .http import RETRYABLE_STATUS, HttpRequest, HttpResponse, HttpTransport, UrllibTransport, raise_for_status
from .idmap import OrderIdMap, OrderIdRecord
from .ratelimit import RateLimiter
from .rounding import floor_to_lot, is_on_tick
from .safety import ensure_order_mode, resolve_mode
from .serialization import order_from_dict

__all__ = [
    "DEFAULT_BASE_URL", "KITE_LOGIN_URL", "KNOWN_KITE_STATUSES", "KiteBroker", "exchange_request_token",
    "kite_tag", "login_url", "map_kite_status", "parse_kite_timestamp", "synthetic_order_id",
]

DEFAULT_BASE_URL: Final = "https://api.kite.trade"
KITE_LOGIN_URL: Final = "https://kite.zerodha.com/connect/login"
KITE_VERSION: Final = "3"
SUPPORTED_EXCHANGES: Final = frozenset({"NSE", "BSE"})
TAG_MAX_LEN: Final = 20
TAG_PREFIX_LEN: Final = 12
TAG_HASH_LEN: Final = 8

ENV_API_KEY: Final = "KITE_API_KEY"
ENV_ACCESS_TOKEN: Final = "KITE_ACCESS_TOKEN"  # noqa: S105 - env var name, not a secret
ENV_API_SECRET: Final = "KITE_API_SECRET"  # noqa: S105 - env var name, not a secret
ENV_USER_ID: Final = "KITE_USER_ID"

_TERMINAL_STATUSES: Final = frozenset({"COMPLETE", "CANCELLED", "REJECTED"})
_IN_FLIGHT_STATUSES: Final = frozenset({
    "OPEN", "OPEN PENDING", "VALIDATION PENDING", "PUT ORDER REQ RECEIVED", "AMO REQ RECEIVED",
    "MODIFY PENDING", "MODIFY VALIDATION PENDING", "MODIFIED", "CANCEL PENDING", "TRIGGER PENDING",
})
KNOWN_KITE_STATUSES: Final = _TERMINAL_STATUSES | _IN_FLIGHT_STATUSES
# Kite error types that mean the order itself was refused (as opposed to auth/network problems).
_REJECTION_ERROR_TYPES: Final = frozenset({
    "OrderException", "InputException", "MarginException", "HoldingException",
})
_KITE_TIMESTAMP_FORMAT: Final = "%Y-%m-%d %H:%M:%S"


# Fixed UTC+05:30: India observes no DST, and zoneinfo needs tzdata, which Windows lacks.
IST: Final = timezone(timedelta(hours=5, minutes=30))


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def kite_tag(order: Order) -> str:
    """Kite order tag: <=12 alphanumerics of tag/strategy + 8 hex of sha256(client_order_id)."""
    source = order.tag or order.strategy_id
    prefix = "".join(ch for ch in source if ch.isascii() and ch.isalnum())[:TAG_PREFIX_LEN]
    tag = prefix + _sha256_hex(order.client_order_id)[:TAG_HASH_LEN]
    if len(tag) > TAG_MAX_LEN or not tag.isalnum():
        raise RuntimeError(f"generated Kite tag {tag!r} violates the {TAG_MAX_LEN}-alphanumeric limit")
    return tag


def synthetic_order_id(client_order_id: str) -> str:
    """Deterministic broker id used for dry-run orders."""
    return f"dryrun-{_sha256_hex(client_order_id)[:16]}"


def map_kite_status(status: str, filled_quantity: int) -> OrderStatus:
    """Translate a Kite order status string into :class:`OrderStatus`.

    Unknown statuses map to ``SUBMITTED`` (the order is treated as still in flight).
    """
    normalized = status.strip().upper()
    if normalized == "COMPLETE":
        return OrderStatus.FILLED
    if normalized == "CANCELLED":
        return OrderStatus.CANCELLED
    if normalized == "REJECTED":
        return OrderStatus.REJECTED
    if normalized in {"OPEN", "TRIGGER PENDING"} and filled_quantity > 0:
        return OrderStatus.PARTIALLY_FILLED
    return OrderStatus.SUBMITTED


def login_url(api_key: str) -> str:
    """URL the user opens once per day to obtain a ``request_token``."""
    return f"{KITE_LOGIN_URL}?{urllib.parse.urlencode({'v': KITE_VERSION, 'api_key': api_key})}"


def exchange_request_token(
    request_token: str,
    *,
    api_key: str | None = None,
    api_secret: str | None = None,
    transport: HttpTransport | None = None,
    env: Mapping[str, str] | None = None,
    use_keyring: bool = True,
    base_url: str = DEFAULT_BASE_URL,
) -> str:
    """Exchange a login ``request_token`` for the day's access token (returned, never persisted)."""
    if not request_token:
        raise ValueError("request_token must be non-empty")
    key = api_key or get_secret(ENV_API_KEY, env=env, use_keyring=use_keyring)
    secret = api_secret or get_secret(ENV_API_SECRET, env=env, use_keyring=use_keyring)
    if key is None or secret is None:
        raise RuntimeError("Kite API key/secret could not be resolved")
    checksum = _sha256_hex(key + request_token + secret)
    request = HttpRequest(
        "POST", f"{base_url.rstrip('/')}/session/token", headers={"X-Kite-Version": KITE_VERSION},
        form={"api_key": key, "request_token": request_token, "checksum": checksum},
    )
    response = (transport or UrllibTransport()).send(request)
    raise_for_status(response, "Kite session token exchange")
    data = _data(response, "Kite session token exchange")
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise CredentialError("Kite session token exchange did not return an access token.")
    return token


def _decimal(value: Any, default: str = "0") -> Decimal:
    return Decimal(default) if value is None else Decimal(str(value))


def _int(value: Any) -> int:
    return 0 if value is None else int(Decimal(str(value)))


def _kite_error(body: Any) -> tuple[str, str] | None:
    if isinstance(body, dict) and body.get("status") == "error":
        return str(body.get("error_type") or "KiteError"), str(body.get("message") or "unknown error")
    return None


def _data(response: HttpResponse, context: str) -> Any:
    body = response.body
    if not isinstance(body, dict) or "data" not in body:
        raise BrokerHttpError(response.status, f"{context}: unexpected response shape")
    return body["data"]


def _as_dict(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BrokerHttpError(200, f"{context}: expected an object, got {type(value).__name__}")
    return value


def _as_list(value: Any, context: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise BrokerHttpError(200, f"{context}: expected a list of objects")
    return value


def parse_kite_timestamp(value: str) -> datetime:
    """Parse Kite's naive ``YYYY-MM-DD HH:MM:SS`` (IST) into an aware datetime."""
    return datetime.strptime(value, _KITE_TIMESTAMP_FORMAT).replace(tzinfo=IST)


@dataclass(frozen=True)
class KiteOrderRequest:
    """Exact Kite placement request derived from an :class:`Order` (contains no secrets)."""

    variety: str
    params: dict[str, str]

    @property
    def path(self) -> str:
        return f"/orders/{self.variety}"


@dataclass(frozen=True)
class _Holding:
    exchange: str
    isin: str | None
    quantity: int
    avg_cost: Decimal
    last_price: Decimal


def _variety(order_type: OrderType) -> str:
    return "amo" if order_type is OrderType.MOO else "regular"


class KiteBroker:
    """Kite Connect adapter implementing the :class:`~trading_system.core.interfaces.Broker` protocol."""

    def __init__(
        self,
        *,
        mode: TradingMode = TradingMode.SANDBOX,
        allow_live: bool = False,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        id_map: OrderIdMap | None = None,
        audit: AuditLog | None = None,
        rate_limiter: RateLimiter | None = None,
        cost_model: IndiaCostModel | None = None,
        algo_id: str | None = None,
        product: str = "CNC",
        base_url: str = DEFAULT_BASE_URL,
        clock: Callable[[], datetime] = _utcnow,
        allow_reads_in_dry_run: bool = True,
        use_keyring: bool = True,
    ) -> None:
        self.mode: TradingMode = resolve_mode_for_kite(mode, allow_live=allow_live, env=env)
        self.dry_run = self.mode is not TradingMode.LIVE
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._api_key = get_secret(ENV_API_KEY, env=self._env, use_keyring=use_keyring,
                                   required=not self.dry_run)
        self._access_token = get_secret(ENV_ACCESS_TOKEN, env=self._env, use_keyring=use_keyring,
                                        required=not self.dry_run)
        self.transport: HttpTransport = transport if transport is not None else UrllibTransport()
        if id_map is None and not self.dry_run:
            raise ValueError("LIVE KiteBroker requires a file-backed OrderIdMap (id_map=...) so "
                             "client_order_id idempotency survives restarts")
        self.id_map = id_map if id_map is not None else OrderIdMap()
        self.audit = audit
        self.rate_limiter = rate_limiter if rate_limiter is not None else RateLimiter()
        self.cost_model = cost_model if cost_model is not None else IndiaCostModel()
        self.algo_id = algo_id
        self.product = product
        self.base_url = base_url.rstrip("/")
        self.allow_reads_in_dry_run = allow_reads_in_dry_run
        self._clock = clock
        self._dry_run_cancelled: set[str] = set()
        self._reported_foreign_trades: set[str] = set()

    def __repr__(self) -> str:
        def state(value: str | None) -> str:
            return "<set>" if value else "<unset>"

        return (f"KiteBroker(mode={self.mode.value}, dry_run={self.dry_run}, base_url={self.base_url!r}, "
                f"product={self.product!r}, algo_id={self.algo_id!r}, api_key={state(self._api_key)}, "
                f"access_token={state(self._access_token)})")

    # ------------------------------------------------------------------ helpers

    @property
    def has_credentials(self) -> bool:
        return bool(self._api_key and self._access_token)

    def _audit(self, event: str, client_order_id: str | None = None, **payload: Any) -> None:
        if self.audit is None:
            return
        payload.setdefault("mode", self.mode.value)
        if self.algo_id is not None:
            payload.setdefault("algo_id", self.algo_id)
        self.audit.append(event, client_order_id=client_order_id, **payload)

    def _headers(self) -> dict[str, str]:
        if not self.has_credentials:
            raise CredentialError(
                f"Kite credentials {ENV_API_KEY} and {ENV_ACCESS_TOKEN} are required for API calls.")
        return {"X-Kite-Version": KITE_VERSION,
                "Authorization": f"token {self._api_key}:{self._access_token}"}

    def _call(self, method: str, path: str, *, context: str, form: dict[str, str] | None = None,
              order_write: bool = False) -> Any:
        """Send one authenticated request (rate limited) and return the ``data`` field."""
        request = HttpRequest(method, f"{self.base_url}{path}", headers=self._headers(), form=form)
        self.rate_limiter.acquire()
        response = self.transport.send(request)
        error = _kite_error(response.body)
        if (error is not None and order_write and response.status not in RETRYABLE_STATUS
                and (response.status < 400 or error[0] in _REJECTION_ERROR_TYPES)):
            raise OrderRejectedError(f"{context}: {error[0]}: {error[1]}")
        raise_for_status(response, context)
        if error is not None:
            raise BrokerHttpError(response.status, f"{context}: {error[0]}: {error[1]}")
        return _data(response, context)

    def _require_reads(self) -> None:
        if self.dry_run and not self.allow_reads_in_dry_run:
            raise CredentialError("Kite API reads are disabled in dry-run (allow_reads_in_dry_run=False).")
        if not self.has_credentials:
            raise CredentialError(
                f"Kite credentials {ENV_API_KEY} and {ENV_ACCESS_TOKEN} are required for API reads.")

    def _record(self, client_order_id: str) -> OrderIdRecord:
        record = self.id_map.get(client_order_id)
        if record is None:
            raise UnknownOrderError(f"Unknown client_order_id {client_order_id}")
        return record

    @staticmethod
    def _stored_order(record: OrderIdRecord) -> Order:
        return order_from_dict(json.loads(record.order_json))

    def _reject(self, order: Order, reason: str) -> OrderRejectedError:
        self._audit("kite_validation_error", order.client_order_id, reason=reason)
        return OrderRejectedError(f"Order {order.client_order_id} rejected: {reason}")

    def build_order_request(self, order: Order) -> KiteOrderRequest:
        """Validate ``order`` and return the exact Kite placement request."""
        instrument = order.instrument
        exchange = instrument.exchange.upper()
        if instrument.market is not Market.IN:
            raise self._reject(order, f"Kite only trades Indian instruments, got {instrument.market.value}")
        if exchange not in SUPPORTED_EXCHANGES:
            raise self._reject(order, f"unsupported exchange {instrument.exchange!r}")
        if not instrument.symbol:
            raise self._reject(order, "empty trading symbol")
        if order.quantity <= 0:
            raise self._reject(order, "quantity must be positive")
        if not isinstance(order.quantity, int) or instrument.fractionable:
            raise self._reject(order, f"fractional quantity {order.quantity}: NSE equities trade in whole shares")
        if floor_to_lot(order.quantity, instrument.lot_size) != order.quantity:
            raise self._reject(order, f"quantity {order.quantity} is not a multiple of lot size "
                                      f"{instrument.lot_size}")
        if order.order_type is OrderType.LIMIT:
            if order.limit_price is None or order.limit_price <= 0:
                raise self._reject(order, "LIMIT order requires a positive limit_price")
            if not is_on_tick(order.limit_price, instrument.tick_size):
                raise self._reject(order, f"limit_price {order.limit_price} is not on tick "
                                          f"{instrument.tick_size}")
        elif order.limit_price is not None:
            raise self._reject(order, f"{order.order_type.value} order must not carry a limit_price")
        params = {
            "tradingsymbol": instrument.symbol,
            "exchange": exchange,
            "transaction_type": order.side.value,
            "order_type": "LIMIT" if order.order_type is OrderType.LIMIT else "MARKET",
            "quantity": str(order.quantity),
            "product": self.product,
            "validity": "DAY",
            "tag": kite_tag(order),
        }
        if order.limit_price is not None:
            params["price"] = format(order.limit_price, "f")
        return KiteOrderRequest(_variety(order.order_type), params)

    def _find_by_tag(self, tag: str) -> str | None:
        orders = _as_list(self._call("GET", "/orders", context="Kite order book"), "Kite order book")
        for entry in orders:
            if entry.get("tag") == tag and entry.get("order_id"):
                return str(entry["order_id"])
        return None

    def _recover_unbound(self, record: OrderIdRecord) -> str | None:
        """Find (and bind) the broker id of an order that may have been sent before a crash."""
        tag = kite_tag(self._stored_order(record))
        broker_id = self._find_by_tag(tag)
        if broker_id is not None:
            self.id_map.bind(record.client_order_id, broker_id)
            self._audit("kite_recovered_by_tag", record.client_order_id, broker_order_id=broker_id, tag=tag)
        return broker_id

    # ------------------------------------------------------------------ Broker protocol

    def submit(self, order: Order) -> str:
        try:
            ensure_order_mode(order, self.mode)
        except OrderRejectedError as exc:
            self._audit("kite_validation_error", order.client_order_id, reason=str(exc))
            raise
        request = self.build_order_request(order)
        record = self.id_map.reserve(order, dry_run=self.dry_run)
        if record.broker_order_id is not None:
            self._audit("kite_submit_idempotent", order.client_order_id,
                        broker_order_id=record.broker_order_id)
            return record.broker_order_id

        if self.dry_run:
            broker_id = synthetic_order_id(order.client_order_id)
            self._audit("kite_dry_run_submit", order.client_order_id, variety=request.variety,
                        path=request.path, params=request.params, broker_order_id=broker_id)
            self.id_map.bind(order.client_order_id, broker_id)
            return broker_id

        # Kite has no server-side client id: always check today's order book for this order's tag
        # before POSTing, so a retry after a timeout or a process restart can never duplicate.
        recovered = self._recover_unbound(record)
        if recovered is not None:
            return recovered

        self._audit("kite_submit", order.client_order_id, variety=request.variety, path=request.path,
                    params=request.params)
        try:
            data = self._call("POST", request.path, context="Kite place order", form=request.params,
                              order_write=True)
            broker_id = str(_as_dict(data, "Kite place order")["order_id"])
        except Exception as exc:
            self._audit("kite_submit_error", order.client_order_id, error_type=type(exc).__name__,
                        error=str(exc))
            raise
        self.id_map.bind(order.client_order_id, broker_id)
        self._audit("kite_submit_ok", order.client_order_id, broker_order_id=broker_id,
                    tag=request.params["tag"])
        return broker_id

    def cancel(self, client_order_id: str) -> None:
        record = self._record(client_order_id)
        if self.dry_run:
            self._dry_run_cancelled.add(client_order_id)
            self._audit("kite_dry_run_cancel", client_order_id, broker_order_id=record.broker_order_id)
            return
        broker_id = record.broker_order_id or self._recover_unbound(record)
        if broker_id is None:
            raise UnknownOrderError(f"client_order_id {client_order_id} has no Kite order to cancel")
        status = self._live_status(client_order_id, broker_id)
        if status is OrderStatus.CANCELLED:
            return
        if status in {OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.EXPIRED}:
            raise OrderNotCancellableError(f"Order {client_order_id} is already {status.value}")
        variety = _variety(self._stored_order(record).order_type)
        self._audit("kite_cancel", client_order_id, broker_order_id=broker_id, variety=variety)
        try:
            self._call("DELETE", f"/orders/{variety}/{broker_id}", context="Kite cancel order",
                       order_write=True)
        except Exception as exc:
            self._audit("kite_cancel_error", client_order_id, broker_order_id=broker_id,
                        error_type=type(exc).__name__, error=str(exc))
            raise
        self._audit("kite_cancel_ok", client_order_id, broker_order_id=broker_id)

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        record = self._record(client_order_id)
        if self.dry_run:
            if client_order_id in self._dry_run_cancelled:
                return OrderStatus.CANCELLED
            return OrderStatus.SUBMITTED
        broker_id = record.broker_order_id or self._recover_unbound(record)
        if broker_id is None:
            # Reserved locally but never accepted by Kite (e.g. crash before the POST).
            return OrderStatus.NEW
        return self._live_status(client_order_id, broker_id)

    def _live_status(self, client_order_id: str, broker_id: str) -> OrderStatus:
        history = _as_list(self._call("GET", f"/orders/{broker_id}", context="Kite order history"),
                           "Kite order history")
        if not history:
            self._audit("kite_status_warning", client_order_id, broker_order_id=broker_id,
                        warning="empty order history")
            return OrderStatus.SUBMITTED
        latest = history[-1]
        raw_status = str(latest.get("status") or "")
        if raw_status.strip().upper() not in KNOWN_KITE_STATUSES:
            self._audit("kite_status_warning", client_order_id, broker_order_id=broker_id,
                        warning="unknown Kite status", kite_status=raw_status)
        return map_kite_status(raw_status, _int(latest.get("filled_quantity")))

    def get_fills(self, since: datetime) -> list[Fill]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        if self.dry_run:
            return []
        trades = _as_list(self._call("GET", "/trades", context="Kite trades"), "Kite trades")
        parsed = sorted(((parse_kite_timestamp(str(t["fill_timestamp"])), str(t["trade_id"]), t)
                         for t in trades), key=lambda item: (item[0], item[1]))
        fills: list[Fill] = []
        sold_today: set[tuple[str, str]] = set()
        for filled_at, trade_id, trade in parsed:
            broker_id = str(trade["order_id"])
            side = Side(str(trade["transaction_type"]).upper())
            symbol = str(trade["tradingsymbol"])
            first_sell_today = False
            if side is Side.SELL:
                day_key = (symbol, filled_at.astimezone(IST).date().isoformat())
                first_sell_today = day_key not in sold_today
                sold_today.add(day_key)
            record = self.id_map.by_broker_id(broker_id)
            if record is None:
                if trade_id not in self._reported_foreign_trades:
                    self._reported_foreign_trades.add(trade_id)
                    self._audit("kite_foreign_trade", None, broker_order_id=broker_id, trade_id=trade_id,
                                tradingsymbol=symbol, exchange=trade.get("exchange"))
                continue
            if filled_at < since:
                continue
            instrument = self._stored_order(record).instrument
            quantity = _int(trade["quantity"])
            price = _decimal(trade["average_price"])
            fees = self.cost_model.fees(instrument, side, quantity, price,
                                        first_sell_today=first_sell_today).total
            fills.append(Fill(record.client_order_id, broker_id, instrument, side, quantity, price, fees,
                              filled_at))
        return fills

    def get_account(self) -> AccountSnapshot:
        self._require_reads()
        margins = _as_dict(self._call("GET", "/user/margins/equity", context="Kite margins"),
                           "Kite margins")
        available = margins.get("available")
        live_balance = available.get("live_balance") if isinstance(available, dict) else None
        cash = _decimal(live_balance if live_balance is not None else margins.get("net"))

        holdings = _as_list(self._call("GET", "/portfolio/holdings", context="Kite holdings"),
                            "Kite holdings")
        positions_data = _as_dict(self._call("GET", "/portfolio/positions", context="Kite positions"),
                                  "Kite positions")
        net_positions = _as_list(positions_data.get("net", []), "Kite positions")

        merged: dict[str, _Holding] = {}
        for item in holdings:
            symbol = str(item["tradingsymbol"])
            merged[symbol] = _Holding(
                exchange=str(item.get("exchange") or "NSE"), isin=item.get("isin") or None,
                quantity=_int(item.get("quantity")) + _int(item.get("t1_quantity")),
                avg_cost=_decimal(item.get("average_price")), last_price=_decimal(item.get("last_price")))
        for item in net_positions:
            if str(item.get("product", "")).upper() != self.product.upper():
                continue
            quantity = _int(item.get("quantity"))
            if quantity == 0:
                continue
            symbol = str(item["tradingsymbol"])
            price = _decimal(item.get("average_price"))
            last = _decimal(item.get("last_price"))
            existing = merged.get(symbol)
            if existing is None:
                merged[symbol] = _Holding(str(item.get("exchange") or "NSE"), None, quantity, price, last)
                continue
            total = existing.quantity + quantity
            avg = existing.avg_cost
            if quantity > 0 and total > 0:
                avg = (existing.avg_cost * existing.quantity + price * quantity) / total
            merged[symbol] = _Holding(existing.exchange, existing.isin, total, avg,
                                      existing.last_price if existing.last_price else last)

        positions: list[Position] = []
        equity = cash
        for symbol in sorted(merged):
            h = merged[symbol]
            if h.quantity == 0:
                continue
            instrument = Instrument(symbol=symbol, market=Market.IN, exchange=h.exchange, currency="INR",
                                    isin=h.isin)
            positions.append(Position(instrument, h.quantity, h.avg_cost))
            equity += h.last_price * h.quantity
        return AccountSnapshot(account_id=self._env.get(ENV_USER_ID) or "kite", mode=self.mode,
                               currency="INR", cash=cash, positions=tuple(positions), equity=equity,
                               as_of=self._clock())


def resolve_mode_for_kite(mode: TradingMode, *, allow_live: bool,
                          env: Mapping[str, str] | None) -> TradingMode:
    """SANDBOX/PAPER are dry-run; LIVE needs both opt-ins; BACKTEST is rejected with ValueError."""
    return resolve_mode(mode, allow_live=allow_live, env=env,
                        supported=(TradingMode.SANDBOX, TradingMode.PAPER, TradingMode.LIVE))
