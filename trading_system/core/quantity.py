"""Share quantities: whole shares (``int``) or fractional shares (``Decimal``); standard library only.

Every quantity in the system is a :data:`Quantity`. Whole numbers are always represented as ``int``
(``as_quantity(Decimal("5")) == 5``), so whole-share instruments (all of India, lot_size >= 1) behave
and serialize exactly as before; only genuinely fractional amounts are ``Decimal``. Fractional
quantities are only valid for instruments with ``Instrument.fractionable`` and must be a multiple of
``Instrument.qty_step`` (default 0.000001 shares, like Alpaca).

Persistence: JSON writes fractional quantities as decimal strings ("0.123456"), whole ones as ints.
SQLite columns declared ``INTEGER`` store a fractional value as REAL; any decimal with at most 15
significant digits (e.g. 6 decimals and up to 999,999,999 shares) round-trips exactly through an IEEE
double, and :func:`as_quantity` reads it back via ``repr`` so the value is recovered exactly.
"""

from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Union

if TYPE_CHECKING:
    from .models import Instrument

Quantity = Union[int, Decimal]
DEFAULT_QTY_STEP = Decimal("0.000001")
MAX_QTY_DECIMALS = 9


def as_quantity(value: object) -> Quantity:
    """Normalize ``value`` (int, Decimal, decimal string or float read back from SQLite) to a Quantity."""
    if isinstance(value, bool):
        raise TypeError("a quantity cannot be a bool")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, float):
        number = Decimal(repr(value))
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a quantity: {value!r}") from exc
    else:
        raise TypeError(f"not a quantity: {value!r} ({type(value).__name__})")
    if not number.is_finite():
        raise ValueError(f"quantity must be finite, got {value!r}")
    if number == number.to_integral_value():
        return int(number)
    exponent = number.normalize().as_tuple().exponent
    if isinstance(exponent, int) and -exponent > MAX_QTY_DECIMALS:
        number = number.quantize(Decimal(1).scaleb(-MAX_QTY_DECIMALS))
    return number.normalize()


def quantity_text(value: Quantity) -> str:
    """Plain decimal text without exponent: ``5``, ``0.25``, ``0.000001``."""
    if isinstance(value, int):
        return str(value)
    return format(value, "f")


def quantity_json(value: Quantity) -> int | str:
    """JSON form: whole quantities stay ints (unchanged on-disk format), fractional ones are strings."""
    return value if isinstance(value, int) else quantity_text(value)


def is_fractional(value: Quantity) -> bool:
    return not isinstance(as_quantity(value), int)


def step_of(instrument: "Instrument") -> Decimal:
    """Smallest tradeable increment: ``qty_step`` if fractionable, else the lot size."""
    if instrument.fractionable:
        return instrument.qty_step
    return Decimal(max(1, instrument.lot_size))


def floor_quantity(raw: Quantity, instrument: "Instrument") -> Quantity:
    """Round ``raw`` down (towards zero for positives) to the instrument's tradeable increment."""
    step = step_of(instrument)
    steps = (Decimal(raw) / step).to_integral_value(rounding=ROUND_FLOOR)
    return as_quantity(steps * step)



def split_quantity(held: Quantity, ratio: Decimal, instrument: "Instrument") -> Quantity:
    """Holding after a split/bonus of ``ratio`` (shares after / before).

    One rule for the paper broker, the OMS ledger and the risk books: a fractionable instrument or an
    already-fractional holding keeps the fraction (floored to ``qty_step``); a whole-share holding of a
    whole-share instrument is floored to whole lots (the remainder is paid as cash-in-lieu).
    """
    exact = Decimal(held) * ratio
    if instrument.fractionable or not isinstance(as_quantity(held), int):
        step = instrument.qty_step if instrument.fractionable else DEFAULT_QTY_STEP
        return as_quantity((exact / step).to_integral_value(rounding=ROUND_FLOOR) * step)
    return floor_quantity(exact, instrument)

def is_valid_quantity(value: Quantity, instrument: "Instrument") -> bool:
    """Positive and a whole multiple of the instrument's tradeable increment."""
    if value <= 0:
        return False
    step = step_of(instrument)
    return (Decimal(value) / step) == (Decimal(value) / step).to_integral_value()


def format_quantity(value: object, *, group: bool = False) -> str:
    """Human display: ``12`` / ``0.512345`` (no exponent, trailing zeros dropped, <= 6 decimals).

    Accepts quantities, floats read from SQLite and decimal strings; ``group`` adds thousands separators.
    Returns ``"—"`` for blanks and junk.
    """
    try:
        q = as_quantity(value)
    except (TypeError, ValueError):
        return "—"
    if not isinstance(q, int):
        q = as_quantity(q.quantize(DEFAULT_QTY_STEP, rounding=ROUND_FLOOR)) if q > 0 else as_quantity(
            -(-q).quantize(DEFAULT_QTY_STEP, rounding=ROUND_FLOOR))
    if isinstance(q, int):
        return f"{q:,}" if group else str(q)
    whole, _, frac = quantity_text(q).partition(".")
    sign = "-" if whole.startswith("-") else ""
    whole = whole.lstrip("-")
    body = f"{int(whole):,}" if group else whole
    return f"{sign}{body}.{frac}"
