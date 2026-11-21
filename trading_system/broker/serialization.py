"""Deterministic JSON (de)serialisation for core models, Decimals, enums and datetimes."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from trading_system.core.models import (
    Fill,
    Instrument,
    Market,
    Order,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from trading_system.core.quantity import DEFAULT_QTY_STEP, as_quantity

_FRACTIONAL_FIELDS = frozenset({"fractionable", "qty_step"})


def to_jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Instrument):
        # Fractional-share fields are omitted at their defaults so whole-share instruments (and the
        # order fingerprints / plan hashes derived from them) serialize exactly as before.
        data = {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)
                if f.name not in _FRACTIONAL_FIELDS}
        if value.fractionable:
            data["fractionable"] = True
            data["qty_step"] = str(value.qty_step)
        return data
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [to_jsonable(v) for v in value]
        return sorted(items, key=repr) if isinstance(value, (set, frozenset)) else items
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(to_jsonable(value), sort_keys=True, separators=(",", ":"))


def instrument_to_dict(instrument: Instrument) -> dict[str, Any]:
    result: dict[str, Any] = to_jsonable(instrument)
    return result


def instrument_from_dict(data: dict[str, Any]) -> Instrument:
    return Instrument(
        symbol=data["symbol"], market=Market(data["market"]), exchange=data["exchange"],
        currency=data["currency"], isin=data.get("isin"), lot_size=int(data.get("lot_size", 1)),
        tick_size=Decimal(str(data.get("tick_size", "0.01"))),
        fractionable=bool(data.get("fractionable", False)),
        qty_step=Decimal(str(data.get("qty_step", DEFAULT_QTY_STEP))),
    )


def order_to_dict(order: Order) -> dict[str, Any]:
    result: dict[str, Any] = to_jsonable(order)
    return result


def order_from_dict(data: dict[str, Any]) -> Order:
    limit = data.get("limit_price")
    return Order(
        client_order_id=data["client_order_id"], strategy_id=data["strategy_id"],
        instrument=instrument_from_dict(data["instrument"]), side=Side(data["side"]),
        quantity=as_quantity(data["quantity"]), order_type=OrderType(data["order_type"]),
        limit_price=None if limit is None else Decimal(str(limit)),
        created_at=datetime.fromisoformat(data["created_at"]), mode=TradingMode(data["mode"]),
        tag=data.get("tag"),
    )


def fill_to_dict(fill: Fill) -> dict[str, Any]:
    result: dict[str, Any] = to_jsonable(fill)
    return result


def fill_from_dict(data: dict[str, Any]) -> Fill:
    return Fill(
        client_order_id=data["client_order_id"], broker_order_id=data["broker_order_id"],
        instrument=instrument_from_dict(data["instrument"]), side=Side(data["side"]),
        quantity=as_quantity(data["quantity"]), price=Decimal(str(data["price"])),
        fees=Decimal(str(data["fees"])), filled_at=datetime.fromisoformat(data["filled_at"]),
    )


def position_from_dict(data: dict[str, Any]) -> Position:
    return Position(instrument_from_dict(data["instrument"]), as_quantity(data["quantity"]),
                    Decimal(str(data["avg_cost"])))


def order_fingerprint(order: Order) -> str:
    """Hash of the economically meaningful payload (excludes created_at): same id + other payload = duplicate."""
    data = order_to_dict(order)
    data.pop("created_at", None)
    return hashlib.sha256(canonical_json(data).encode()).hexdigest()
