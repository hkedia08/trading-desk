"""Display formatting: Indian lakh/crore grouping, USD, percentages and IST timestamps."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.core.quantity import format_quantity

IST = ZoneInfo("Asia/Kolkata")
SYMBOLS = {"INR": "₹", "USD": "$"}


def group_indian(integer: str) -> str:
    """'1234567' -> '12,34,567' (last three digits, then pairs)."""
    if len(integer) <= 3:
        return integer
    head, tail = integer[:-3], integer[-3:]
    pairs: list[str] = []
    while len(head) > 2:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    if head:
        pairs.insert(0, head)
    return ",".join(pairs) + "," + tail


def number(value: Any, digits: int = 2, *, indian: bool = False) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    if v != v:
        return "—"
    sign = "-" if v < 0 else ""
    text = f"{abs(v):.{digits}f}"
    integer, _, frac = text.partition(".")
    integer = group_indian(integer) if indian else f"{int(integer):,}"
    return sign + integer + (f".{frac}" if frac else "")



def qty(value: Any, *, indian: bool = False) -> str:
    """Share quantity: whole shares as integers, fractional shares with up to 6 decimals."""
    text = format_quantity(value)
    if text == "—":
        return text
    sign = "-" if text.startswith("-") else ""
    whole, _, frac = text.lstrip("-").partition(".")
    whole = group_indian(whole) if indian else f"{int(whole):,}"
    return sign + whole + (f".{frac}" if frac else "")

def money(value: Any, currency: str = "INR", digits: int = 2, *, signed: bool = False) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    if v != v:
        return "—"
    currency = currency or ""
    sym = SYMBOLS.get(currency, currency + " " if currency else "")
    body = number(abs(v), digits, indian=currency == "INR")
    sign = "-" if v < 0 else ("+" if signed and v > 0 else "")
    return f"{sign}{sym}{body}"


def compact(value: Any, currency: str = "INR") -> str:
    """₹12.34 L / ₹1.25 Cr for INR; $123.4K / $1.25M for USD."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    if v != v:
        return "—"
    currency = currency or ""
    sym = SYMBOLS.get(currency, currency + " " if currency else "")
    sign = "-" if v < 0 else ""
    a = abs(v)
    if currency == "INR":
        if a >= 1e7:
            return f"{sign}{sym}{a / 1e7:.2f} Cr"
        if a >= 1e5:
            return f"{sign}{sym}{a / 1e5:.2f} L"
        return f"{sign}{sym}{number(a, 0, indian=True)}"
    if a >= 1e9:
        return f"{sign}{sym}{a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}{sym}{a / 1e6:.2f}M"
    if a >= 1e4:
        return f"{sign}{sym}{a / 1e3:.1f}K"
    return f"{sign}{sym}{number(a, 0)}"


def pct(value: Any, digits: int = 2, *, signed: bool = True) -> str:
    """``value`` is a fraction (0.0123 -> +1.23%); values that round to zero print without a sign."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    if v != v:
        return "—"
    if abs(v) < 0.5 * 10 ** -(digits + 2):
        v = 0.0
    sign = "+" if signed and v > 0 else ""
    return f"{sign}{v * 100:.{digits}f}%"


def parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def fmt_day_iso(value: Any) -> str:
    """IST calendar day (YYYY-MM-DD) of a timestamp; plain dates pass through; '' when unknown."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    text = str(value or "")
    if len(text) == 10:
        return text
    dt = parse_ts(value)
    return dt.astimezone(IST).date().isoformat() if dt else ""


def ist(value: Any, fmt: str = "%d %b %Y, %H:%M IST") -> str:
    dt = parse_ts(value)
    if dt is None:
        return "—" if not value else str(value)
    return dt.astimezone(IST).strftime(fmt)


def ist_short(value: Any) -> str:
    return ist(value, "%d %b %H:%M")


def day(value: Any) -> str:
    if isinstance(value, date):
        return value.strftime("%d %b %Y")
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d %b %Y")
    except ValueError:
        return str(value) if value else "—"


def ago(value: Any, now: datetime | None = None) -> str:
    dt = parse_ts(value)
    if dt is None:
        return "—"
    secs = ((now or datetime.now(UTC)) - dt).total_seconds()
    future = secs < 0
    secs = abs(secs)
    if secs < 90:
        text = f"{int(secs)}s"
    elif secs < 5400:
        text = f"{int(secs // 60)}m"
    elif secs < 172800:
        text = f"{secs / 3600:.1f}h"
    else:
        text = f"{secs / 86400:.1f}d"
    return f"in {text}" if future else f"{text} ago"


def duration_ms(ms: Any) -> str:
    try:
        v = float(ms)
    except (TypeError, ValueError):
        return "—"
    if v < 1000:
        return f"{v:.0f} ms"
    if v < 120_000:
        return f"{v / 1000:.1f} s"
    return f"{v / 60000:.1f} min"


def tone(value: Any, eps: float = 1e-9) -> str:
    """CSS class for a signed value; ``|value| <= eps`` counts as flat."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "muted"
    if v > eps:
        return "pos"
    if v < -eps:
        return "neg"
    return "muted"


FILTERS = {
    "money": money, "compact": compact, "pct": pct, "num": number, "qty": qty, "ist": ist, "ist_short": ist_short,
    "day": day, "ago": ago, "dur": duration_ms, "tone": tone,
}
