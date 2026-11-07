from __future__ import annotations

import copy
import itertools
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from trading_system.risk import DefaultRiskEngine, RiskConfig, parse_config

UTC = timezone.utc
NOW = datetime(2026, 11, 9, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
INFY = Instrument("INFY", Market.IN, "NSE", "INR")
TCS = Instrument("TCS", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")

# Permissive baseline: every limit is loose so each test can tighten exactly one rule.
BASE: dict[str, Any] = {
    "require_calendar_in": [],
    "require_durable_paths_in": [],
    "limits": {
        "max_position_weight": "1", "max_gross_exposure": "1", "max_order_pct_equity": "1",
        "max_orders_per_day": 1000, "max_turnover_pct_per_day": "10", "price_collar_pct": "0.05",
        "market_order_price_buffer_pct": "0", "cash_buffer_pct": "0", "duplicate_window_seconds": 0,
    },
    "markets": {
        "IN": {"timezone": "Asia/Kolkata", "session_open": "09:15", "session_close": "15:30",
               "moo_cutoff_minutes": 7},
        "US": {"timezone": "America/New_York", "session_open": "09:30", "session_close": "16:00",
               "moo_cutoff_minutes": 2},
    },
    "portfolio": {"daily_loss_limit_pct": None, "drawdown_levels": [], "allow_inferred_start_of_day": True},
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def make_config(overrides: dict[str, Any] | None = None) -> RiskConfig:
    return parse_config(deep_merge(BASE, overrides or {}))


class Env:
    """Test harness around one engine with a controllable clock."""

    _ids = itertools.count(1)

    def __init__(self, overrides: dict[str, Any] | None = None, now: datetime = NOW, **engine_kwargs: Any) -> None:
        self.now = now
        self.config = make_config(overrides)
        self.engine = DefaultRiskEngine(self.config, clock=lambda: self.now, **engine_kwargs)
        self.prices: dict[str, Decimal] = {"INFY": Decimal("100"), "TCS": Decimal("100"), "SPY": Decimal("500")}

    def account(self, cash: Any = 1_000_000, positions: tuple[Position, ...] = (), equity: Any = None,
                mode: TradingMode = TradingMode.PAPER, currency: str = "INR",
                account_id: str = "acct") -> AccountSnapshot:
        cash = Decimal(str(cash))
        if equity is None:
            equity = cash + sum((self.prices.get(p.instrument.symbol, p.avg_cost) * p.quantity
                                 for p in positions), Decimal("0"))
        return AccountSnapshot(account_id, mode, currency, cash, positions, Decimal(str(equity)), self.now)

    def order(self, qty: int = 10, side: Side = Side.BUY, order_type: OrderType = OrderType.LIMIT,
              limit: Any = "100.00", instrument: Instrument = INFY, cid: str | None = None,
              strategy: str = "s1", created: datetime | None = None,
              mode: TradingMode = TradingMode.PAPER) -> Order:
        limit_price = Decimal(str(limit)) if (limit is not None and order_type is OrderType.LIMIT) else None
        return Order(cid or f"o{next(self._ids)}", strategy, instrument, side, qty, order_type,
                     limit_price, created or self.now, mode)

    def check(self, order: Order | None = None, account: AccountSnapshot | None = None,
              prices: dict[str, Decimal] | None = None):
        return self.engine.check(order or self.order(), account or self.account(),
                                 self.prices if prices is None else prices)


def position(instrument: Instrument, qty: int, avg: Any = "100") -> Position:
    return Position(instrument, qty, Decimal(str(avg)))


def reasons_text(decision) -> str:
    return " | ".join(decision.reasons)
