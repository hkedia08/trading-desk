"""DhanHQ v2 broker adapter: Indian cash equity/ETF delivery (CNC), SANDBOX and DRY-RUN only.

Endpoints (https://dhanhq.co/docs/v2)
------------------------------------
``POST /orders`` (place), ``GET /orders/{id}``, ``GET /orders/external/{correlationId}``, ``GET /orders``
(today's book), ``DELETE /orders/{id}``, ``GET /trades`` (today), ``GET /holdings``, ``GET /positions``,
``GET /fundlimit``. Headers ``access-token`` + ``client-id``; JSON bodies; errors are
``{"errorType", "errorCode": "DH-9xx", "errorMessage"}``.

Modes (LIVE is not wired)
-------------------------
* ``DhanEndpoint.SANDBOX`` (default): every call goes to the DhanHQ developer sandbox
  (``https://sandbox.dhan.co/v2``). Sandbox credentials (client id + 24 h token) come from DhanHQ; as of
  November 2026 that portal (Dhan Cloud) requires logging in with a KYC'd Dhan trading account (the earlier
  email-only DevPortal signup is gone). Without credentials the adapter still works in ``DRY_RUN``.
* ``DhanEndpoint.DRY_RUN``: orders are validated, mapped to the exact request payload and audited as
  ``dhan_dry_run_submit``; a deterministic synthetic id is returned and **no write request is sent**.
  Reads (account, holdings) still use ``base_url`` (the sandbox by default) when credentials exist.
* ``TradingMode.LIVE`` raises :class:`LiveTradingNotAuthorizedError` unconditionally, and a ``base_url`` on
  the production host ``api.dhan.co`` is refused: this build cannot reach a real-money Dhan account.

Orders
------
Whole shares only, product ``CNC``, validity ``DAY``, segment ``NSE_EQ``/``BSE_EQ``. ``MARKET`` -> regular
MARKET order; ``MOO`` -> MARKET with ``afterMarketOrder=true`` and ``amoTime`` (default ``OPEN``: released at
the 09:15 open; ``PRE_OPEN`` joins the pre-open call auction). LIMIT orders are not supported. The
``securityId`` comes from Dhan's official instrument list (:mod:`.dhan_instruments`).

Idempotency
-----------
Each order carries a deterministic ``correlationId`` (<=30 chars, ``[A-Za-z0-9_-]``): up to 8 alphanumerics
of the tag/strategy, ``-`` and 20 hex of ``sha256(client_order_id)``. The id is reserved in the
:class:`OrderIdMap` before any HTTP call, and before **every** POST the adapter asks Dhan for the order by
correlation id (``/orders/external``) and scans today's order book; if either lookup is ambiguous it raises
:class:`TransientBrokerError` instead of sending, so a retry after a timeout or a restart never duplicates.
Dhan's lookups only cover the current day, so the first send attempt is persisted in the id map: an order
attempted on an earlier IST day that Dhan no longer shows raises :class:`AmbiguousOrderStateError` (never
resent; the OMS keeps it unresolved for manual reconciliation) instead of being reported absent.

Rate limits
-----------
Order writes: 8/s, 200/min, 900/h, 6500/day (Dhan: 10/s, 250/min, 1000/h, 7000/day; SEBI retail-algo
threshold 10 orders/s). Reads: 8/s (Dhan non-trading APIs allow 20/s). Per process.

Error mapping
-------------
``DH-901``/``DH-902`` -> :class:`CredentialError` (token expired/invalid: tokens last 24 h);
``DH-904``/``DH-908``/``DH-909``, HTTP 408/425/429/5xx and network errors -> :class:`TransientBrokerError`;
``DH-903``/``DH-905``/``DH-906`` on an order write -> :class:`OrderRejectedError`; anything else ->
:class:`BrokerHttpError`.

Fees on fills are estimates (:class:`IndiaCostModel`); Dhan contract notes are authoritative. Holdings carry
no last price, so ``AccountSnapshot.equity`` marks positions at average cost.
"""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Final

