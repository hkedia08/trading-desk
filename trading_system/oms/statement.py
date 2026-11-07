"""End-of-day statement: orders, fills, fees, positions, P&L and reconciliation for one session."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from trading_system.core.models import Side, TradingMode

from ..broker.rounding import money
from ..broker.serialization import to_jsonable
from .reconcile import ReconciliationReport

if TYPE_CHECKING:
    from .store import OmsStore

ZERO = Decimal("0")


@dataclass(frozen=True)
class StatementPosition:
    symbol: str
    quantity: int
    avg_cost: Decimal
    mark: Decimal
    market_value: Decimal
    unrealized_pnl: Decimal
    marked: bool


@dataclass(frozen=True)
class StatementFill:
    client_order_id: str
    symbol: str
    side: str
    quantity: int
    price: Decimal
    fees: Decimal
    realized_pnl: Decimal
    filled_at: datetime


@dataclass(frozen=True)
class EodStatement:
    session_date: date
    generated_at: datetime
    mode: TradingMode
    currency: str
    order_counts: Mapping[str, int]
    orders: tuple[Mapping[str, object], ...]
    fills: tuple[StatementFill, ...]
    gross_bought: Decimal
    gross_sold: Decimal
    fees: Decimal
    realized_pnl: Decimal
    positions: tuple[StatementPosition, ...]
    cash: Decimal
    equity: Decimal
    reconciliation: ReconciliationReport | None

    def summary(self) -> dict[str, object]:
        return {"session_date": self.session_date.isoformat(), "mode": self.mode.value,
                "orders": dict(self.order_counts), "fills": len(self.fills),
                "gross_bought": str(self.gross_bought), "gross_sold": str(self.gross_sold),
                "fees": str(self.fees), "realized_pnl": str(self.realized_pnl), "cash": str(self.cash),
                "equity": str(self.equity),
                "reconciled": None if self.reconciliation is None else self.reconciliation.ok}

    def to_dict(self) -> dict[str, object]:
        return {**self.summary(), "generated_at": self.generated_at.isoformat(), "currency": self.currency,
                "order_details": [dict(o) for o in self.orders],
                "fill_details": to_jsonable(list(self.fills)),
                "positions": to_jsonable(list(self.positions)),
                "reconciliation": None if self.reconciliation is None else self.reconciliation.to_dict()}

    def to_markdown(self) -> str:
        c = self.currency
        lines = [f"# End-of-day statement {self.session_date.isoformat()} ({self.mode.value})", "",
                 f"Generated {self.generated_at.isoformat()}. Paper/sandbox figures are simulated." if
                 self.mode is not TradingMode.LIVE else f"Generated {self.generated_at.isoformat()}.", "",
                 "## Summary", "",
                 f"- Orders: " + (", ".join(f"{k} {v}" for k, v in sorted(self.order_counts.items())) or "none"),
                 f"- Fills: {len(self.fills)}; bought {c} {self.gross_bought}, sold {c} {self.gross_sold}",
                 f"- Fees and taxes: {c} {self.fees}",
                 f"- Realized P&L (gross of fees): {c} {self.realized_pnl}",
                 f"- Cash {c} {self.cash}; equity {c} {self.equity}", ""]
        if self.fills:
            lines += ["## Fills", "", "| Time | Order | Symbol | Side | Qty | Price | Fees | Realized |",
                      "|---|---|---|---|---:|---:|---:|---:|"]
            lines += [f"| {f.filled_at.isoformat()} | {f.client_order_id} | {f.symbol} | {f.side} | {f.quantity}"
                      f" | {f.price} | {f.fees} | {f.realized_pnl} |" for f in self.fills]
            lines.append("")
        lines += ["## Positions", ""]
        if self.positions:
            lines += ["| Symbol | Qty | Avg cost | Mark | Value | Unrealized |", "|---|---:|---:|---:|---:|---:|"]
            lines += [f"| {p.symbol} | {p.quantity} | {p.avg_cost} | {p.mark}{'' if p.marked else ' (cost)'}"
                      f" | {p.market_value} | {p.unrealized_pnl} |" for p in self.positions]
        else:
            lines.append("No open positions.")
        lines.append("")
        if self.reconciliation is not None:
            lines += ["## Reconciliation", "", self.reconciliation.to_markdown(), ""]
        return "\n".join(lines)

    def write(self, directory: str | Path) -> tuple[Path, Path]:
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        stem = f"eod_{self.session_date.isoformat()}_{self.mode.value.lower()}"
        json_path, md_path = out / f"{stem}.json", out / f"{stem}.md"
        json_path.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        md_path.write_text(self.to_markdown(), encoding="utf-8")
        return json_path, md_path


def build_statement(store: OmsStore, session_date: date, *, tz: tzinfo = timezone.utc,
                    marks: Mapping[str, Decimal], reconciliation: ReconciliationReport | None,
                    mode: TradingMode, generated_at: datetime) -> EodStatement:
    def local_day(moment: datetime) -> date:
        return moment.astimezone(tz).date()

    fills = [f for f in store.fills() if local_day(f.fill.filled_at) == session_date]
    filled_ids = {f.fill.client_order_id for f in fills}
    day_orders = [o for o in store.orders() if local_day(o.created_at) == session_date
                  or local_day(o.updated_at) == session_date or o.client_order_id in filled_ids]
    counts = Counter(o.status.value for o in day_orders)
    order_rows = tuple({"client_order_id": o.client_order_id, "strategy_id": o.order.strategy_id,
                        "symbol": o.order.instrument.symbol, "side": o.order.side.value,
                        "quantity": o.order.quantity, "filled": o.filled_quantity, "status": o.status.value,
                        "broker_order_id": o.broker_order_id, "reasons": list(o.reasons),
                        "last_error": o.last_error} for o in day_orders)
    statement_fills = tuple(StatementFill(f.fill.client_order_id, f.fill.instrument.symbol, f.fill.side.value,
                                          f.fill.quantity, f.fill.price, f.fill.fees, money(f.realized_pnl),
                                          f.fill.filled_at) for f in fills)
    bought = sum((f.fill.price * f.fill.quantity for f in fills if f.fill.side is Side.BUY), ZERO)
    sold = sum((f.fill.price * f.fill.quantity for f in fills if f.fill.side is Side.SELL), ZERO)
    fees = sum((f.fill.fees for f in fills), ZERO)
    realized = sum((f.realized_pnl for f in fills), ZERO)
    positions = []
    for p in store.ledger_positions():
        mark = marks.get(p.instrument.symbol)
        price = p.avg_cost if mark is None else mark
        value = price * p.quantity
        positions.append(StatementPosition(p.instrument.symbol, p.quantity, p.avg_cost, price, money(value),
                                           money((price - p.avg_cost) * p.quantity), mark is not None))
    cash = store.ledger_cash()
    equity = cash + sum((p.market_value for p in positions), ZERO)
    return EodStatement(session_date, generated_at, mode, store.meta("currency") or "", dict(counts), order_rows,
                        statement_fills, money(bought), money(sold), money(fees), money(realized),
                        tuple(positions), money(cash), money(equity), reconciliation)
