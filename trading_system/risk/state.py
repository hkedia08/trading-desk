"""Persistent risk-engine state: approved orders, reservations, HWM and equity history."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from trading_system.core.quantity import Quantity, as_quantity

from ._io import atomic_write_json, to_jsonable

STATE_VERSION = 1


class RiskStateError(RuntimeError):
    """Raised when persisted risk state is unreadable; callers must fail closed."""


@dataclass
class OrderRecord:
    client_order_id: str
    strategy_id: str
    market: str
    symbol: str
    side: str
    quantity: Quantity
    order_type: str
    limit_price: Decimal | None
    approved_at: datetime
    trading_day: date
    notional: Decimal
    est_cost: Decimal
    fingerprint: str
    filled_quantity: Quantity = 0
    open: bool = True
    fill_keys: list[str] = field(default_factory=list)

    @property
    def remaining(self) -> Quantity:
        return as_quantity(max(0, self.quantity - self.filled_quantity)) if self.open else 0

    @property
    def instrument_key(self) -> str:
        return f"{self.market}:{self.symbol}"

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> OrderRecord:
        return cls(
            client_order_id=data["client_order_id"], strategy_id=data["strategy_id"],
            market=data["market"], symbol=data["symbol"], side=data["side"],
            quantity=as_quantity(data["quantity"]), order_type=data["order_type"],
            limit_price=Decimal(data["limit_price"]) if data.get("limit_price") is not None else None,
            approved_at=datetime.fromisoformat(data["approved_at"]),
            trading_day=date.fromisoformat(data["trading_day"]),
            notional=Decimal(data["notional"]), est_cost=Decimal(data["est_cost"]),
            fingerprint=data["fingerprint"], filled_quantity=as_quantity(data.get("filled_quantity", 0)),
            open=bool(data.get("open", True)), fill_keys=[str(k) for k in data.get("fill_keys", [])],
        )


@dataclass
class AccountState:
    high_water_mark: Decimal | None = None
    high_water_mark_at: str | None = None
    sod_day: date | None = None
    sod_equity: Decimal | None = None
    sod_source: str | None = None
    loss_breached_day: date | None = None
    equity_history: dict[date, Decimal] = field(default_factory=dict)
    orders: dict[str, OrderRecord] = field(default_factory=dict)
    strategy_books: dict[str, dict[str, Quantity]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> AccountState:
        return cls(
            high_water_mark=Decimal(data["high_water_mark"]) if data.get("high_water_mark") is not None else None,
            high_water_mark_at=data.get("high_water_mark_at"),
            sod_day=date.fromisoformat(data["sod_day"]) if data.get("sod_day") else None,
            sod_equity=Decimal(data["sod_equity"]) if data.get("sod_equity") is not None else None,
            sod_source=data.get("sod_source"),
            loss_breached_day=(date.fromisoformat(data["loss_breached_day"])
                               if data.get("loss_breached_day") else None),
            equity_history={date.fromisoformat(k): Decimal(v) for k, v in data.get("equity_history", {}).items()},
            orders={k: OrderRecord.from_json(v) for k, v in data.get("orders", {}).items()},
            strategy_books={s: {k: as_quantity(q) for k, q in book.items()}
                            for s, book in data.get("strategy_books", {}).items()},
        )

    def book_quantity(self, strategy_id: str, instrument_key: str) -> Quantity:
        return self.strategy_books.get(strategy_id, {}).get(instrument_key, 0)


@dataclass
class RiskState:
    accounts: dict[str, AccountState] = field(default_factory=dict)
    audit_seq: int = 0
    pending: str | None = None

    def account(self, account_id: str) -> AccountState:
        return self.accounts.setdefault(account_id, AccountState())

    def to_json(self) -> dict[str, Any]:
        return {"version": STATE_VERSION, "audit_seq": self.audit_seq, "pending": self.pending,
                "accounts": to_jsonable(self.accounts)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> RiskState:
        if data.get("version") != STATE_VERSION:
            raise RiskStateError(f"unsupported risk state version {data.get('version')!r}")
        return cls(accounts={k: AccountState.from_json(v) for k, v in data.get("accounts", {}).items()},
                   audit_seq=int(data.get("audit_seq", 0)), pending=data.get("pending"))


class RiskStateStore:
    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path is not None else None

    def load(self) -> RiskState:
        if self.path is None or not self.path.exists():
            return RiskState()
        try:
            return RiskState.from_json(json.loads(self.path.read_text(encoding="utf-8")))
        except RiskStateError:
            raise
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise RiskStateError(f"risk state {self.path} is unreadable: {exc}") from exc

    @property
    def exists(self) -> bool:
        return self.path is not None and self.path.exists()

    def save(self, state: RiskState) -> None:
        if self.path is not None:
            atomic_write_json(self.path, state.to_json())
