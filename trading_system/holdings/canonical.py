"""Canonical holdings CSV (``symbol,quantity,average_price,last_price``).

Mirrors the browser validator in ``trading_system/ui/static/holdings-csv.js`` so a file written here is
byte-for-byte what the Home page would export for the same holdings: exact positive decimals with at
most eight places, ASCII cash-equity tickers, no duplicates, CRLF line endings, at most 5,000 rows and
aggregate cost/value capped at one trillion currency units. Any invalid row rejects the whole snapshot.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

FIELDS = ("symbol", "quantity", "average_price", "last_price")
CURRENCIES = ("INR", "USD")
MAX_HOLDINGS = 5000
MAX_PLACES = 8
LIMIT = Decimal(10) ** 12

_SYMBOL = re.compile(r"[A-Za-z][A-Za-z0-9._&-]{0,31}")
_DERIVATIVE = re.compile(r"(?:\d(?:CE|PE)|FUT|USDT)$")
_RESERVED = frozenset({"TOTAL", "SUBTOTAL", "CASH", "NAN", "NONE", "NULL"})


class HoldingsError(ValueError):
    """The snapshot is invalid; nothing may be exported. ``errors`` lists every offending holding."""

    def __init__(self, message: str, errors: tuple[str, ...] = ()) -> None:
        shown = "\n".join(errors[:20]) + ("\nOnly the first 20 errors are shown." if len(errors) > 20 else "")
        super().__init__(message + ("\n" + shown if errors else ""))
        self.errors = errors


@dataclass(frozen=True)
class Holding:
    symbol: str
    quantity: Decimal
    average_price: Decimal
    last_price: Decimal

    @property
    def invested(self) -> Decimal:
        return self.quantity * self.average_price

    @property
    def value(self) -> Decimal:
        return self.quantity * self.last_price


@dataclass(frozen=True)
class Snapshot:
    currency: str
    asof: date
    holdings: tuple[Holding, ...]

    @property
    def invested(self) -> Decimal:
        return sum((h.invested for h in self.holdings), Decimal(0))

    @property
    def value(self) -> Decimal:
        return sum((h.value for h in self.holdings), Decimal(0))

    @property
    def filename(self) -> str:
        return f"holdings-{self.currency}-{self.asof.isoformat()}.csv"


def check_symbol(raw: str) -> str:
    """Return the uppercased ticker or raise ``ValueError`` (same rule as the browser)."""
    trimmed = raw.strip()
    value = trimmed.upper()
    if (not trimmed.isascii() or not _SYMBOL.fullmatch(trimmed) or _DERIVATIVE.search(value)
            or value in _RESERVED):
        raise ValueError("unsupported or unsafe symbol; use the exact cash-equity ticker, not a formula, "
                         "total, exchange prefix or derivative")
    return value


def check_amount(value: Decimal, what: str) -> Decimal:
    """Validate a positive finite decimal with at most eight places, at most one trillion."""
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{what}: zero is unsupported; supply a valid positive value or remove closed holdings")
    exponent = value.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -MAX_PLACES:
        raise ValueError(f"{what}: expected a positive decimal (up to 8 decimals)")
    if value > LIMIT:
        raise ValueError(f"{what}: value exceeds supported limit")
    return value


def text(value: Decimal) -> str:
    """Plain decimal text without exponent or trailing zeros (``10``, ``100.1``)."""
    return format(value.normalize(), "f")


def build_snapshot(currency: str, asof: date, holdings: list[Holding], *, today: date) -> Snapshot:
    if currency not in CURRENCIES:
        raise HoldingsError("Choose one currency, INR or USD. There is no conversion.")
    if asof > today:
        raise HoldingsError("Snapshot date must not be in the future.")
    if len(holdings) > MAX_HOLDINGS:
        raise HoldingsError("Snapshot exceeds 5,000 holdings.")
    errors: list[str] = []
    seen: set[str] = set()
    checked: list[Holding] = []
    for h in holdings:
        label = h.symbol.strip()[:40] if h.symbol.strip().isascii() else "(non-ASCII symbol)"
        try:
            symbol = check_symbol(h.symbol)
            if symbol in seen:
                raise ValueError("duplicate symbol; reconcile lots, exchanges and accounts at source, "
                                 "do not double count")
            seen.add(symbol)
            checked.append(Holding(symbol, check_amount(h.quantity, "quantity"),
                                   check_amount(h.average_price, "average price"),
                                   check_amount(h.last_price, "last price")))
        except ValueError as exc:
            errors.append(f"{label or '(blank)'}: {exc}.")
    if errors:
        raise HoldingsError(f"No export produced. Fix {len(errors)} holding(s):", tuple(errors))
    snapshot = Snapshot(currency, asof, tuple(checked))
    if not checked or snapshot.invested > LIMIT or snapshot.value > LIMIT:
        raise HoldingsError("No export produced: empty holdings or aggregate cost/value exceeds the supported "
                            "1 trillion currency-unit limit.")
    return snapshot


def canonical_csv(snapshot: Snapshot) -> str:
    lines = [",".join(FIELDS)]
    lines += [",".join((h.symbol, text(h.quantity), text(h.average_price), text(h.last_price)))
              for h in snapshot.holdings]
    return "\r\n".join(lines) + "\r\n"