from trading_system import secrets as ts_secrets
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
from .credentials import redact
from .dhan_instruments import SEGMENTS, DhanInstrumentMaster
from .errors import (
    AmbiguousOrderStateError,
    BrokerError,
    BrokerHttpError,
    CredentialError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from .http import RETRYABLE_STATUS, HttpRequest, HttpResponse, HttpTransport, UrllibTransport
from .idmap import OrderIdMap, OrderIdRecord
from .ratelimit import MultiWindowRateLimiter, RateLimiter
from .rounding import floor_to_lot
from .safety import ensure_order_mode, resolve_mode
from .serialization import order_from_dict

SANDBOX_BASE_URL: Final = "https://sandbox.dhan.co/v2"
PRODUCTION_HOST: Final = "api.dhan.co"
CORRELATION_MAX_LEN: Final = 30
CORRELATION_PREFIX_LEN: Final = 8
CORRELATION_HASH_LEN: Final = 20
AMO_TIMES: Final = ("PRE_OPEN", "OPEN", "OPEN_30", "OPEN_60")
ORDER_RATE_LIMITS: Final = ((8, 1.0), (200, 60.0), (900, 3600.0), (6500, 86400.0))
SECRET_CLIENT_ID: Final = "dhan_client_id"  # noqa: S105 - secret registry name, not a secret
SECRET_ACCESS_TOKEN: Final = "dhan_access_token"  # noqa: S105 - secret registry name, not a secret

IST: Final = timezone(timedelta(hours=5, minutes=30))
_TIMESTAMP_FORMAT: Final = "%Y-%m-%d %H:%M:%S"

_CREDENTIAL_CODES: Final = frozenset({"DH-901", "DH-902"})
_TRANSIENT_CODES: Final = frozenset({"DH-904", "DH-908", "DH-909"})
_REJECTION_CODES: Final = frozenset({"DH-903", "DH-905", "DH-906"})
_NOT_FOUND_CODES: Final = frozenset({"DH-907"})

DHAN_STATUS_MAP: Final[Mapping[str, OrderStatus]] = {
    "TRANSIT": OrderStatus.SUBMITTED,
    "PENDING": OrderStatus.SUBMITTED,
    "PART_TRADED": OrderStatus.PARTIALLY_FILLED,
    "TRADED": OrderStatus.FILLED,
    "REJECTED": OrderStatus.REJECTED,
    "CANCELLED": OrderStatus.CANCELLED,
    "EXPIRED": OrderStatus.EXPIRED,
}
_TERMINAL_NOT_CANCELLABLE: Final = frozenset({OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.EXPIRED})


class DhanEndpoint(Enum):
    SANDBOX = "sandbox"
    DRY_RUN = "dry_run"


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def dhan_correlation_id(order: Order) -> str:
    """Deterministic correlationId: <=8 alphanumerics of tag/strategy + '-' + 20 hex of sha256(client_order_id)."""
    source = order.tag or order.strategy_id
    prefix = "".join(ch for ch in source if ch.isascii() and ch.isalnum())[:CORRELATION_PREFIX_LEN] or "ts"
    value = f"{prefix}-{_sha256_hex(order.client_order_id)[:CORRELATION_HASH_LEN]}"
    if len(value) > CORRELATION_MAX_LEN:
        raise RuntimeError(f"generated Dhan correlationId {value!r} exceeds {CORRELATION_MAX_LEN} chars")
    return value


def synthetic_order_id(client_order_id: str) -> str:
    """Deterministic broker id used for dry-run orders."""
    return f"dhan-dryrun-{_sha256_hex(client_order_id)[:16]}"


def map_dhan_status(status: str, filled_quantity: int = 0) -> OrderStatus:
    """Dhan ``orderStatus`` -> :class:`OrderStatus`; unknown (incl. super-order CLOSED/TRIGGERED) -> SUBMITTED."""
    mapped = DHAN_STATUS_MAP.get(status.strip().upper(), OrderStatus.SUBMITTED)
    if mapped is OrderStatus.SUBMITTED and filled_quantity > 0:
        return OrderStatus.PARTIALLY_FILLED
    return mapped


def parse_dhan_timestamp(value: Any) -> datetime | None:
    """Dhan's naive ``YYYY-MM-DD HH:MM:SS`` (IST) -> aware datetime; ``None`` when absent or unparseable."""
    text = str(value or "").strip()
    if not text or text.upper() in {"NA", "NULL", "NONE"}:
        return None
    try:
        return datetime.strptime(text, _TIMESTAMP_FORMAT).replace(tzinfo=IST)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)


