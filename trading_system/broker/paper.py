"""Deterministic, persistent paper broker that fills orders against supplied session prices.

Fill semantics
--------------
* An order is eligible for the first ``process_session(as_of, bars)`` call whose ``as_of`` is
  strictly after ``order.created_at`` (no look-ahead: decide on close T, fill at open T+1).
* MOO/MARKET fill at the session ``open`` adjusted by the cost model's slippage (bps), rounded
  *adversely* to the instrument tick. LIMIT orders fill at the open if it is marketable, else at
  the limit if the bar's high/low trades through it; slippage never worsens a limit beyond it.
* Optional ``max_participation`` caps each fill at that fraction of bar volume (lot-floored); the
  remainder re-queues for the next session (PARTIALLY_FILLED).
* Sells are processed before buys within a session. No shorting. A buy whose cost plus fees
  exceeds available cash is rejected at fill time (like a broker RMS check).
* Statutory/regulatory fees come from the injected cost model; India DP charge applies once per
  symbol per session date.

Every mutation is persisted in SQLite, so a broker re-opened on the same file resumes exactly.
Re-processing an already processed session is a no-op; resubmitting the same order is a no-op.

Corporate actions (splits/bonuses, cash dividends, symbol changes) are applied explicitly via
``apply_split`` / ``apply_cash_dividend`` / ``rename_symbol`` (atomic, idempotent on a key, audited);
the app's settle step drives them from the data layer before each simulated open.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

from trading_system.core.clock import utc_now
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
from trading_system.core.quantity import (
    Quantity,
    as_quantity,
    floor_quantity,
    is_valid_quantity,
    quantity_json,
    split_quantity,
)

from .audit import AuditLog
from .costs import CostModel, cost_model_for
from .errors import (
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    OrderNotCancellableError,
    OrderRejectedError,
    UnknownOrderError,
)
from .rounding import floor_to_lot, is_on_tick, money, round_fill_price
from .safety import ensure_order_mode
from .serialization import canonical_json, instrument_from_dict, order_fingerprint, order_from_dict, order_to_dict

OPEN_STATUSES = (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED)
TERMINAL_STATUSES = (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED,
                     OrderStatus.EXPIRED)
BPS = Decimal("10000")


@dataclass(frozen=True)
class PriceBar:
    open: Decimal
    high: Decimal | None = None
    low: Decimal | None = None
    close: Decimal | None = None
    volume: int | None = None

    def __post_init__(self) -> None:
        if self.open <= 0:
            raise ValueError("PriceBar.open must be positive")


@dataclass(frozen=True)
class PaperOrderRecord:
    order: Order
    broker_order_id: str
    status: OrderStatus
    filled_quantity: Quantity
    reason: str | None


def paper_broker_order_id(client_order_id: str) -> str:
    return "paper-" + hashlib.sha256(client_order_id.encode()).hexdigest()[:16]


def _pnl(value: Decimal) -> str:
    # Cumulative realized P&L is kept unrounded (like the OMS ledger) and rounded to money only when read,
    # so per-fill cent rounding does not accumulate across partial sells.
    return str(value.quantize(Decimal("0.000001")))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL UNIQUE,
    broker_order_id TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL,
    order_json TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    filled_qty INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_id TEXT NOT NULL UNIQUE,
    client_order_id TEXT NOT NULL,
    broker_order_id TEXT NOT NULL,
    instrument_json TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price TEXT NOT NULL,
    fees TEXT NOT NULL,
    fee_items TEXT NOT NULL,
    filled_at TEXT NOT NULL,
    session_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY,
    instrument_json TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    avg_cost TEXT NOT NULL,
    realized_pnl TEXT NOT NULL DEFAULT '0'
);
CREATE TABLE IF NOT EXISTS marks (symbol TEXT PRIMARY KEY, price TEXT NOT NULL, as_of TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (session_key TEXT PRIMARY KEY, processed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dp_charged (symbol TEXT NOT NULL, session_date TEXT NOT NULL,
                                       PRIMARY KEY (symbol, session_date));
CREATE TABLE IF NOT EXISTS adjustments (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    symbol TEXT NOT NULL,
    new_symbol TEXT,
    effective TEXT NOT NULL,
    payload TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""


class PaperBroker:
    """Implements ``trading_system.core.interfaces.Broker`` without any network access."""

    SUPPORTED_MODES = (TradingMode.PAPER, TradingMode.SANDBOX, TradingMode.BACKTEST)

    def __init__(self, db_path: str | Path, *, market: Market, initial_cash: Decimal,
                 account_id: str = "paper", mode: TradingMode = TradingMode.PAPER,
                 currency: str | None = None, cost_model: CostModel | None = None,
                 max_participation: Decimal | None = None, audit: AuditLog | None = None,
                 clock: Callable[[], datetime] = utc_now) -> None:
        if mode is TradingMode.LIVE:
            raise LiveTradingNotAuthorizedError("PaperBroker can never run in LIVE mode.")
        if mode not in self.SUPPORTED_MODES:
            raise ValueError(f"Unsupported mode {mode.value}")
        if initial_cash < 0:
            raise ValueError("initial_cash must be non-negative")
        if max_participation is not None and not (Decimal("0") < max_participation <= Decimal("1")):
            raise ValueError("max_participation must be in (0, 1]")
        self.mode = mode
        self.market = market
        self.cost_model = cost_model or cost_model_for(market)
        self.currency = currency or self.cost_model.currency
        self.max_participation = max_participation
        self.audit = audit
        self._clock = clock
        self._lock = threading.RLock()
        path = str(db_path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30.0)
        self._conn.executescript(_SCHEMA)
        self.account_id = self._init_meta(account_id, initial_cash)

    # ------------------------------------------------------------------ infrastructure
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def _init_meta(self, account_id: str, initial_cash: Decimal) -> str:
        with self._tx() as conn:
            if self._meta("account_id") is None:
                for key, value in (("account_id", account_id), ("market", self.market.value),
                                   ("currency", self.currency), ("initial_cash", str(initial_cash)),
                                   ("cash", str(initial_cash)), ("mode", self.mode.value)):
                    conn.execute("INSERT INTO meta VALUES (?,?)", (key, value))
            else:
                if self._meta("market") != self.market.value or self._meta("currency") != self.currency:
                    raise ValueError("Existing paper ledger belongs to a different market/currency")
                if self._meta("mode") != self.mode.value:
                    raise ValueError(
                        f"Existing paper ledger was created in mode {self._meta('mode')}, "
                        f"not {self.mode.value}")
        stored = self._meta("account_id")
        if stored is None:
            raise RuntimeError("paper ledger metadata is missing account_id")
        return stored

    def _cash(self) -> Decimal:
        value = self._meta("cash")
        if value is None:
            raise RuntimeError("paper ledger metadata is missing cash")
        return Decimal(value)

    def _set_cash(self, conn: sqlite3.Connection, cash: Decimal) -> None:
        conn.execute("UPDATE meta SET value=? WHERE key='cash'", (str(cash),))

    def _audit(self, event: str, client_order_id: str | None = None, **payload: object) -> None:
        if self.audit is not None:
            self.audit.append(event, client_order_id=client_order_id, broker="paper",
                              mode=self.mode.value, account_id=self.account_id, **payload)

    def _position_qty(self, symbol: str) -> Quantity:
        row = self._conn.execute("SELECT quantity FROM positions WHERE symbol=?", (symbol,)).fetchone()
        return 0 if row is None else as_quantity(row[0])

    def _pending_sell_qty(self, symbol: str) -> Quantity:
        # Summed in Python (not SQL) so fractional quantities stay exact Decimals.
        total: Quantity = 0
        for order_json, filled in self._conn.execute(
                "SELECT order_json, filled_qty FROM orders WHERE symbol=? AND side=? AND status IN (?,?)",
                (symbol, Side.SELL.value, *(s.value for s in OPEN_STATUSES))):
            total += as_quantity(json.loads(order_json)["quantity"]) - as_quantity(filled)
        return as_quantity(total)

    # ------------------------------------------------------------------ Broker protocol
    def submit(self, order: Order) -> str:
        ensure_order_mode(order, self.mode)
        self._validate(order)
        fingerprint = order_fingerprint(order)
        with self._tx() as conn:
            row = conn.execute("SELECT fingerprint, broker_order_id FROM orders WHERE client_order_id=?",
                               (order.client_order_id,)).fetchone()
            if row is not None:
                if row[0] != fingerprint:
                    raise DuplicateOrderError(
                        f"client_order_id {order.client_order_id} reused with a different payload")
                return str(row[1])
            symbol = order.instrument.symbol
            if order.side is Side.SELL:
                available = self._position_qty(symbol) - self._pending_sell_qty(symbol)
                if order.quantity > available:
                    raise OrderRejectedError(
                        f"Sell {order.quantity} {symbol} exceeds available {available}; "
                        "short selling is not supported")
            broker_id = paper_broker_order_id(order.client_order_id)
            now = self._clock().isoformat()
            conn.execute(
                "INSERT INTO orders (client_order_id, broker_order_id, fingerprint, order_json, symbol,"
                " side, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (order.client_order_id, broker_id, fingerprint, canonical_json(order_to_dict(order)),
                 symbol, order.side.value, OrderStatus.SUBMITTED.value, order.created_at.isoformat(), now))
        self._audit("paper_submit", order.client_order_id, broker_order_id=broker_id,
                    order=order_to_dict(order))
        return broker_id

    def _validate(self, order: Order) -> None:
        inst = order.instrument
        if inst.market is not self.market:
            raise OrderRejectedError(f"{inst.symbol} is {inst.market.value}; broker is {self.market.value}")
        if inst.currency != self.currency:
            raise OrderRejectedError(f"{inst.symbol} currency {inst.currency} != {self.currency}")
        if order.quantity <= 0:
            raise OrderRejectedError("quantity must be positive")
        if not is_valid_quantity(order.quantity, inst):
            unit = f"step {inst.qty_step}" if inst.fractionable else f"lot {inst.lot_size}"
            raise OrderRejectedError(f"quantity {order.quantity} is not a multiple of {unit}")
        if order.order_type is OrderType.LIMIT:
            if order.limit_price is None or order.limit_price <= 0:
                raise OrderRejectedError("LIMIT order requires a positive limit_price")
            if not is_on_tick(order.limit_price, inst.tick_size):
                raise OrderRejectedError(f"limit {order.limit_price} not on tick {inst.tick_size}")
        elif order.limit_price is not None:
            raise OrderRejectedError(f"{order.order_type.value} order must not carry a limit_price")

    def cancel(self, client_order_id: str) -> None:
        with self._tx() as conn:
            record = self._record(client_order_id)
            if record.status is OrderStatus.CANCELLED:
                return
            if record.status in TERMINAL_STATUSES:
                raise OrderNotCancellableError(
                    f"{client_order_id} is {record.status.value}; cannot cancel")
            self._set_status(conn, client_order_id, OrderStatus.CANCELLED, "cancelled by client")
        self._audit("paper_cancel", client_order_id, filled_quantity=record.filled_quantity)

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        return self._record(client_order_id).status

    def get_fills(self, since: datetime) -> list[Fill]:
        rows = self._conn.execute(
            "SELECT client_order_id, broker_order_id, instrument_json, side, quantity, price, fees,"
            " filled_at FROM fills ORDER BY seq").fetchall()
        fills = [Fill(r[0], r[1], instrument_from_dict(json.loads(r[2])), Side(r[3]), as_quantity(r[4]),
                      Decimal(r[5]), Decimal(r[6]), datetime.fromisoformat(r[7])) for r in rows]
        return [f for f in fills if f.filled_at >= since]

    def get_account(self) -> AccountSnapshot:
        with self._lock:
            cash = self._cash()
            positions = self.positions()
            marks = self.marks()
        equity = cash + sum((Decimal(p.quantity) * marks.get(p.instrument.symbol, p.avg_cost)
                             for p in positions), Decimal("0"))
        return AccountSnapshot(self.account_id, self.mode, self.currency, cash, tuple(positions),
                               money(equity), self._clock())

    # ------------------------------------------------------------------ queries
    def _record(self, client_order_id: str) -> PaperOrderRecord:
        row = self._conn.execute(
            "SELECT order_json, broker_order_id, status, filled_qty, reason FROM orders "
            "WHERE client_order_id=?", (client_order_id,)).fetchone()
        if row is None:
            raise UnknownOrderError(client_order_id)
        return PaperOrderRecord(order_from_dict(json.loads(row[0])), row[1], OrderStatus(row[2]),
                                as_quantity(row[3]), row[4])

    def get_order(self, client_order_id: str) -> PaperOrderRecord:
        return self._record(client_order_id)

    def open_orders(self) -> list[PaperOrderRecord]:
        ids = [r[0] for r in self._conn.execute(
            "SELECT client_order_id FROM orders WHERE status IN (?,?) ORDER BY seq",
            tuple(s.value for s in OPEN_STATUSES))]
        return [self._record(cid) for cid in ids]

    def positions(self) -> list[Position]:
        rows = self._conn.execute(
            "SELECT instrument_json, quantity, avg_cost FROM positions WHERE quantity != 0 "
            "ORDER BY symbol").fetchall()
        return [Position(instrument_from_dict(json.loads(r[0])), as_quantity(r[1]), Decimal(r[2])) for r in rows]

    def marks(self) -> dict[str, Decimal]:
        return {r[0]: Decimal(r[1]) for r in self._conn.execute("SELECT symbol, price FROM marks")}

    def realized_pnl(self) -> dict[str, Decimal]:
        return {r[0]: money(Decimal(r[1])) for r in self._conn.execute(
            "SELECT symbol, realized_pnl FROM positions ORDER BY symbol")}

    # ------------------------------------------------------------------ simulation
    def _set_status(self, conn: sqlite3.Connection, client_order_id: str, status: OrderStatus,
                    reason: str | None = None, filled_qty: Quantity | None = None) -> None:
        conn.execute(
            "UPDATE orders SET status=?, updated_at=?, reason=COALESCE(?, reason),"
            " filled_qty=COALESCE(?, filled_qty) WHERE client_order_id=?",
            (status.value, self._clock().isoformat(), reason,
             None if filled_qty is None else quantity_json(filled_qty), client_order_id))

    def mark_to_market(self, prices: Mapping[str, Decimal], as_of: datetime) -> None:
        with self._tx() as conn:
            for symbol, price in sorted(prices.items()):
                conn.execute("INSERT OR REPLACE INTO marks VALUES (?,?,?)",
                             (symbol, str(price), as_of.isoformat()))

    def _fill_price(self, order: Order, bar: PriceBar) -> Decimal | None:
        slip = self.cost_model.slippage_bps(order.instrument, order.side) / BPS
        buy = order.side is Side.BUY
        if order.order_type in (OrderType.MARKET, OrderType.MOO):
            base = bar.open
            raw = base * (1 + slip) if buy else base * (1 - slip)
            # Slippage on a sub-tick-sized open must never floor a sell to a zero price.
            return max(round_fill_price(raw, order.instrument, order.side), order.instrument.tick_size)
        limit = order.limit_price
        if limit is None:
            raise RuntimeError(f"{order.order_type} order {order.client_order_id} has no limit price")
        if buy:
            if bar.open <= limit:
                base = bar.open
            elif bar.low is not None and bar.low <= limit:
                base = limit
            else:
                return None
            return min(round_fill_price(base * (1 + slip), order.instrument, order.side), limit)
        if bar.open >= limit:
            base = bar.open
        elif bar.high is not None and bar.high >= limit:
            base = limit
        else:
            return None
        return max(round_fill_price(base * (1 - slip), order.instrument, order.side), limit)

    def _participation_cap(self, order: Order, bar: PriceBar) -> int | None:
        if self.max_participation is None or bar.volume is None:
            return None
        cap = int((Decimal(bar.volume) * self.max_participation).to_integral_value(ROUND_FLOOR))
        return floor_to_lot(cap, order.instrument.lot_size)

    def process_session(self, as_of: datetime, bars: Mapping[str, PriceBar]) -> list[Fill]:
        """Fill eligible open orders at this session's prices. Idempotent per ``as_of``."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        session_key = as_of.isoformat()
        fills: list[Fill] = []
        events: list[tuple[str, str, dict[str, object]]] = []
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM sessions WHERE session_key=?", (session_key,)).fetchone():
                return []
            records = self.open_orders()
            # Sells first so their proceeds fund buys, then FIFO by submission sequence.
            records.sort(key=lambda r: 0 if r.order.side is Side.SELL else 1)
            cash = self._cash()
            for record in records:
                order = record.order
                bar = bars.get(order.instrument.symbol)
                if bar is None or order.created_at >= as_of:
                    continue
                price = self._fill_price(order, bar)
                if price is None:
                    continue
                remaining = as_quantity(order.quantity - record.filled_quantity)
                qty: Quantity = remaining
                cap = self._participation_cap(order, bar)
                if cap is not None:
                    qty = min(qty, floor_quantity(cap, order.instrument))
                symbol = order.instrument.symbol
                if order.side is Side.SELL:
                    qty = min(qty, self._position_qty(symbol))
                if qty <= 0:
                    continue
                session_date = as_of.date().isoformat()
                first_sell = conn.execute("SELECT 1 FROM dp_charged WHERE symbol=? AND session_date=?",
                                          (symbol, session_date)).fetchone() is None
                costs = self.cost_model.fees(order.instrument, order.side, qty, price,
                                             first_sell_today=first_sell,
                                             first_fill_of_order=record.filled_quantity == 0)
                notional = Decimal(qty) * price
                reason = None
                if order.side is Side.BUY and notional + costs.total > cash:
                    reason = f"insufficient cash: need {money(notional + costs.total)}, have {money(cash)}"
                elif order.side is Side.SELL and cash + notional < costs.total:
                    # Cash-only account: a sale whose fees exceed cash plus proceeds would go negative.
                    reason = (f"insufficient cash to cover sell fees: fees {money(costs.total)}, "
                              f"have {money(cash + notional)} incl. proceeds")
                if reason is not None:
                    status = OrderStatus.REJECTED if record.filled_quantity == 0 else OrderStatus.CANCELLED
                    self._set_status(conn, order.client_order_id, status, reason)
                    events.append(("paper_reject_at_fill", order.client_order_id,
                                   {"status": status.value, "reason": reason}))
                    continue
                if order.side is Side.SELL and costs.items.get("dp_charge", Decimal("0")) > 0:
                    conn.execute("INSERT OR IGNORE INTO dp_charged VALUES (?,?)", (symbol, session_date))
                cash = cash - notional - costs.total if order.side is Side.BUY else cash + notional - costs.total
                self._apply_position(conn, order.instrument, order.side, qty, price)
                filled = as_quantity(record.filled_quantity + qty)
                status = OrderStatus.FILLED if filled == order.quantity else OrderStatus.PARTIALLY_FILLED
                self._set_status(conn, order.client_order_id, status, filled_qty=filled)
                fill_id = hashlib.sha256(
                    f"{order.client_order_id}|{session_key}|{filled}".encode()).hexdigest()[:24]
                fill = Fill(order.client_order_id, record.broker_order_id, order.instrument, order.side,
                            qty, price, costs.total, as_of)
                conn.execute(
                    "INSERT INTO fills (fill_id, client_order_id, broker_order_id, instrument_json, side,"
                    " quantity, price, fees, fee_items, filled_at, session_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (fill_id, fill.client_order_id, fill.broker_order_id,
                     canonical_json(order.instrument), fill.side.value, quantity_json(qty), str(price),
                     str(costs.total),
                     canonical_json(dict(costs.items)), as_of.isoformat(), session_key))
                fills.append(fill)
                events.append(("paper_fill", order.client_order_id, {
                    "fill_id": fill_id, "quantity": quantity_json(qty), "price": price, "fees": costs.total,
                    "fee_items": dict(costs.items), "status": status.value}))
            self._set_cash(conn, cash)
            for symbol, bar in sorted(bars.items()):
                mark = bar.close if bar.close is not None else bar.open
                conn.execute("INSERT OR REPLACE INTO marks VALUES (?,?,?)", (symbol, str(mark), session_key))
            conn.execute("INSERT INTO sessions VALUES (?,?)", (session_key, self._clock().isoformat()))
        for event, cid, payload in events:
            self._audit(event, cid, session=session_key, **payload)
        return fills

    def _apply_position(self, conn: sqlite3.Connection, instrument: Instrument, side: Side, qty: Quantity,
                        price: Decimal) -> None:
        row = conn.execute("SELECT quantity, avg_cost, realized_pnl FROM positions WHERE symbol=?",
                           (instrument.symbol,)).fetchone()
        held, avg, realized = (0, Decimal("0"), Decimal("0")) if row is None else (
            as_quantity(row[0]), Decimal(row[1]), Decimal(row[2]))
        if side is Side.BUY:
            new_qty = as_quantity(held + qty)
            avg = ((avg * held) + (price * qty)) / new_qty
        else:
            new_qty = as_quantity(held - qty)
            realized += (price - avg) * qty
            if new_qty == 0:
                avg = Decimal("0")
        conn.execute(
            "INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?)",
            (instrument.symbol, canonical_json(instrument), quantity_json(new_qty),
             str(avg.quantize(Decimal("0.000001"))), _pnl(realized)))

    def expire_open_orders(self, reason: str = "session ended", *,
                           created_before: datetime | None = None) -> list[str]:
        """Expire every still-open order (e.g. DAY orders at end of session).

        With ``created_before``, only orders created strictly before that instant (i.e. orders that
        were eligible for the session just processed) are expired; later orders stay open.
        """
        expired: list[str] = []
        with self._tx() as conn:
            for record in self.open_orders():
                if created_before is not None and record.order.created_at >= created_before:
                    continue
                self._set_status(conn, record.order.client_order_id, OrderStatus.EXPIRED, reason)
                expired.append(record.order.client_order_id)
        for cid in expired:
            self._audit("paper_expire", cid, reason=reason)
        return expired

    # ------------------------------------------------------------------ corporate actions (paper only)
    # Real brokers apply splits, dividends and symbol changes themselves; the paper ledger must be
    # adjusted explicitly or a 1:2 split would look like a 50% loss. Every adjustment is atomic (one
    # SQLite transaction), idempotent on ``key`` and audited.

    def _has_adjustment(self, conn: sqlite3.Connection, key: str) -> bool:
        return conn.execute("SELECT 1 FROM adjustments WHERE key=?", (key,)).fetchone() is not None

    def _open_ids_for(self, symbol: str) -> list[str]:
        return [str(r[0]) for r in self._conn.execute(
            "SELECT client_order_id FROM orders WHERE symbol=? AND status IN (?,?) ORDER BY seq",
            (symbol, *(s.value for s in OPEN_STATUSES)))]

    def _record_adjustment(self, conn: sqlite3.Connection, key: str, kind: str, symbol: str, effective: date,
                           payload: dict[str, object], new_symbol: str | None = None) -> None:
        conn.execute("INSERT INTO adjustments (key, kind, symbol, new_symbol, effective, payload, applied_at)"
                     " VALUES (?,?,?,?,?,?,?)", (key, kind, symbol, new_symbol, effective.isoformat(),
                                                 canonical_json(payload), self._clock().isoformat()))

    def adjustment(self, key: str) -> dict[str, object] | None:
        row = self._conn.execute("SELECT payload FROM adjustments WHERE key=?", (key,)).fetchone()
        return None if row is None else dict(json.loads(row[0]))

    def adjustments(self) -> list[dict[str, object]]:
        return [dict(json.loads(r[0])) for r in self._conn.execute("SELECT payload FROM adjustments ORDER BY seq")]

    def rename_predecessors(self, symbol: str) -> list[str]:
        """Symbols migrated (directly or through a chain of renames) into ``symbol``; nearest first."""
        into: dict[str, list[str]] = {}
        for old, new in self._conn.execute(
                "SELECT symbol, new_symbol FROM adjustments WHERE kind='rename' ORDER BY seq DESC"):
            into.setdefault(str(new), []).append(str(old))
        out: list[str] = []
        todo = [symbol]
        while todo:
            for old in into.get(todo.pop(0), []):
                if old != symbol and old not in out:
                    out.append(old)
                    todo.append(old)
        return out

    def apply_split(self, key: str, symbol: str, ratio: Decimal, price: Decimal, *,
                    effective: date) -> dict[str, object] | None:
        """Apply a split / bonus (``ratio`` = shares after / shares before) to the paper position.

        Quantity becomes ``floor(quantity * ratio)``; the fractional remainder is paid out as
        cash-in-lieu at ``price`` (the ex-date close); ``avg_cost`` and the last mark are divided by
        ``ratio`` so equity is continuous. Open orders for ``symbol`` must be cancelled first.
        Returns the applied adjustment, or ``None`` if ``key`` was applied before.
        """
        if ratio <= 0 or price <= 0:
            raise ValueError("split ratio and cash-in-lieu price must be positive")
        with self._tx() as conn:
            if self._has_adjustment(conn, key):
                return None
            if self._open_ids_for(symbol):
                raise ValueError(f"cancel open orders for {symbol} before applying a split")
            row = conn.execute("SELECT instrument_json, quantity, avg_cost, realized_pnl FROM positions"
                               " WHERE symbol=?", (symbol,)).fetchone()
            qty, avg, realized = (0, Decimal("0"), Decimal("0")) if row is None else (
                as_quantity(row[1]), Decimal(row[2]), Decimal(row[3]))
            exact = Decimal(qty) * ratio
            # Whole-share holdings get cash-in-lieu for the fraction; fractional holdings keep it
            # (down to the instrument's qty_step).
            new_qty = split_quantity(qty, ratio, instrument_from_dict(json.loads(row[0]))) if row is not None \
                else 0
            fraction = exact - new_qty
            new_avg = (avg / ratio).quantize(Decimal("0.000001")) if new_qty else Decimal("0")
            cash_in_lieu = money(fraction * price)
            realized += cash_in_lieu - fraction * avg / ratio
            if row is not None:
                conn.execute("UPDATE positions SET quantity=?, avg_cost=?, realized_pnl=? WHERE symbol=?",
                             (quantity_json(new_qty), str(new_avg), _pnl(realized), symbol))
            mark = conn.execute("SELECT price FROM marks WHERE symbol=?", (symbol,)).fetchone()
            new_mark = None if mark is None else (Decimal(mark[0]) / ratio).quantize(Decimal("0.000001"))
            if new_mark is not None:
                conn.execute("UPDATE marks SET price=? WHERE symbol=?", (str(new_mark), symbol))
            cash = self._cash() + cash_in_lieu
            self._set_cash(conn, cash)
            payload: dict[str, object] = {
                "key": key, "kind": "split", "symbol": symbol, "effective": effective.isoformat(),
                "ratio": str(ratio), "old_quantity": quantity_json(qty), "new_quantity": quantity_json(new_qty),
                "old_avg_cost": str(avg),
                "new_avg_cost": str(new_avg), "fraction": str(fraction), "cash_in_lieu": str(cash_in_lieu),
                "cash_in_lieu_price": str(price), "new_mark": None if new_mark is None else str(new_mark)}
            self._record_adjustment(conn, key, "split", symbol, effective, payload)
        self._audit("paper_corporate_action", None, adjustment=payload)
        return payload

    def apply_cash_dividend(self, key: str, symbol: str, amount_per_share: Decimal, *,
                            effective: date) -> dict[str, object] | None:
        """Credit ``quantity * amount_per_share`` (gross; withholding/dividend tax not modelled)."""
        if amount_per_share <= 0:
            raise ValueError("dividend amount must be positive")
        with self._tx() as conn:
            if self._has_adjustment(conn, key):
                return None
            qty = self._position_qty(symbol)
            credit = money(Decimal(qty) * amount_per_share)
            self._set_cash(conn, self._cash() + credit)
            payload: dict[str, object] = {
                "key": key, "kind": "dividend", "symbol": symbol, "effective": effective.isoformat(),
                "quantity": quantity_json(qty), "amount_per_share": str(amount_per_share), "credit": str(credit),
                "note": "gross cash dividend; taxes not modelled"}
            self._record_adjustment(conn, key, "dividend", symbol, effective, payload)
        self._audit("paper_corporate_action", None, adjustment=payload)
        return payload

    def rename_symbol(self, key: str, old: str, new: Instrument, *, effective: date) -> dict[str, object] | None:
        """Move the ``old`` position (quantity, cost, realized P&L) and its mark to ``new``.

        Open orders for ``old`` must be cancelled first (they would never trade under the old symbol).
        """
        if new.market is not self.market or new.currency != self.currency:
            raise ValueError(f"{new.symbol} is not a {self.market.value}/{self.currency} instrument")
        with self._tx() as conn:
            if self._has_adjustment(conn, key):
                return None
            if self._open_ids_for(old):
                raise ValueError(f"cancel open orders for {old} before migrating it to {new.symbol}")
            opened = self.position_opened_on(old)
            row = conn.execute("SELECT quantity, avg_cost, realized_pnl FROM positions WHERE symbol=?",
                               (old,)).fetchone()
            qty = 0 if row is None else as_quantity(row[0])
            if row is not None:
                existing = conn.execute("SELECT quantity, avg_cost, realized_pnl FROM positions WHERE symbol=?",
                                        (new.symbol,)).fetchone()
                q2, a2, r2 = (0, Decimal("0"), Decimal("0")) if existing is None else (
                    as_quantity(existing[0]), Decimal(existing[1]), Decimal(existing[2]))
                total = as_quantity(qty + q2)
                avg = ((Decimal(row[1]) * qty + a2 * q2) / total).quantize(Decimal("0.000001")) if total else \
                    Decimal("0")
                conn.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?)",
                             (new.symbol, canonical_json(new), quantity_json(total), str(avg),
                              _pnl(Decimal(row[2]) + r2)))
                conn.execute("DELETE FROM positions WHERE symbol=?", (old,))
            mark = conn.execute("SELECT price, as_of FROM marks WHERE symbol=?", (old,)).fetchone()
            if mark is not None:
                conn.execute("INSERT OR IGNORE INTO marks VALUES (?,?,?)", (new.symbol, mark[0], mark[1]))
                conn.execute("DELETE FROM marks WHERE symbol=?", (old,))
            payload: dict[str, object] = {
                "key": key, "kind": "rename", "symbol": old, "new_symbol": new.symbol,
                "effective": effective.isoformat(), "quantity": quantity_json(qty),
                "opened_on": None if opened is None else opened.isoformat()}
            self._record_adjustment(conn, key, "rename", old, effective, payload, new_symbol=new.symbol)
        self._audit("paper_corporate_action", None, adjustment=payload)
        return payload

    def position_opened_on(self, symbol: str) -> date | None:
        """Session date the current holding streak in ``symbol`` began (fills, splits and renames)."""
        events: list[tuple[date, int, int, Quantity]] = []  # (day, order, seq, delta)
        for seq, inst_json, side, qty, filled_at in self._conn.execute(
                "SELECT seq, instrument_json, side, quantity, filled_at FROM fills ORDER BY seq"):
            if json.loads(inst_json).get("symbol") != symbol:
                continue
            delta = as_quantity(qty) if side == Side.BUY.value else -as_quantity(qty)
            events.append((datetime.fromisoformat(filled_at).date(), 1, int(seq), delta))
        for seq, kind, old, new_symbol, effective, payload in self._conn.execute(
                "SELECT seq, kind, symbol, new_symbol, effective, payload FROM adjustments ORDER BY seq"):
            data = json.loads(payload)
            day = date.fromisoformat(effective)
            if kind == "rename" and new_symbol == symbol:  # the streak continues from the old symbol
                started = data.get("opened_on")
                events.append((date.fromisoformat(started) if started else day, 0, int(seq),
                               as_quantity(data.get("quantity", 0))))
            elif kind == "rename" and old == symbol:
                events.append((day, 0, int(seq), -as_quantity(data.get("quantity", 0))))
            elif kind == "split" and old == symbol:
                events.append((day, 0, int(seq), as_quantity(data["new_quantity"]) - as_quantity(data["old_quantity"])))
        held: Quantity = 0
        opened = None
        for day, _, _, delta in sorted(events):
            if held <= 0 < held + delta:
                opened = day
            held += delta
        return opened if held > 0 else None

    def close(self) -> None:
        self._conn.close()
