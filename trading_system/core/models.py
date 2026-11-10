"""Immutable cross-package trading contracts; standard library only."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from .quantity import DEFAULT_QTY_STEP, Quantity, as_quantity


class Market(Enum):
    IN = "IN"
    US = "US"


class Side(Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    MOO = "MOO"


class OrderStatus(Enum):
    NEW = "NEW"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class TradingMode(Enum):
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    SANDBOX = "SANDBOX"
    LIVE = "LIVE"


@dataclass(frozen=True)
class Instrument:
    symbol: str
    market: Market
    exchange: str
    currency: str
    isin: str | None = None
    lot_size: int = 1
    tick_size: Decimal = Decimal("0.01")
    # Fractional shares (e.g. U.S. paper/Alpaca): quantities are multiples of qty_step. Whole-share
    # instruments (default; all of India) trade multiples of lot_size and keep int quantities.
    fractionable: bool = False
    qty_step: Decimal = DEFAULT_QTY_STEP

    def __post_init__(self) -> None:
        if self.fractionable and not Decimal("0") < self.qty_step <= Decimal("1"):
            raise ValueError("Instrument.qty_step must be in (0, 1] for fractionable instruments.")


@dataclass(frozen=True)
class TargetWeight:
    strategy_id: str
    instrument: Instrument
    weight: Decimal
    as_of: date
    reason: str


@dataclass(frozen=True)
class Order:
    client_order_id: str
    strategy_id: str
    instrument: Instrument
    side: Side
    quantity: Quantity
    order_type: OrderType
    limit_price: Decimal | None
    created_at: datetime
    mode: TradingMode
    tag: str | None = None

    def __post_init__(self) -> None:
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("Order.created_at must be timezone-aware.")
        object.__setattr__(self, "quantity", as_quantity(self.quantity))


@dataclass(frozen=True)
class Fill:
    client_order_id: str
    broker_order_id: str
    instrument: Instrument
    side: Side
    quantity: Quantity
    price: Decimal
    fees: Decimal
    filled_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "quantity", as_quantity(self.quantity))


@dataclass(frozen=True)
class Position:
    instrument: Instrument
    quantity: Quantity
    avg_cost: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "quantity", as_quantity(self.quantity))


@dataclass(frozen=True)
class AccountSnapshot:
    account_id: str
    mode: TradingMode
    currency: str
    cash: Decimal
    positions: tuple[Position, ...]
    equity: Decimal
    as_of: datetime


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    order: Order
    reasons: tuple[str, ...]
    adjusted_quantity: Quantity | None = None
