"""SQLite persistence for OMS orders, lifecycle events, fills, the internal ledger and runs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from trading_system.core.clock import utc_now
from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Order,
    OrderStatus,
    Position,
    Side,
)
from trading_system.core.quantity import Quantity, as_quantity, quantity_json, split_quantity

from ..broker.serialization import (
    canonical_json,
    instrument_from_dict,
    order_from_dict,
    order_to_dict,
)
from .state import OPEN, check_transition

ZERO = Decimal("0")


@dataclass(frozen=True)
class OmsOrder:
    order: Order
    status: OrderStatus
    broker_order_id: str | None
    filled_quantity: Quantity
    avg_fill_price: Decimal | None
    attempts: int
    last_error: str | None
    reasons: tuple[str, ...]
    created_at: datetime
    updated_at: datetime

    @property
    def client_order_id(self) -> str:
        return self.order.client_order_id

    @property
    def remaining(self) -> Quantity:
        return as_quantity(self.order.quantity - self.filled_quantity)


@dataclass(frozen=True)
class LedgerFill:
    fill_key: str
    fill: Fill
    realized_pnl: Decimal


@dataclass(frozen=True)
class OrderEvent:
    client_order_id: str
    from_status: OrderStatus | None
    to_status: OrderStatus
    at: datetime
    detail: str | None


def fill_key(fill: Fill, occurrence: int = 0) -> str:
    """Identity of a broker fill. ``occurrence`` distinguishes genuinely identical trades (same
    order, timestamp, side, qty and price - common in an auction) returned in one batch."""
    raw = (f"{fill.client_order_id}|{fill.broker_order_id}|{fill.filled_at.isoformat()}|"
           f"{fill.side.value}|{fill.quantity}|{fill.price}")
    base = hashlib.sha256(raw.encode()).hexdigest()[:32]
    return base if occurrence == 0 else f"{base}#{occurrence}"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL UNIQUE,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    order_json TEXT NOT NULL,
    status TEXT NOT NULL,
    broker_order_id TEXT,
    filled_qty INTEGER NOT NULL DEFAULT 0,
    avg_fill_price TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    at TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_key TEXT NOT NULL UNIQUE,
    client_order_id TEXT NOT NULL,
    broker_order_id TEXT NOT NULL,
    instrument_json TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price TEXT NOT NULL,
    fees TEXT NOT NULL,
    filled_at TEXT NOT NULL,
    realized_pnl TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_positions (
    symbol TEXT PRIMARY KEY,
    instrument_json TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    avg_cost TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    strategy_id TEXT NOT NULL,
    as_of TEXT NOT NULL,
    plan_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, as_of)
);
CREATE TABLE IF NOT EXISTS reconciliations (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS withdrawals (
    client_order_id TEXT PRIMARY KEY,
    target_status TEXT NOT NULL,
    detail TEXT NOT NULL,
    requested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_adjustments (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    symbol TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""


class OmsStore:
    def __init__(self, path: str | Path = ":memory:", *,
                 clock: Callable[[], datetime] = utc_now) -> None:
        location = str(path)
        if location != ":memory:":
            Path(location).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(location, check_same_thread=False, isolation_level=None, timeout=30.0)
        self._conn.executescript(_SCHEMA)
        self._lock = threading.RLock()
        self._clock = clock

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ orders
    def _row_to_order(self, row: sqlite3.Row | tuple[object, ...]) -> OmsOrder:
        (order_json, status, broker_id, filled, avg, attempts, err, reasons, created, updated) = row
        return OmsOrder(
            order=order_from_dict(json.loads(str(order_json))), status=OrderStatus(str(status)),
            broker_order_id=None if broker_id is None else str(broker_id), filled_quantity=as_quantity(filled),
            avg_fill_price=None if avg is None else Decimal(str(avg)), attempts=int(str(attempts)),
            last_error=None if err is None else str(err), reasons=tuple(json.loads(str(reasons))),
            created_at=datetime.fromisoformat(str(created)), updated_at=datetime.fromisoformat(str(updated)))

    # Constant column list; interpolating it into SQL is safe (all values are bound parameters).
    _COLS = ("order_json, status, broker_order_id, filled_qty, avg_fill_price, attempts, last_error, "
             "reasons_json, created_at, updated_at")

    def get(self, client_order_id: str) -> OmsOrder | None:
        row = self._conn.execute(f"SELECT {self._COLS} FROM orders WHERE client_order_id=?",  # noqa: S608 - constant column list
                                 (client_order_id,)).fetchone()
        return None if row is None else self._row_to_order(row)

    def require(self, client_order_id: str) -> OmsOrder:
        record = self.get(client_order_id)
        if record is None:
            raise KeyError(f"Unknown OMS order {client_order_id}")
        return record

    def orders(self, statuses: frozenset[OrderStatus] | None = None,
               strategy_id: str | None = None) -> list[OmsOrder]:
        rows = self._conn.execute(f"SELECT {self._COLS}, strategy_id FROM orders ORDER BY seq").fetchall()  # noqa: S608
        result = []
        for row in rows:
            record = self._row_to_order(row[:-1])
            if statuses is not None and record.status not in statuses:
                continue
            if strategy_id is not None and row[-1] != strategy_id:
                continue
            result.append(record)
        return result

    def open_orders(self) -> list[OmsOrder]:
        return self.orders(OPEN)

    def insert(self, order: Order) -> OmsOrder:
        now = self._clock().isoformat()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO orders (client_order_id, strategy_id, symbol, order_json, status, created_at,"
                " updated_at) VALUES (?,?,?,?,?,?,?)",
                (order.client_order_id, order.strategy_id, order.instrument.symbol,
                 canonical_json(order_to_dict(order)), OrderStatus.NEW.value, now, now))
            conn.execute("INSERT INTO order_events (client_order_id, from_status, to_status, at, detail)"
                         " VALUES (?,?,?,?,?)", (order.client_order_id, None, OrderStatus.NEW.value, now,
                                                 "created"))
        return self.require(order.client_order_id)

    def replace_order(self, order: Order, detail: str) -> OmsOrder:
        """Replace the payload of a NEW (never submitted) order, e.g. a risk-adjusted quantity."""
        current = self.require(order.client_order_id)
        if current.status is not OrderStatus.NEW:
            raise ValueError("Only NEW orders can be amended before submission")
        with self.transaction() as conn:
            conn.execute("UPDATE orders SET order_json=?, updated_at=? WHERE client_order_id=?",
                         (canonical_json(order_to_dict(order)), self._clock().isoformat(),
                          order.client_order_id))
            conn.execute("INSERT INTO order_events (client_order_id, from_status, to_status, at, detail)"
                         " VALUES (?,?,?,?,?)", (order.client_order_id, OrderStatus.NEW.value,
                                                 OrderStatus.NEW.value, self._clock().isoformat(), detail))
        return self.require(order.client_order_id)

    def transition(self, client_order_id: str, target: OrderStatus, *, detail: str | None = None,
                   broker_order_id: str | None = None, reasons: tuple[str, ...] | None = None) -> bool:
        """Persist a legal state change; return False when already in ``target``."""
        with self.transaction() as conn:
            current = self.require(client_order_id)
            changed = check_transition(current.status, target)
            now = self._clock().isoformat()
            conn.execute(
                "UPDATE orders SET status=?, broker_order_id=COALESCE(?, broker_order_id),"
                " reasons_json=COALESCE(?, reasons_json), updated_at=? WHERE client_order_id=?",
                (target.value, broker_order_id, None if reasons is None else json.dumps(list(reasons)),
                 now, client_order_id))
            if changed:
                conn.execute(
                    "INSERT INTO order_events (client_order_id, from_status, to_status, at, detail)"
                    " VALUES (?,?,?,?,?)", (client_order_id, current.status.value, target.value, now, detail))
        return changed

    def record_attempt(self, client_order_id: str, error: str | None) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE orders SET attempts=attempts+1, last_error=?, updated_at=?"
                         " WHERE client_order_id=?", (error, self._clock().isoformat(), client_order_id))

    def set_error(self, client_order_id: str, error: str | None) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE orders SET last_error=? WHERE client_order_id=?", (error, client_order_id))

    def request_withdrawal(self, client_order_id: str, target: OrderStatus, detail: str) -> None:
        """Durably record that a NEW order must never be (re)sent; first request wins."""
        with self.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO withdrawals VALUES (?,?,?,?)",
                         (client_order_id, target.value, detail, self._clock().isoformat()))

    def withdrawal(self, client_order_id: str) -> tuple[OrderStatus, str] | None:
        row = self._conn.execute("SELECT target_status, detail FROM withdrawals WHERE client_order_id=?",
                                 (client_order_id,)).fetchone()
        return None if row is None else (OrderStatus(row[0]), str(row[1]))

    def events(self, client_order_id: str | None = None) -> list[OrderEvent]:
        query = "SELECT client_order_id, from_status, to_status, at, detail FROM order_events"
        params: tuple[str, ...] = ()
        if client_order_id is not None:
            query += " WHERE client_order_id=?"
            params = (client_order_id,)
        rows = self._conn.execute(query + " ORDER BY seq", params).fetchall()
        return [OrderEvent(r[0], None if r[1] is None else OrderStatus(r[1]), OrderStatus(r[2]),
                           datetime.fromisoformat(r[3]), r[4]) for r in rows]

    # ------------------------------------------------------------------ runs
    def get_run(self, strategy_id: str, as_of: str) -> str | None:
        row = self._conn.execute("SELECT plan_hash FROM runs WHERE strategy_id=? AND as_of=?",
                                 (strategy_id, as_of)).fetchone()
        return None if row is None else str(row[0])

    def save_run(self, strategy_id: str, as_of: str, plan_hash: str) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO runs VALUES (?,?,?,?)",
                         (strategy_id, as_of, plan_hash, self._clock().isoformat()))

    # ------------------------------------------------------------------ ledger
    def meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM ledger_meta WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES (?,?)", (key, value))

    def ledger_seeded(self) -> bool:
        return self.meta("cash") is not None

    def seed_ledger(self, account: AccountSnapshot) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM ledger_positions")
            for p in account.positions:
                if p.quantity:
                    conn.execute("INSERT INTO ledger_positions VALUES (?,?,?,?)",
                                 (p.instrument.symbol, canonical_json(p.instrument), quantity_json(p.quantity),
                                  str(p.avg_cost)))
            for key, value in (("cash", str(account.cash)), ("currency", account.currency),
                               ("seeded_at", account.as_of.isoformat()), ("account_id", account.account_id)):
                conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES (?,?)", (key, value))

    def ledger_cash(self) -> Decimal:
        value = self.meta("cash")
        return ZERO if value is None else Decimal(value)

    def ledger_positions(self) -> list[Position]:
        rows = self._conn.execute("SELECT instrument_json, quantity, avg_cost FROM ledger_positions"
                                  " WHERE quantity != 0 ORDER BY symbol").fetchall()
        return [Position(instrument_from_dict(json.loads(r[0])), as_quantity(r[1]), Decimal(r[2])) for r in rows]

    def has_fill(self, key: str) -> bool:
        return self._conn.execute("SELECT 1 FROM fills WHERE fill_key=?", (key,)).fetchone() is not None

    def apply_fill(self, fill: Fill, occurrence: int = 0) -> LedgerFill | None:
        """Book a broker fill into the ledger and its order; idempotent on the fill key."""
        key = fill_key(fill, occurrence)
        with self.transaction() as conn:
            if self.has_fill(key):
                return None
            record = self.require(fill.client_order_id)
            symbol = fill.instrument.symbol
            row = conn.execute("SELECT quantity, avg_cost, instrument_json FROM ledger_positions"
                               " WHERE symbol=?", (symbol,)).fetchone()
            held, avg = (0, ZERO) if row is None else (as_quantity(row[0]), Decimal(row[1]))
            # Like the paper broker, a fractional fill makes the stored instrument fractionable (splits then
            # keep fractions identically in both books).
            instrument: Instrument = (fill.instrument if row is None or fill.instrument.fractionable
                                      else instrument_from_dict(json.loads(row[2])))
            notional = Decimal(fill.quantity) * fill.price
            cash = self.ledger_cash()
            realized = ZERO
            if fill.side is Side.BUY:
                new_qty = as_quantity(held + fill.quantity)
                avg = (avg * held + notional) / new_qty if new_qty else ZERO
                cash -= notional + fill.fees
            else:
                new_qty = as_quantity(held - fill.quantity)
                realized = (fill.price - avg) * fill.quantity
                cash += notional - fill.fees
                if new_qty == 0:
                    avg = ZERO
            conn.execute("INSERT OR REPLACE INTO ledger_positions VALUES (?,?,?,?)",
                         (symbol, canonical_json(instrument), quantity_json(new_qty),
                          str(avg.quantize(Decimal("0.000001")))))
            conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES ('cash', ?)", (str(cash),))
            filled = as_quantity(record.filled_quantity + fill.quantity)
            prev_avg = record.avg_fill_price or ZERO
            new_avg = (prev_avg * record.filled_quantity + notional) / filled
            conn.execute("UPDATE orders SET filled_qty=?, avg_fill_price=?, updated_at=? WHERE client_order_id=?",
                         (quantity_json(filled), str(new_avg.quantize(Decimal("0.000001"))), self._clock().isoformat(),
                          fill.client_order_id))
            conn.execute(
                "INSERT INTO fills (fill_key, client_order_id, broker_order_id, instrument_json, side, quantity,"
                " price, fees, filled_at, realized_pnl, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (key, fill.client_order_id, fill.broker_order_id, canonical_json(fill.instrument),
                 fill.side.value, quantity_json(fill.quantity), str(fill.price), str(fill.fees),
                 fill.filled_at.isoformat(),
                 str(realized), self._clock().isoformat()))
        return LedgerFill(key, replace(fill), realized)

    def fills(self) -> list[LedgerFill]:
        rows = self._conn.execute(
            "SELECT fill_key, client_order_id, broker_order_id, instrument_json, side, quantity, price, fees,"
            " filled_at, realized_pnl FROM fills ORDER BY seq").fetchall()
        return [LedgerFill(r[0], Fill(r[1], r[2], instrument_from_dict(json.loads(r[3])), Side(r[4]), as_quantity(r[5]),
                                      Decimal(r[6]), Decimal(r[7]), datetime.fromisoformat(r[8])),
                           Decimal(r[9])) for r in rows]

    # ------------------------------------------------------------------ corporate-action adjustments
    # Explicit, audited ledger adjustments mirroring what a broker does for splits/bonuses, cash
    # dividends and symbol changes. Each is one transaction, idempotent on ``key``; the
    # ``ledger_adjustments`` row is the durable audit record.

    def has_adjustment(self, key: str) -> bool:
        return self._conn.execute("SELECT 1 FROM ledger_adjustments WHERE key=?", (key,)).fetchone() is not None

    def adjustments(self) -> list[dict[str, object]]:
        return [dict(json.loads(r[0])) for r in
                self._conn.execute("SELECT payload_json FROM ledger_adjustments ORDER BY seq")]

    def _record_adjustment(self, conn: sqlite3.Connection, key: str, kind: str, symbol: str,
                           payload: dict[str, object]) -> None:
        conn.execute("INSERT INTO ledger_adjustments (key, kind, symbol, payload_json, applied_at) VALUES (?,?,?,?,?)",
                     (key, kind, symbol, canonical_json(payload), self._clock().isoformat()))

    def apply_split(self, key: str, symbol: str, ratio: Decimal, price: Decimal) -> dict[str, object] | None:
        """``quantity -> floor(quantity * ratio)``, ``avg_cost / ratio``, cash-in-lieu of the fraction at ``price``."""
        if ratio <= 0 or price <= 0:
            raise ValueError("split ratio and cash-in-lieu price must be positive")
        with self.transaction() as conn:
            if self.has_adjustment(key):
                return None
            row = conn.execute("SELECT quantity, avg_cost, instrument_json FROM ledger_positions WHERE symbol=?",
                               (symbol,)).fetchone()
            qty, avg = (0, ZERO) if row is None else (as_quantity(row[0]), Decimal(row[1]))
            exact = Decimal(qty) * ratio
            # Whole-share holdings: floor + cash-in-lieu; fractional holdings keep the fraction (to qty_step).
            new_qty = 0 if row is None else split_quantity(qty, ratio, instrument_from_dict(json.loads(row[2])))
            cash_in_lieu = (exact - new_qty) * price
            cash_in_lieu = cash_in_lieu.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            new_avg = (avg / ratio).quantize(Decimal("0.000001")) if new_qty else ZERO
            if row is not None:
                conn.execute("UPDATE ledger_positions SET quantity=?, avg_cost=? WHERE symbol=?",
                             (quantity_json(new_qty), str(new_avg), symbol))
            conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES ('cash', ?)",
                         (str(self.ledger_cash() + cash_in_lieu),))
            payload: dict[str, object] = {"key": key, "kind": "split", "symbol": symbol, "ratio": str(ratio),
                                          "old_quantity": quantity_json(qty), "new_quantity": quantity_json(new_qty),
                                          "old_avg_cost": str(avg),
                                          "new_avg_cost": str(new_avg), "cash_in_lieu": str(cash_in_lieu)}
            self._record_adjustment(conn, key, "split", symbol, payload)
        return payload

    def apply_cash_credit(self, key: str, symbol: str, amount_per_share: Decimal) -> dict[str, object] | None:
        """Cash dividend: credit ``quantity * amount_per_share`` (gross) to the ledger cash."""
        with self.transaction() as conn:
            if self.has_adjustment(key):
                return None
            row = conn.execute("SELECT quantity FROM ledger_positions WHERE symbol=?", (symbol,)).fetchone()
            qty = 0 if row is None else as_quantity(row[0])
            credit = (Decimal(qty) * amount_per_share).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES ('cash', ?)", (str(self.ledger_cash() + credit),))
            payload: dict[str, object] = {"key": key, "kind": "dividend", "symbol": symbol,
                                          "quantity": quantity_json(qty), "amount_per_share": str(amount_per_share),
                                          "credit": str(credit)}
            self._record_adjustment(conn, key, "dividend", symbol, payload)
        return payload

    def apply_cash_adjustment(self, key: str, amount: Decimal, *, reason: str,
                              detail: dict[str, object] | None = None) -> dict[str, object] | None:
        """Add ``amount`` to the ledger cash (``kind = cash_sync``); idempotent on ``key``."""
        with self.transaction() as conn:
            if self.has_adjustment(key):
                return None
            before = self.ledger_cash()
            after = before + amount
            conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES ('cash', ?)", (str(after),))
            payload: dict[str, object] = {"key": key, "kind": "cash_sync", "symbol": "", "amount": str(amount),
                                          "cash_before": str(before), "cash_after": str(after), "reason": reason,
                                          **(detail or {})}
            self._record_adjustment(conn, key, "cash_sync", "", payload)
        return payload

    def rename_position(self, key: str, old: str, new: Instrument) -> dict[str, object] | None:
        """Move the ledger position ``old`` to ``new`` (merging if ``new`` is already held)."""
        with self.transaction() as conn:
            if self.has_adjustment(key):
                return None
            row = conn.execute("SELECT quantity, avg_cost FROM ledger_positions WHERE symbol=?", (old,)).fetchone()
            qty = 0 if row is None else as_quantity(row[0])
            if row is not None:
                existing = conn.execute("SELECT quantity, avg_cost FROM ledger_positions WHERE symbol=?",
                                        (new.symbol,)).fetchone()
                q2, a2 = (0, ZERO) if existing is None else (as_quantity(existing[0]), Decimal(existing[1]))
                total = as_quantity(qty + q2)
                avg = ((Decimal(row[1]) * qty + a2 * q2) / total).quantize(Decimal("0.000001")) if total else ZERO
                conn.execute("INSERT OR REPLACE INTO ledger_positions VALUES (?,?,?,?)",
                             (new.symbol, canonical_json(new), quantity_json(total), str(avg)))
                conn.execute("DELETE FROM ledger_positions WHERE symbol=?", (old,))
            payload: dict[str, object] = {"key": key, "kind": "rename", "symbol": old, "new_symbol": new.symbol,
                                          "quantity": quantity_json(qty)}
            self._record_adjustment(conn, key, "rename", old, payload)
        return payload

    # ------------------------------------------------------------------ reconciliation history
    def save_reconciliation(self, at: datetime, ok: bool, report: dict[str, object]) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO reconciliations (at, ok, report_json) VALUES (?,?,?)",
                         (at.isoformat(), int(ok), canonical_json(report)))

    def reconciliations(self) -> list[dict[str, object]]:
        rows = self._conn.execute("SELECT report_json FROM reconciliations ORDER BY seq").fetchall()
        return [json.loads(r[0]) for r in rows]