def _decimal(value: Any, default: str = "0") -> Decimal:
    if value is None or value == "":
        return Decimal(default)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BrokerError(f"Dhan returned a non-numeric value {value!r}") from exc


def _int(value: Any) -> int:
    return int(_decimal(value))


def _error_fields(body: Any) -> tuple[str | None, str]:
    if isinstance(body, dict) and ("errorCode" in body or "errorMessage" in body or "errorType" in body):
        code = str(body.get("errorCode") or "").strip().upper() or None
        message = " ".join(str(body.get(k) or "") for k in ("errorType", "errorMessage")).strip()
        return code, message or "unknown error"
    if body is None:
        return None, "<empty response>"
    return None, str(body)[:500]


def dhan_exception(status: int, body: Any, context: str, *, order_write: bool = False) -> BrokerError:
    """Map a failed Dhan response to the broker exception hierarchy (see module docstring)."""
    code, message = _error_fields(body)
    text = f"{context}: {code or f'HTTP {status}'}: {message}"
    if code in _CREDENTIAL_CODES:
        return CredentialError(f"{text} (Dhan access tokens are valid for 24 h: generate a new sandbox token and "
                               "run `python -m trading_system secrets set dhan_access_token`)")
    if code in _TRANSIENT_CODES or status in RETRYABLE_STATUS:
        return TransientBrokerError(text)
    if order_write and (code in _REJECTION_CODES or (code is None and 400 <= status < 500)):
        return OrderRejectedError(text)
    return BrokerHttpError(status, text)


def _is_error_body(body: Any) -> bool:
    return isinstance(body, dict) and bool(body.get("errorCode")) and "orderId" not in body


def _check_base_url(base_url: str) -> None:
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    if host == PRODUCTION_HOST:
        raise LiveTradingNotAuthorizedError(
            f"base_url {base_url!r} is Dhan's production (real-money) host; this build only talks to the "
            f"sandbox ({SANDBOX_BASE_URL}). Dhan LIVE is not wired.")


@dataclass(frozen=True)
class DhanOrderRequest:
    """Exact Dhan placement body derived from an :class:`Order` (``dhanClientId`` is filled in at send time)."""

    body: dict[str, Any]

    @property
    def correlation_id(self) -> str:
        return str(self.body["correlationId"])

    def redacted(self) -> dict[str, Any]:
        return {**self.body, "dhanClientId": redact(str(self.body.get("dhanClientId") or ""))}


@dataclass(frozen=True)
class _Holding:
    exchange: str
    isin: str | None
    quantity: int
    avg_cost: Decimal


