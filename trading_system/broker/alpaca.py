"""Alpaca (U.S. equities) broker adapter over the Alpaca Trading REST API v2.

Safety model
------------
* **Paper by default.** ``AlpacaBroker()`` talks to ``https://paper-api.alpaca.markets``.
  ``TradingMode.SANDBOX`` is treated as paper too (Alpaca's paper environment *is* its sandbox).
* **LIVE is double-gated.** ``TradingMode.LIVE`` (``https://api.alpaca.markets``) is only accepted
  when ``allow_live=True`` is passed *and* ``TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`` is present in the
  environment (see :mod:`trading_system.broker.safety`); otherwise construction raises
  :class:`LiveTradingNotAuthorizedError`. ``TradingMode.BACKTEST`` raises ``ValueError``.
* A custom ``base_url`` in a non-LIVE mode is refused if it points at the live host, so a config
  typo cannot silently route paper orders to a real-money account.
* Every order must declare the same mode as the broker (:func:`ensure_order_mode`).

Credentials
-----------
``ALPACA_API_KEY_ID`` and ``ALPACA_API_SECRET_KEY`` are read via
:func:`trading_system.broker.credentials.get_secret` (environment first, then OS keyring) at
construction time and sent as ``APCA-API-KEY-ID`` / ``APCA-API-SECRET-KEY`` headers. They are
never written to the audit log and ``repr()`` redacts them.

Idempotency
-----------
The OMS ``client_order_id`` (which already embeds the strategy id) is reserved in an
:class:`OrderIdMap` before the HTTP call and sent to Alpaca as ``client_order_id``; Alpaca rejects
duplicates with HTTP 422, in which case the existing order is looked up via
``GET /v2/orders:by_client_order_id`` and its id returned. Retrying ``submit`` with the same order
after a :class:`TransientBrokerError` (timeout, 429, 5xx) therefore never creates a second order.

Fractional shares
-----------------
Fractional quantities (``Instrument.fractionable``, multiple of ``qty_step``) are sent as decimal
strings. Alpaca only accepts them with ``time_in_force=day`` - not ``opg`` (market-on-open) - so a
fractional MOO order is sent as a DAY *market* order. Submitted outside market hours (our runs are at
09:00 IST) it is queued and executes at the next regular-session open, at market right after the
opening auction rather than in it. Whole-share MOO orders still use ``opg``. Alpaca rejects fractional
orders for assets it does not mark ``fractionable`` (the OMS records the rejection; nothing is retried).

Fees
----
Alpaca is commission-free but books SEC Section 31 and FINRA TAF regulatory fees as separate
``FEE`` account activities (often settled later / aggregated). ``get_fills`` does not read those;
it *estimates* per-fill fees with :class:`USCostModel` (non-zero only on sells).
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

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
from trading_system.core.quantity import Quantity, as_quantity, is_valid_quantity, quantity_text

from .audit import AuditLog
from .costs import USCostModel
from .credentials import get_secret, redact
from .errors import (
    BrokerError,
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    TransientBrokerError,
    UnknownOrderError,
)
from .http import (
    RETRYABLE_STATUS,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    UrllibTransport,
    raise_for_status,
)
from .idmap import OrderIdMap
from .ratelimit import RateLimiter
from .rounding import is_on_tick
from .safety import ensure_order_mode, resolve_mode
from .serialization import order_from_dict

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
LIVE_BASE_URL = "https://api.alpaca.markets"
_LIVE_HOST = "api.alpaca.markets"
_PAPER_HOST = "paper-api.alpaca.markets"

API_KEY_ID_ENV = "ALPACA_API_KEY_ID"
API_SECRET_KEY_ENV = "ALPACA_API_SECRET_KEY"  # noqa: S105 - env var name, not a secret
KEY_ID_HEADER = "APCA-API-KEY-ID"
SECRET_KEY_HEADER = "APCA-API-SECRET-KEY"  # noqa: S105 - HTTP header name, not a secret

MAX_CLIENT_ORDER_ID_LENGTH = 128
FILLS_PAGE_SIZE = 100
_MAX_FILL_PAGES = 10_000

_SUBMITTED_STATUSES = (
    "new", "accepted", "pending_new", "accepted_for_bidding", "pending_cancel", "pending_replace",
    "done_for_day", "calculated", "stopped", "held", "replaced",
)
ALPACA_STATUS_MAP: Mapping[str, OrderStatus] = {
    **{name: OrderStatus.SUBMITTED for name in _SUBMITTED_STATUSES},
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "cancelled": OrderStatus.CANCELLED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
    "suspended": OrderStatus.REJECTED,
}
_TERMINAL_NOT_CANCELLABLE = frozenset({OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.EXPIRED})

_SIDE_TO_ALPACA = {Side.BUY: "buy", Side.SELL: "sell"}
_SIDE_FROM_ALPACA = {"buy": Side.BUY, "sell": Side.SELL, "sell_short": Side.SELL}


def map_alpaca_status(status: str) -> OrderStatus:
    """Map an Alpaca order ``status`` string to :class:`OrderStatus` (unknown -> SUBMITTED)."""
    return ALPACA_STATUS_MAP.get(status.strip().lower(), OrderStatus.SUBMITTED)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _check_base_url(base_url: str, mode: TradingMode) -> None:
    if mode is TradingMode.LIVE:
        return
    remainder = base_url.lower().replace(_PAPER_HOST, "")
    if _LIVE_HOST in remainder:
        raise LiveTradingNotAuthorizedError(
            f"base_url {base_url!r} points at the Alpaca LIVE host but mode is {mode.value}; "
            f"use {PAPER_BASE_URL} or request TradingMode.LIVE with both opt-ins."
        )


def _error_message(body: Any) -> str:
    if isinstance(body, dict):
        message = body.get("message")
        if message is not None:
            return str(message)
        return json.dumps(body, sort_keys=True, default=str)
    if body is None:
        return "<empty response>"
    return str(body)


def _is_duplicate_client_id_message(message: str) -> bool:
    lowered = message.lower()
    return "client_order_id" in lowered and any(
        word in lowered for word in ("unique", "exist", "duplicate", "already"))


def _require_dict(body: Any, context: str) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise BrokerError(f"{context}: expected a JSON object, got {type(body).__name__}")
    return body


def _require_list(body: Any, context: str) -> list[Any]:
    if not isinstance(body, list):
        raise BrokerError(f"{context}: expected a JSON array, got {type(body).__name__}")
    return body


def _decimal(value: Any, field_name: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BrokerError(f"Alpaca field {field_name}={value!r} is not a decimal") from exc


def _quantity(value: Any, field_name: str) -> Quantity:
    """Share quantity from Alpaca (whole -> ``int``, fractional -> ``Decimal``)."""
    amount = _decimal(value, field_name)
    if not amount.is_finite():
        raise BrokerError(f"Alpaca field {field_name}={value!r} is not a finite quantity")
    return as_quantity(amount)


def _parse_timestamp(value: Any) -> datetime:
    """Parse RFC3339 (``Z`` suffix, up to nanosecond precision) into an aware UTC datetime."""
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, _, tail = text.partition(".")
        digits = len(tail) - len(tail.lstrip("0123456789"))
        frac, offset = tail[:digits], tail[digits:]
        text = f"{head}.{frac[:6].ljust(6, '0')}{offset}" if frac else head + offset
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise BrokerError(f"Unparseable Alpaca timestamp {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


class AlpacaBroker:
    """Structural :class:`trading_system.core.interfaces.Broker` for Alpaca (paper by default)."""

    def __init__(
        self,
        *,
        mode: TradingMode = TradingMode.PAPER,
        allow_live: bool = False,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        id_map: OrderIdMap | None = None,
        audit: AuditLog | None = None,
        rate_limiter: RateLimiter | None = None,
        cost_model: USCostModel | None = None,
        clock: Callable[[], datetime] | None = None,
        base_url: str | None = None,
    ) -> None:
        self.mode: TradingMode = resolve_mode(mode, allow_live=allow_live, env=env)
        default_url = LIVE_BASE_URL if self.mode is TradingMode.LIVE else PAPER_BASE_URL
        url = (base_url or default_url).rstrip("/")
        _check_base_url(url, self.mode)
        self.base_url = url
        self._key_id = str(get_secret(API_KEY_ID_ENV, env=env))
        self._secret_key = str(get_secret(API_SECRET_KEY_ENV, env=env))
        self._transport: HttpTransport = transport if transport is not None else UrllibTransport()
        if id_map is None and self.mode is TradingMode.LIVE:
            raise ValueError("LIVE AlpacaBroker requires a file-backed OrderIdMap (id_map=...) so fills "
                             "and statuses map back to client_order_ids after restarts")
        self.id_map = id_map if id_map is not None else OrderIdMap()
        self.audit = audit
        self.rate_limiter = rate_limiter if rate_limiter is not None else RateLimiter()
        self.cost_model = cost_model if cost_model is not None else USCostModel()
        self._clock = clock if clock is not None else _utcnow

    def __repr__(self) -> str:
        return (f"AlpacaBroker(mode={self.mode.value}, base_url={self.base_url!r}, "
                f"key_id={redact(self._key_id)!r}, secret_key='<redacted>')")

    # ------------------------------------------------------------------ plumbing

    def _headers(self) -> dict[str, str]:
        return {KEY_ID_HEADER: self._key_id, SECRET_KEY_HEADER: self._secret_key,
                "Accept": "application/json"}

    def _request(self, method: str, path: str, *, params: dict[str, str] | None = None,
                 json_body: dict[str, Any] | None = None) -> HttpResponse:
        self.rate_limiter.acquire()
        request = HttpRequest(method=method, url=f"{self.base_url}{path}", headers=self._headers(),
                              params=params, json_body=json_body)
        return self._transport.send(request)

    def _audit(self, event: str, client_order_id: str | None = None, **payload: Any) -> None:
        if self.audit is not None:
            self.audit.append(event, client_order_id=client_order_id, **payload)

    @staticmethod
    def _raise_if_transient(response: HttpResponse, context: str) -> None:
        if response.status in RETRYABLE_STATUS:
            raise TransientBrokerError(
                f"{context}: HTTP {response.status}: {_error_message(response.body)}")

    def _lookup_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        response = self._request("GET", "/v2/orders:by_client_order_id",
                                 params={"client_order_id": client_order_id})
        if response.status == 404:
            return None
        raise_for_status(response, f"Alpaca lookup of client_order_id {client_order_id}")
        return _require_dict(response.body, "Alpaca order lookup")

    def _broker_id(self, client_order_id: str) -> str:
        """Return the bound broker id, resolving (and binding) via Alpaca if necessary."""
        record = self.id_map.get(client_order_id)
        if record is not None and record.broker_order_id:
            return record.broker_order_id
        remote = self._lookup_by_client_id(client_order_id)
        if remote is None or not remote.get("id"):
            raise UnknownOrderError(f"No Alpaca order for client_order_id {client_order_id}")
        broker_id = str(remote["id"])
        if record is not None:
            self.id_map.bind(client_order_id, broker_id)
        return broker_id

    # ------------------------------------------------------------------ submit

    def _validate(self, order: Order) -> None:
        cid = order.client_order_id
        if not cid or len(cid) > MAX_CLIENT_ORDER_ID_LENGTH:
            raise OrderRejectedError(
                f"client_order_id must be 1..{MAX_CLIENT_ORDER_ID_LENGTH} characters (got {len(cid)})")
        if order.instrument.market is not Market.US:
            raise OrderRejectedError(
                f"Alpaca only trades U.S. instruments; {order.instrument.symbol} is "
                f"{order.instrument.market.value}")
        quantity: object = order.quantity
        if isinstance(quantity, bool) or not isinstance(quantity, (int, Decimal)) or quantity <= 0:
            raise OrderRejectedError(f"Order {cid}: quantity must be positive (got {order.quantity!r})")
        if not isinstance(quantity, int) and not (order.instrument.fractionable
                                                  and is_valid_quantity(quantity, order.instrument)):
            raise OrderRejectedError(f"Order {cid}: fractional quantity {quantity} needs a fractionable "
                                     f"instrument and a multiple of its qty_step")
        if order.order_type is OrderType.LIMIT:
            price = order.limit_price
            if price is None or price <= 0:
                raise OrderRejectedError(f"Order {cid}: LIMIT orders require a positive limit_price")
            if not is_on_tick(price, order.instrument.tick_size):
                raise OrderRejectedError(
                    f"Order {cid}: limit_price {price} is not on tick {order.instrument.tick_size}")
        elif order.limit_price is not None:
            raise OrderRejectedError(
                f"Order {cid}: {order.order_type.value} orders must not carry a limit_price")

    @staticmethod
    def _order_body(order: Order) -> dict[str, Any]:
        # Alpaca accepts fractional quantities only with time_in_force=day (no OPG / opening auction).
        # A fractional MOO is therefore sent as a DAY market order: submitted outside market hours it
        # is queued and executes at the next regular-session open (right after the auction, at market).
        fractional = not isinstance(order.quantity, int)
        opg = order.order_type is OrderType.MOO and not fractional
        body: dict[str, Any] = {
            "symbol": order.instrument.symbol,
            "qty": quantity_text(order.quantity),
            "side": _SIDE_TO_ALPACA[order.side],
            "type": "limit" if order.order_type is OrderType.LIMIT else "market",
            "time_in_force": "opg" if opg else "day",
            "client_order_id": order.client_order_id,
        }
        if order.order_type is OrderType.LIMIT:
            body["limit_price"] = str(order.limit_price)
        return body

    @staticmethod
    def _remote_matches(order: Order, remote: Mapping[str, Any]) -> bool:
        try:
            qty_matches = Decimal(str(remote.get("qty"))) == Decimal(order.quantity)
        except (InvalidOperation, ValueError):
            qty_matches = False
        return (str(remote.get("symbol", "")).upper() == order.instrument.symbol.upper()
                and str(remote.get("side", "")).lower() == _SIDE_TO_ALPACA[order.side]
                and qty_matches)

    def _recover_existing(self, order: Order) -> str | None:
        remote = self._lookup_by_client_id(order.client_order_id)
        if remote is None or not remote.get("id"):
            return None
        if not self._remote_matches(order, remote):
            raise DuplicateOrderError(
                f"Alpaca already holds a different order under client_order_id "
                f"{order.client_order_id} ({remote.get('symbol')} {remote.get('side')} "
                f"{remote.get('qty')})")
        return str(remote["id"])

    def submit(self, order: Order) -> str:
        """Submit ``order``; idempotent per ``client_order_id``. Returns Alpaca's order id."""
        ensure_order_mode(order, self.mode)
        cid = order.client_order_id
        tags = {"strategy_id": order.strategy_id, "tag": order.tag, "mode": self.mode.value}
        try:
            self._validate(order)
        except OrderRejectedError as exc:
            self._audit("alpaca_submit_error", cid, reason="validation", error=str(exc), **tags)
            raise
        record = self.id_map.reserve(order)
        if record.broker_order_id:
            self._audit("alpaca_submit_ok", cid, broker_order_id=record.broker_order_id,
                        idempotent_replay=True, **tags)
            return record.broker_order_id

        body = self._order_body(order)
        self._audit("alpaca_submit", cid, request=body, **tags)
        try:
            response = self._request("POST", "/v2/orders", json_body=body)
            self._raise_if_transient(response, f"Alpaca submit {cid}")
        except TransientBrokerError as exc:
            self._audit("alpaca_submit_error", cid, request=body, transient=True, error=str(exc),
                        **tags)
            raise

        if response.status in (200, 201):
            payload = _require_dict(response.body, "Alpaca submit response")
            broker_id = payload.get("id")
            if not broker_id:
                raise BrokerError(f"Alpaca submit {cid}: response carried no order id")
            broker_id = str(broker_id)
            self.id_map.bind(cid, broker_id)
            self._audit("alpaca_submit_ok", cid, request=body, broker_order_id=broker_id,
                        alpaca_status=payload.get("status"), **tags)
            return broker_id

        message = _error_message(response.body)
        if response.status == 422:
            try:
                existing = self._recover_existing(order)
            except TransientBrokerError as exc:
                self._audit("alpaca_submit_error", cid, request=body, transient=True,
                            error=str(exc), **tags)
                raise
            except DuplicateOrderError as exc:
                self._audit("alpaca_submit_error", cid, request=body, error=str(exc), **tags)
                raise
            except BrokerError:
                existing = None
            if existing is not None:
                self.id_map.bind(cid, existing)
                self._audit("alpaca_submit_ok", cid, request=body, broker_order_id=existing,
                            recovered_duplicate=True,
                            duplicate_message=_is_duplicate_client_id_message(message), **tags)
                return existing

        self._audit("alpaca_submit_error", cid, request=body, http_status=response.status,
                    error=message, **tags)
        raise OrderRejectedError(f"Alpaca rejected order {cid} (HTTP {response.status}): {message}")

    # ------------------------------------------------------------------ status / cancel

    def _fetch_order(self, broker_id: str, client_order_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/v2/orders/{urllib.parse.quote(broker_id, safe='')}")
        if response.status == 404:
            raise UnknownOrderError(f"Alpaca has no order {broker_id} ({client_order_id})")
        raise_for_status(response, f"Alpaca order status {client_order_id}")
        return _require_dict(response.body, "Alpaca order")

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        broker_id = self._broker_id(client_order_id)
        remote = self._fetch_order(broker_id, client_order_id)
        return map_alpaca_status(str(remote.get("status", "")))

    def cancel(self, client_order_id: str) -> None:
        if self.id_map.get(client_order_id) is None:
            raise UnknownOrderError(f"Unknown client_order_id {client_order_id}")
        broker_id = self._broker_id(client_order_id)
        self._audit("alpaca_cancel", client_order_id, broker_order_id=broker_id)
        response = self._request("DELETE", f"/v2/orders/{urllib.parse.quote(broker_id, safe='')}")
        if response.status in (200, 204):
            self._audit("alpaca_cancel_ok", client_order_id, broker_order_id=broker_id)
            return
        self._raise_if_transient(response, f"Alpaca cancel {client_order_id}")
        message = _error_message(response.body)
        if response.status in (404, 422):
            status = map_alpaca_status(str(self._fetch_order(broker_id, client_order_id)
                                           .get("status", "")))
            if status is OrderStatus.CANCELLED:
                self._audit("alpaca_cancel_ok", client_order_id, broker_order_id=broker_id,
                            already_cancelled=True)
                return
            if status in _TERMINAL_NOT_CANCELLABLE:
                self._audit("alpaca_cancel_error", client_order_id, broker_order_id=broker_id,
                            status=status.value, error=message)
                raise OrderNotCancellableError(
                    f"Order {client_order_id} is {status.value}; cannot cancel")
        self._audit("alpaca_cancel_error", client_order_id, broker_order_id=broker_id,
                    http_status=response.status, error=message)
        raise_for_status(response, f"Alpaca cancel {client_order_id}")
        raise BrokerError(f"Alpaca cancel {client_order_id}: unexpected HTTP {response.status}")

    # ------------------------------------------------------------------ fills

    def _fill_pages(self, since: datetime) -> list[dict[str, Any]]:
        # Alpaca's ``after`` is exclusive; back off one second and filter locally so fills stamped
        # exactly at ``since`` are not lost.
        params = {"after": _rfc3339(since - timedelta(seconds=1)), "direction": "asc",
                  "page_size": str(FILLS_PAGE_SIZE)}
        activities: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(_MAX_FILL_PAGES):
            response = self._request("GET", "/v2/account/activities/FILL", params=dict(params))
            raise_for_status(response, "Alpaca fill activities")
            page = _require_list(response.body, "Alpaca fill activities")
            fresh = 0
            for item in page:
                activity = _require_dict(item, "Alpaca activity")
                activity_id = str(activity.get("id", ""))
                if activity_id in seen:
                    continue
                seen.add(activity_id)
                activities.append(activity)
                fresh += 1
            if len(page) < FILLS_PAGE_SIZE or fresh == 0:
                break
            params["page_token"] = str(_require_dict(page[-1], "Alpaca activity").get("id", ""))
        else:
            raise BrokerError("Alpaca fill activities: pagination did not terminate")
        return activities

    def get_fills(self, since: datetime) -> list[Fill]:
        """Fills at or after ``since`` for orders placed by this system, oldest first."""
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        keyed: list[tuple[datetime, str, Fill]] = []
        instruments: dict[str, Instrument] = {}
        for activity in self._fill_pages(since):
            broker_id = str(activity.get("order_id", ""))
            record = self.id_map.by_broker_id(broker_id) if broker_id else None
            if record is None:
                self._audit("alpaca_foreign_fill", None, activity_id=activity.get("id"),
                            broker_order_id=broker_id, symbol=activity.get("symbol"))
                continue
            filled_at = _parse_timestamp(activity.get("transaction_time"))
            if filled_at < since:
                continue
            side_text = str(activity.get("side", "")).lower()
            side = _SIDE_FROM_ALPACA.get(side_text)
            if side is None:
                raise BrokerError(f"Alpaca activity {activity.get('id')}: unknown side {side_text!r}")
            instrument = instruments.get(record.client_order_id)
            if instrument is None:
                instrument = order_from_dict(json.loads(record.order_json)).instrument
                instruments[record.client_order_id] = instrument
            quantity = _quantity(activity.get("qty"), "qty")
            price = _decimal(activity.get("price"), "price")
            fees = self.cost_model.fees(instrument, side, quantity, price).total
            fill = Fill(client_order_id=record.client_order_id, broker_order_id=broker_id,
                        instrument=instrument, side=side, quantity=quantity, price=price,
                        fees=fees, filled_at=filled_at)
            keyed.append((filled_at, str(activity.get("id", "")), fill))
        keyed.sort(key=lambda item: (item[0], item[2].client_order_id, item[1]))
        return [fill for _, _, fill in keyed]

    # ------------------------------------------------------------------ account

    def get_account(self) -> AccountSnapshot:
        response = self._request("GET", "/v2/account")
        raise_for_status(response, "Alpaca account")
        account = _require_dict(response.body, "Alpaca account")
        response = self._request("GET", "/v2/positions")
        raise_for_status(response, "Alpaca positions")
        positions: list[Position] = []
        for item in _require_list(response.body, "Alpaca positions"):
            row = _require_dict(item, "Alpaca position")
            symbol = str(row["symbol"])
            instrument = Instrument(symbol, Market.US, str(row.get("exchange") or "US"), "USD")
            positions.append(Position(instrument, _quantity(row.get("qty"), f"{symbol}.qty"),
                                      _decimal(row.get("avg_entry_price"), f"{symbol}.avg_entry_price")))
        positions.sort(key=lambda p: p.instrument.symbol)
        account_id = account.get("account_number") or account.get("id") or ""
        return AccountSnapshot(
            account_id=str(account_id), mode=self.mode,
            currency=str(account.get("currency") or "USD"),
            cash=_decimal(account.get("cash"), "cash"), positions=tuple(positions),
            equity=_decimal(account.get("equity"), "equity"), as_of=self._clock(),
        )


__all__ = [
    "ALPACA_STATUS_MAP", "API_KEY_ID_ENV", "API_SECRET_KEY_ENV", "AlpacaBroker", "LIVE_BASE_URL",
    "PAPER_BASE_URL", "map_alpaca_status",
]
