"""End-of-day statement: orders, fills, fees, positions, P&L and reconciliation for one session."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from trading_system.core.models import OrderStatus, Side, TradingMode
from trading_system.core.quantity import Quantity, format_quantity, quantity_json

from ..broker.rounding import money
from ..broker.serialization import to_jsonable
from .reconcile import ReconciliationReport

if TYPE_CHECKING:
    from .store import OmsStore

ZERO = Decimal("0")


@dataclass(frozen=True)
class StatementPosition:
    symbol: str
    quantity: Quantity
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
    quantity: Quantity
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
    skipped_targets: tuple[Mapping[str, object], ...] = ()

    def pending_orders(self) -> list[Mapping[str, object]]:
        return [o for o in self.orders if o.get("pending")]

    def pending_notional(self, side: str) -> Decimal:
        return sum((Decimal(str(o["est_notional"])) for o in self.pending_orders()
                    if o.get("side") == side and o.get("est_notional") is not None), ZERO)

    def summary(self) -> dict[str, object]:
        return {"session_date": self.session_date.isoformat(), "mode": self.mode.value,
                "orders": dict(self.order_counts), "fills": len(self.fills),
                "pending_orders": len(self.pending_orders()),
                "pending_buy_notional": str(self.pending_notional(Side.BUY.value)),
                "pending_sell_notional": str(self.pending_notional(Side.SELL.value)),
                "skipped_targets": len(self.skipped_targets),
                "gross_bought": str(self.gross_bought), "gross_sold": str(self.gross_sold),
                "fees": str(self.fees), "realized_pnl": str(self.realized_pnl), "cash": str(self.cash),
                "equity": str(self.equity),
                "reconciled": None if self.reconciliation is None else self.reconciliation.ok}

    def to_dict(self) -> dict[str, object]:
        return {**self.summary(), "generated_at": self.generated_at.isoformat(), "currency": self.currency,
                "order_details": [dict(o) for o in self.orders],
                "skipped_target_details": [dict(s) for s in self.skipped_targets],
                "fill_details": to_jsonable(list(self.fills)),
                "positions": to_jsonable(list(self.positions)),
                "reconciliation": None if self.reconciliation is None else self.reconciliation.to_dict()}

    def to_markdown(self) -> str:
        c = self.currency
        pending = self.pending_orders()
        lines = [f"# End-of-day statement {self.session_date.isoformat()} ({self.mode.value})", "",
                 f"Generated {self.generated_at.isoformat()}. Paper/sandbox figures are simulated." if
                 self.mode is not TradingMode.LIVE else f"Generated {self.generated_at.isoformat()}.", "",
                 "## Summary", "",
                 "- Orders: " + (", ".join(f"{k} {v}" for k, v in sorted(self.order_counts.items())) or "none"),
                 f"- Pending at broker: {len(pending)}; est. buys {c} {self.pending_notional(Side.BUY.value)}, "
                 f"est. sells {c} {self.pending_notional(Side.SELL.value)}",
                 f"- Targets not traded (skipped): {len(self.skipped_targets)}",
                 f"- Fills: {len(self.fills)}; bought {c} {self.gross_bought}, sold {c} {self.gross_sold}",
                 f"- Fees and taxes: {c} {self.fees}",
                 f"- Realized P&L (gross of fees): {c} {self.realized_pnl}",
                 f"- Cash {c} {self.cash}; equity {c} {self.equity}", ""]
        if self.orders:
            lines += ["## Orders", "",
                      "Estimated notional = remaining quantity x session close (fills happen at the next open).",
                      "", "| Order | Symbol | Side | Qty | Filled | Type | Status | Est. price | Est. notional |",
                      "|---|---|---|---:|---:|---|---|---:|---:|"]
            lines += [f"| {o['client_order_id']} | {o['symbol']} | {o['side']}"
                      f" | {format_quantity(o['quantity'])} | {format_quantity(o['filled'])}"
                      f" | {o.get('order_type') or ''} | {o['status']} | {o.get('est_price') or '-'}"
                      f" | {o.get('est_notional') or '-'} |" for o in self.orders]
            lines.append("")
        if self.skipped_targets:
            lines += ["## Skipped targets", "",
                      "Strategy targets that produced no order (strategy unchanged; whole shares only, missing "
                      "price, data quality, frozen holding, ...).", "",
                      f"| Symbol | Target weight | Target value ({c}) | Price | Reason |", "|---|---:|---:|---:|---|"]
            lines += [f"| {s.get('symbol')} | {s.get('target_weight') or '-'} | {s.get('target_value') or '-'}"
                      f" | {s.get('price') or '-'} | {s.get('reason')} |" for s in self.skipped_targets]
            lines.append("")
        if self.fills:
            lines += ["## Fills", "", "| Time | Order | Symbol | Side | Qty | Price | Fees | Realized |",
                      "|---|---|---|---|---:|---:|---:|---:|"]
            lines += [f"| {f.filled_at.isoformat()} | {f.client_order_id} | {f.symbol} | {f.side}"
                      f" | {format_quantity(f.quantity)}"
                      f" | {f.price} | {f.fees} | {f.realized_pnl} |" for f in self.fills]
            lines.append("")
        lines += ["## Positions", ""]
        if self.positions:
            lines += ["| Symbol | Qty | Avg cost | Mark | Value | Unrealized |", "|---|---:|---:|---:|---:|---:|"]
            lines += [f"| {p.symbol} | {format_quantity(p.quantity)} | {p.avg_cost}"
                      f" | {p.mark}{'' if p.marked else ' (cost)'}"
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


def plan_date_of(client_order_id: str) -> date | None:
    """Session date a deterministic OMS order id was planned for (``<strategy>-YYYYMMDD-B|S-...``)."""
    match = _PLAN_DATE.search(client_order_id)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=UTC).date()
    except ValueError:
        return None


_PLAN_DATE = re.compile(r"-(\d{8})-[BS]-")
PENDING_STATUSES = frozenset({OrderStatus.NEW, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED})


def build_statement(store: OmsStore, session_date: date, *, tz: tzinfo = UTC,
                    marks: Mapping[str, Decimal], reconciliation: ReconciliationReport | None,
                    mode: TradingMode, generated_at: datetime,
                    skipped_targets: Sequence[Mapping[str, object]] = ()) -> EodStatement:
    """Statement for ``session_date``.

    Orders listed: every order *planned for* the session (id carries the plan date; runs often finish
    after midnight, so the creation day is not the session), every order touched or filled that day, and
    every order still pending at the broker (NEW/SUBMITTED/PARTIALLY_FILLED), whatever its date.
    Estimated notional = remaining quantity x mark (session close) or the limit price.
    """
    def local_day(moment: datetime) -> date:
        return moment.astimezone(tz).date()

    fills = [f for f in store.fills() if local_day(f.fill.filled_at) == session_date]
    filled_ids = {f.fill.client_order_id for f in fills}
    day_orders = [o for o in store.orders() if plan_date_of(o.client_order_id) == session_date
                  or local_day(o.created_at) == session_date or local_day(o.updated_at) == session_date
                  or o.client_order_id in filled_ids or o.status in PENDING_STATUSES]
    counts = Counter(o.status.value for o in day_orders)
    rows: list[dict[str, object]] = []
    for o in day_orders:
        symbol = o.order.instrument.symbol
        price = marks.get(symbol) or o.order.limit_price
        remaining = max(o.order.quantity - o.filled_quantity, 0)
        pending = o.status in PENDING_STATUSES
        plan = plan_date_of(o.client_order_id)
        rows.append({"client_order_id": o.client_order_id, "strategy_id": o.order.strategy_id,
                     "symbol": symbol, "side": o.order.side.value,
                     "quantity": quantity_json(o.order.quantity), "filled": quantity_json(o.filled_quantity),
                     "status": o.status.value, "pending": pending,
                     "order_type": o.order.order_type.value,
                     "plan_date": None if plan is None else plan.isoformat(),
                     "est_price": None if price is None else str(price),
                     "est_notional": None if price is None or not pending else str(money(price * remaining)),
                     "broker_order_id": o.broker_order_id, "reasons": list(o.reasons),
                     "last_error": o.last_error})
    order_rows = tuple(rows)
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
                        tuple(positions), money(cash), money(equity), reconciliation,
                        tuple(dict(s) for s in skipped_targets))
