"""Reconciliation of broker positions/cash against the OMS internal ledger."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from trading_system.core.models import AccountSnapshot, Position
from trading_system.core.quantity import Quantity, as_quantity

from ..broker.serialization import to_jsonable


@dataclass(frozen=True)
class PositionDiscrepancy:
    symbol: str
    broker_quantity: Quantity
    ledger_quantity: Quantity
    broker_avg_cost: Decimal | None
    ledger_avg_cost: Decimal | None

    @property
    def difference(self) -> Quantity:
        return as_quantity(self.broker_quantity - self.ledger_quantity)


@dataclass(frozen=True)
class ReconciliationReport:
    as_of: datetime
    account_id: str
    currency: str
    broker_cash: Decimal
    ledger_cash: Decimal
    cash_tolerance: Decimal
    position_discrepancies: tuple[PositionDiscrepancy, ...]
    matched_symbols: tuple[str, ...]
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def cash_difference(self) -> Decimal:
        return self.broker_cash - self.ledger_cash

    @property
    def cash_ok(self) -> bool:
        return abs(self.cash_difference) <= self.cash_tolerance

    @property
    def ok(self) -> bool:
        return self.cash_ok and not self.position_discrepancies

    def to_dict(self) -> dict[str, object]:
        return {
            "as_of": to_jsonable(self.as_of), "account_id": self.account_id, "currency": self.currency,
            "ok": self.ok, "cash_ok": self.cash_ok, "broker_cash": str(self.broker_cash),
            "ledger_cash": str(self.ledger_cash), "cash_difference": str(self.cash_difference),
            "cash_tolerance": str(self.cash_tolerance), "matched_symbols": list(self.matched_symbols),
            "position_discrepancies": [
                {**to_jsonable(d), "difference": d.difference} for d in self.position_discrepancies],
            "notes": list(self.notes),
        }

    def to_markdown(self) -> str:
        lines = [f"### Reconciliation {'OK' if self.ok else 'MISMATCH'} ({self.as_of.isoformat()})",
                 "", f"Cash broker {self.broker_cash} vs ledger {self.ledger_cash} "
                 f"(diff {self.cash_difference}, tolerance {self.cash_tolerance}) "
                 f"-> {'ok' if self.cash_ok else 'MISMATCH'}", ""]
        if self.position_discrepancies:
            lines += ["| Symbol | Broker qty | Ledger qty | Diff |", "|---|---:|---:|---:|"]
            lines += [f"| {d.symbol} | {d.broker_quantity} | {d.ledger_quantity} | {d.difference} |"
                      for d in self.position_discrepancies]
        else:
            lines.append(f"All {len(self.matched_symbols)} positions match.")
        lines += [f"- {note}" for note in self.notes]
        return "\n".join(lines)


def reconcile(account: AccountSnapshot, ledger_positions: Sequence[Position], ledger_cash: Decimal, *,
              cash_tolerance: Decimal = Decimal("1.00"), as_of: datetime | None = None,
              notes: Sequence[str] = ()) -> ReconciliationReport:
    """Compare by symbol: quantities must match exactly; cash within ``cash_tolerance``."""
    broker = {p.instrument.symbol: p for p in account.positions if p.quantity}
    ledger = {p.instrument.symbol: p for p in ledger_positions if p.quantity}
    discrepancies: list[PositionDiscrepancy] = []
    matched: list[str] = []
    for symbol in sorted(set(broker) | set(ledger)):
        b, led = broker.get(symbol), ledger.get(symbol)
        bq, lq = (b.quantity if b else 0), (led.quantity if led else 0)
        if bq == lq:
            matched.append(symbol)
            continue
        discrepancies.append(PositionDiscrepancy(symbol, bq, lq, b.avg_cost if b else None,
                                                 led.avg_cost if led else None))
    return ReconciliationReport(as_of or account.as_of, account.account_id, account.currency, account.cash,
                                ledger_cash, cash_tolerance, tuple(discrepancies), tuple(matched),
                                tuple(notes))