class DhanBroker:
    """DhanHQ v2 adapter implementing the :class:`~trading_system.core.interfaces.Broker` protocol."""

    def __init__(
        self,
        *,
        mode: TradingMode = TradingMode.SANDBOX,
        endpoint: DhanEndpoint = DhanEndpoint.SANDBOX,
        env: Mapping[str, str] | None = None,
        use_keyring: bool = True,
        transport: HttpTransport | None = None,
        base_url: str = SANDBOX_BASE_URL,
        id_map: OrderIdMap | None = None,
        audit: AuditLog | None = None,
        instruments: DhanInstrumentMaster | None = None,
        order_rate_limiter: MultiWindowRateLimiter | RateLimiter | None = None,
        read_rate_limiter: RateLimiter | None = None,
        cost_model: IndiaCostModel | None = None,
        amo_time: str = "OPEN",
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if mode is TradingMode.LIVE:
            raise LiveTradingNotAuthorizedError(
                "Dhan LIVE is not wired in this build: DhanBroker supports the DhanHQ sandbox and dry-run only.")
        self.mode: TradingMode = resolve_mode(mode, env=env, supported=(TradingMode.SANDBOX, TradingMode.PAPER))
        self.endpoint = DhanEndpoint(endpoint)
        self.dry_run = self.endpoint is DhanEndpoint.DRY_RUN
        url = base_url.rstrip("/")
        _check_base_url(url)
        self.base_url = url
        if amo_time.upper() not in AMO_TIMES:
            raise ValueError(f"amo_time must be one of {AMO_TIMES}")
        self.amo_time = amo_time.upper()
        self._client_id = ts_secrets.lookup(SECRET_CLIENT_ID, environ=env, use_keyring=use_keyring)
        self._access_token = ts_secrets.lookup(SECRET_ACCESS_TOKEN, environ=env, use_keyring=use_keyring)
        self.transport: HttpTransport = transport if transport is not None else UrllibTransport(timeout=15.0)
        self.id_map = id_map if id_map is not None else OrderIdMap()
        self.audit = audit
        self.instruments = instruments if instruments is not None else DhanInstrumentMaster()
        self.order_rate_limiter = (order_rate_limiter if order_rate_limiter is not None
                                   else MultiWindowRateLimiter(ORDER_RATE_LIMITS))
        self.read_rate_limiter = read_rate_limiter if read_rate_limiter is not None else RateLimiter()
        self.cost_model = cost_model if cost_model is not None else IndiaCostModel()
        self._clock = clock
        self._dry_run_cancelled: set[str] = set()
        self._reported_foreign_trades: set[str] = set()

    def __repr__(self) -> str:
        return (f"DhanBroker(mode={self.mode.value}, endpoint={self.endpoint.value}, base_url={self.base_url!r}, "
                f"client_id={redact(self._client_id)!r}, access_token={'<set>' if self._access_token else '<unset>'})")

    # ------------------------------------------------------------------ plumbing

    @property
    def has_credentials(self) -> bool:
        return bool(self._client_id and self._access_token)

    def _audit(self, event: str, client_order_id: str | None = None, **payload: Any) -> None:
        if self.audit is None:
            return
        payload.setdefault("mode", self.mode.value)
        payload.setdefault("endpoint", self.endpoint.value)
        self.audit.append(event, client_order_id=client_order_id, **payload)

    def _headers(self) -> dict[str, str]:
        if not self.has_credentials:
            raise CredentialError("Dhan credentials dhan_client_id and dhan_access_token are required "
                                  "(python -m trading_system secrets set dhan_client_id / dhan_access_token).")
        return {"access-token": str(self._access_token), "client-id": str(self._client_id),
                "Content-Type": "application/json", "Accept": "application/json"}

    def _send(self, method: str, path: str, *, write: bool = False,
              json_body: dict[str, Any] | None = None) -> HttpResponse:
        request = HttpRequest(method, f"{self.base_url}{path}", headers=self._headers(), json_body=json_body)
        (self.order_rate_limiter if write else self.read_rate_limiter).acquire()
        return self.transport.send(request)

    def _call(self, method: str, path: str, *, context: str, write: bool = False,
              json_body: dict[str, Any] | None = None) -> Any:
        response = self._send(method, path, write=write, json_body=json_body)
        if response.status >= 400 or _is_error_body(response.body):
            raise dhan_exception(response.status, response.body, context, order_write=write)
        return response.body

    def _record(self, client_order_id: str) -> OrderIdRecord:
        record = self.id_map.get(client_order_id)
        if record is None:
            raise UnknownOrderError(f"Unknown client_order_id {client_order_id}")
        return record

    @staticmethod
    def _stored_order(record: OrderIdRecord) -> Order:
        return order_from_dict(json.loads(record.order_json))

    def _reject(self, order: Order, reason: str) -> OrderRejectedError:
        self._audit("dhan_validation_error", order.client_order_id, reason=reason)
        return OrderRejectedError(f"Order {order.client_order_id} rejected: {reason}")

    # ------------------------------------------------------------------ request building

    def build_order_request(self, order: Order) -> DhanOrderRequest:
        """Validate ``order`` and return the exact Dhan placement body."""
        instrument = order.instrument
        exchange = instrument.exchange.upper()
        if instrument.market is not Market.IN:
            raise self._reject(order, f"Dhan only trades Indian instruments, got {instrument.market.value}")
        if exchange not in SEGMENTS:
            raise self._reject(order, f"unsupported exchange {instrument.exchange!r} (NSE or BSE)")
        quantity: object = order.quantity
        if isinstance(quantity, bool) or not isinstance(quantity, int) or instrument.fractionable:
            raise self._reject(order, f"quantity {order.quantity!r}: Dhan cash equity trades whole shares only")
        if quantity <= 0:
            raise self._reject(order, "quantity must be positive")
        if order.order_type not in (OrderType.MARKET, OrderType.MOO):
            raise self._reject(order, f"{order.order_type.value} orders are not supported (MARKET or MOO only)")
        if order.limit_price is not None:
            raise self._reject(order, f"{order.order_type.value} order must not carry a limit_price")
        try:
            security = self.instruments.security(instrument.symbol, exchange, isin=instrument.isin)
        except OrderRejectedError as exc:
            raise self._reject(order, str(exc)) from exc
        lot = max(instrument.lot_size, security.lot_size)
        if floor_to_lot(quantity, lot) != quantity:
            raise self._reject(order, f"quantity {quantity} is not a multiple of lot size {lot}")
        amo = order.order_type is OrderType.MOO
        body: dict[str, Any] = {
            "dhanClientId": self._client_id or "",
            "correlationId": dhan_correlation_id(order),
            "transactionType": order.side.value,
            "exchangeSegment": SEGMENTS[exchange],
            "productType": "CNC",
            "orderType": "MARKET",
            "validity": "DAY",
            "securityId": security.security_id,
            "quantity": quantity,
            "disclosedQuantity": 0,
            "price": 0,
            "triggerPrice": 0,
            "afterMarketOrder": amo,
        }
        if amo:
            body["amoTime"] = self.amo_time
        return DhanOrderRequest(body)

    # ------------------------------------------------------------------ idempotency

    def _lookup_correlation(self, correlation_id: str) -> str | None:
        """Dhan order id for ``correlation_id``, ``None`` if Dhan confirms it does not exist; raises if unsure."""
        path = f"/orders/external/{urllib.parse.quote(correlation_id, safe='')}"
        response = self._send("GET", path)
        body = response.body
        code, _ = _error_fields(body)
        not_found = response.status == 404 or code in _NOT_FOUND_CODES or body in (None, "", [], {})
        if not not_found:
            if response.status >= 400 or _is_error_body(body):
                exc = dhan_exception(response.status, body, "Dhan order lookup by correlationId")
                if isinstance(exc, CredentialError):
                    raise exc
                raise TransientBrokerError(f"{exc} - cannot verify whether the order exists; not resending")
            entries = body if isinstance(body, list) else [body]
            for entry in entries:
                if isinstance(entry, dict) and entry.get("orderId") and \
                        str(entry.get("correlationId") or correlation_id) == correlation_id:
                    return str(entry["orderId"])
        # Belt and braces: today's order book.
        book = self._call("GET", "/orders", context="Dhan order book")
        if not isinstance(book, list):
            raise TransientBrokerError("Dhan order book: unexpected response shape; not resending")
        for entry in book:
            if isinstance(entry, dict) and entry.get("correlationId") == correlation_id and entry.get("orderId"):
                return str(entry["orderId"])
        return None

    def _guard_stale_attempt(self, record: OrderIdRecord) -> None:
        """Refuse to treat an order as absent when it was sent on an earlier IST day (lookups cover today only)."""
        attempted = self.id_map.attempted_at(record.client_order_id)
        if attempted is None:
            return
        if attempted.astimezone(IST).date() < self._clock().astimezone(IST).date():
            self._audit("dhan_ambiguous_order", record.client_order_id, attempted_at=attempted.isoformat())
            raise AmbiguousOrderStateError(
                f"Dhan order {record.client_order_id} was sent on {attempted.astimezone(IST).date()} but is not in "
                "today's order book; Dhan lookups only cover the current day, so it is NOT resent. Check the Dhan "
                "order/trade history and reconcile manually.")

    def _recover_unbound(self, record: OrderIdRecord) -> str | None:
        correlation_id = dhan_correlation_id(self._stored_order(record))
        broker_id = self._lookup_correlation(correlation_id)
        if broker_id is not None:
            self.id_map.bind(record.client_order_id, broker_id)
            self._audit("dhan_recovered_by_correlation", record.client_order_id, broker_order_id=broker_id,
                        correlation_id=correlation_id)
        return broker_id

    # ------------------------------------------------------------------ Broker protocol

    def submit(self, order: Order) -> str:
        try:
            ensure_order_mode(order, self.mode)
        except OrderRejectedError as exc:
            self._audit("dhan_validation_error", order.client_order_id, reason=str(exc))
            raise
        request = self.build_order_request(order)
        record = self.id_map.reserve(order, dry_run=self.dry_run)
        if record.broker_order_id is not None:
            self._audit("dhan_submit_idempotent", order.client_order_id, broker_order_id=record.broker_order_id)
            return record.broker_order_id

        if self.dry_run:
            broker_id = synthetic_order_id(order.client_order_id)
            self._audit("dhan_dry_run_submit", order.client_order_id, path="/orders", body=request.redacted(),
                        broker_order_id=broker_id)
            self.id_map.bind(order.client_order_id, broker_id)
            return broker_id

        recovered = self._recover_unbound(record)
        if recovered is not None:
            return recovered
        self._guard_stale_attempt(record)

        self.id_map.mark_attempted(order.client_order_id, self._clock())
        self._audit("dhan_submit", order.client_order_id, path="/orders", body=request.redacted())
        try:
            body = self._call("POST", "/orders", context="Dhan place order", write=True, json_body=request.body)
            if not isinstance(body, dict) or not body.get("orderId"):
                raise TransientBrokerError("Dhan place order: response carried no orderId; will verify by "
                                           "correlationId before any resend")
        except Exception as exc:
            self._audit("dhan_submit_error", order.client_order_id, error_type=type(exc).__name__, error=str(exc))
            raise
        broker_id = str(body["orderId"])
        self.id_map.bind(order.client_order_id, broker_id)
        status = str(body.get("orderStatus") or "")
        self._audit("dhan_submit_ok", order.client_order_id, broker_order_id=broker_id,
                    correlation_id=request.correlation_id, dhan_status=status)
        if status.upper() == "REJECTED":
            raise OrderRejectedError(f"Dhan rejected order {order.client_order_id} ({broker_id})")
        return broker_id

    def _fetch_order(self, broker_id: str) -> dict[str, Any]:
        body = self._call("GET", f"/orders/{urllib.parse.quote(broker_id, safe='')}", context="Dhan order status")
        if isinstance(body, list):
            body = body[-1] if body else None
        if not isinstance(body, dict):
            raise BrokerHttpError(200, "Dhan order status: unexpected response shape")
        return body

    def _live_status(self, client_order_id: str, broker_id: str) -> OrderStatus:
        entry = self._fetch_order(broker_id)
        raw = str(entry.get("orderStatus") or "")
        if raw.strip().upper() not in DHAN_STATUS_MAP:
            self._audit("dhan_status_warning", client_order_id, broker_order_id=broker_id, dhan_status=raw,
                        warning="unknown Dhan status")
        return map_dhan_status(raw, _int(entry.get("filledQty")))

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        record = self._record(client_order_id)
        if self.dry_run:
            return OrderStatus.CANCELLED if client_order_id in self._dry_run_cancelled else OrderStatus.SUBMITTED
        broker_id = record.broker_order_id or self._recover_unbound(record)
        if broker_id is None:
            self._guard_stale_attempt(record)
            return OrderStatus.NEW
        return self._live_status(client_order_id, broker_id)

    def cancel(self, client_order_id: str) -> None:
        record = self._record(client_order_id)
        if self.dry_run:
            self._dry_run_cancelled.add(client_order_id)
            self._audit("dhan_dry_run_cancel", client_order_id, broker_order_id=record.broker_order_id)
            return
        broker_id = record.broker_order_id or self._recover_unbound(record)
        if broker_id is None:
            self._guard_stale_attempt(record)
            raise UnknownOrderError(f"client_order_id {client_order_id} has no Dhan order to cancel")
        status = self._live_status(client_order_id, broker_id)
        if status is OrderStatus.CANCELLED:
            return
        if status in _TERMINAL_NOT_CANCELLABLE:
            raise OrderNotCancellableError(f"Order {client_order_id} is already {status.value}")
        self._audit("dhan_cancel", client_order_id, broker_order_id=broker_id)
        try:
            self._call("DELETE", f"/orders/{urllib.parse.quote(broker_id, safe='')}", context="Dhan cancel order",
                       write=True)
        except Exception as exc:
            self._audit("dhan_cancel_error", client_order_id, broker_order_id=broker_id,
                        error_type=type(exc).__name__, error=str(exc))
            raise
        self._audit("dhan_cancel_ok", client_order_id, broker_order_id=broker_id)

    def get_fills(self, since: datetime) -> list[Fill]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        if self.dry_run:
            return []
        trades = self._call("GET", "/trades", context="Dhan trades")
        if trades in (None, ""):
            trades = []
        if not isinstance(trades, list):
            raise BrokerHttpError(200, "Dhan trades: unexpected response shape")
        now = self._clock()
        parsed: list[tuple[datetime, str, dict[str, Any]]] = []
        for index, trade in enumerate(trades):
            if not isinstance(trade, dict):
                continue
            when = (parse_dhan_timestamp(trade.get("exchangeTime")) or parse_dhan_timestamp(trade.get("updateTime"))
                    or parse_dhan_timestamp(trade.get("createTime")) or now)
            trade_id = f"{trade.get('orderId')}:{trade.get('exchangeTradeId') or index}"
            parsed.append((when, trade_id, trade))
        parsed.sort(key=lambda item: (item[0], item[1]))
        fills: list[Fill] = []
        sold_today: set[tuple[str, str]] = set()
        for filled_at, trade_id, trade in parsed:
            broker_id = str(trade.get("orderId") or "")
            side = Side(str(trade.get("transactionType") or "").upper())
            symbol = str(trade.get("tradingSymbol") or trade.get("securityId") or "")
            first_sell_today = False
            if side is Side.SELL:
                key = (symbol, filled_at.astimezone(IST).date().isoformat())
                first_sell_today = key not in sold_today
                sold_today.add(key)
            record = self.id_map.by_broker_id(broker_id) if broker_id else None
            if record is None:
                if trade_id not in self._reported_foreign_trades:
                    self._reported_foreign_trades.add(trade_id)
                    self._audit("dhan_foreign_trade", None, broker_order_id=broker_id, trade_id=trade_id,
                                symbol=symbol)
                continue
            if filled_at < since:
                continue
            instrument = self._stored_order(record).instrument
            quantity = _int(trade.get("tradedQuantity"))
            price = _decimal(trade.get("tradedPrice"))
            fees = self.cost_model.fees(instrument, side, quantity, price, first_sell_today=first_sell_today).total
            fills.append(Fill(record.client_order_id, broker_id, instrument, side, quantity, price, fees, filled_at))
        return fills

    # ------------------------------------------------------------------ account / reconciliation

    def _require_reads(self) -> None:
        if not self.has_credentials:
            raise CredentialError("Dhan credentials dhan_client_id and dhan_access_token are required for reads.")

    def funds(self) -> dict[str, Decimal]:
        """``/fundlimit`` parsed (Dhan spells the cash field ``availabelBalance``)."""
        self._require_reads()
        body = self._call("GET", "/fundlimit", context="Dhan fund limit")
        if not isinstance(body, dict):
            raise BrokerHttpError(200, "Dhan fund limit: unexpected response shape")
        available = body.get("availabelBalance", body.get("availableBalance"))
        return {"available": _decimal(available), "sod_limit": _decimal(body.get("sodLimit")),
                "utilized": _decimal(body.get("utilizedAmount")),
                "withdrawable": _decimal(body.get("withdrawableBalance"))}

    def _list(self, path: str, context: str, *, empty_markers: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        response = self._send("GET", path)
        body = response.body
        if response.status >= 400 or _is_error_body(body):
            _, message = _error_fields(body)
            if any(marker in message.lower() for marker in empty_markers):
                return []
            raise dhan_exception(response.status, body, context)
        if body in (None, ""):
            return []
        if not isinstance(body, list):
            raise BrokerHttpError(response.status, f"{context}: unexpected response shape")
        return [item for item in body if isinstance(item, dict)]

    def holdings(self) -> list[dict[str, Any]]:
        self._require_reads()
        return self._list("/holdings", "Dhan holdings", empty_markers=("no holding",))

    def positions(self) -> list[dict[str, Any]]:
        self._require_reads()
        return self._list("/positions", "Dhan positions", empty_markers=("no position",))

    def get_account(self) -> AccountSnapshot:
        cash = self.funds()["available"]
        merged: dict[str, _Holding] = {}
        for item in self.holdings():
            symbol = str(item.get("tradingSymbol") or "").upper()
            if not symbol:
                continue
            total = item.get("totalQty")
            quantity = _int(total) if total is not None else _int(item.get("dpQty")) + _int(item.get("t1Qty"))
            exchange = str(item.get("exchange") or "NSE").upper()
            merged[symbol] = _Holding("NSE" if exchange not in SEGMENTS else exchange,
                                      str(item.get("isin") or "") or None, quantity,
                                      _decimal(item.get("avgCostPrice")))
        for item in self.positions():
            if str(item.get("productType") or "").upper() != "CNC":
                continue
            segment = str(item.get("exchangeSegment") or "")
            if segment not in SEGMENTS.values():
                continue
            quantity = _int(item.get("netQty"))
            if quantity == 0:
                continue
            symbol = str(item.get("tradingSymbol") or "").upper()
            exchange = segment.split("_", 1)[0]
            price = _decimal(item.get("buyAvg") or item.get("costPrice"))
            existing = merged.get(symbol)
            if existing is None:
                merged[symbol] = _Holding(exchange, None, quantity, price)
                continue
            total = existing.quantity + quantity
            avg = existing.avg_cost
            if quantity > 0 and total > 0:
                avg = (existing.avg_cost * existing.quantity + price * quantity) / total
            merged[symbol] = _Holding(existing.exchange, existing.isin, total, avg)
        positions: list[Position] = []
        equity = cash
        for symbol in sorted(merged):
            holding = merged[symbol]
            if holding.quantity == 0:
                continue
            instrument = Instrument(symbol=symbol, market=Market.IN, exchange=holding.exchange, currency="INR",
                                    isin=holding.isin)
            positions.append(Position(instrument, holding.quantity, holding.avg_cost))
            equity += holding.avg_cost * holding.quantity
        return AccountSnapshot(account_id=f"dhan-{self.endpoint.value}-{redact(self._client_id)}", mode=self.mode,
                               currency="INR", cash=cash, positions=tuple(positions), equity=equity,
                               as_of=self._clock())

    def check(self) -> dict[str, Any]:
        """Read-only connectivity/credential check (never places or cancels anything)."""
        out: dict[str, Any] = {"broker": "dhan", "endpoint": self.endpoint.value, "base_url": self.base_url,
                               "credentials": self.has_credentials}
        self._require_reads()
        funds = self.funds()
        out["cash_available"] = str(funds["available"])
        out["holdings"] = len(self.holdings())
        out["positions"] = len(self.positions())
        book = self._call("GET", "/orders", context="Dhan order book")
        out["orders_today"] = len(book) if isinstance(book, list) else 0
        out["instruments_nse"] = len(self.instruments.load("NSE_EQ"))
        out["instrument_provenance"] = {k: v.get("source") for k, v in self.instruments.provenance.items()}
        return out


__all__ = [
    "DHAN_STATUS_MAP", "DhanBroker", "DhanEndpoint", "DhanOrderRequest", "ORDER_RATE_LIMITS", "SANDBOX_BASE_URL",
    "dhan_correlation_id", "dhan_exception", "map_dhan_status", "parse_dhan_timestamp", "synthetic_order_id",
]
