"""Liberalised Remittance Scheme (LRS) tracker for INR -> USD remittances.

Regulatory assumptions (verify before relying on any figure):

* RBI's LRS lets a resident individual remit up to USD 250,000 per Indian
  financial year (1 April - 31 March). The limit is per individual across ALL
  LRS purposes and ALL banks; this tracker only knows what is recorded in it.
* Overseas investment under LRS excludes margin trading and derivatives; the
  U.S. account funded via LRS must be used for cash (fully paid) equity only.
* Tax collected at source (TCS) on LRS remittances is understood, from
  FY2025-26 onwards, to apply at 20% on the amount above INR 10,00,000
  (10 lakh) per financial year for investment purposes, with the threshold
  counted on cumulative remittances across purposes. These figures are
  configurable estimates and are UNVERIFIED: Finance Acts change them and banks
  apply them differently. Confirm with your bank or tax adviser.

The ledger is append-only JSONL and fails closed: malformed records, duplicate
identifiers or remittances that would breach the annual limit raise errors.
``record()`` takes an exclusive inter-process lock on a sibling ``<ledger>.lock``
file and reloads the ledger from disk under it before checking and appending.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "LRSCheck",
    "LRSConfig",
    "LRSLedger",
    "LRSLedgerError",
    "LRSLimitError",
    "LRSSummary",
    "Remittance",
    "financial_year",
    "financial_year_bounds",
]

_CENT = Decimal("0.01")
_ZERO = Decimal("0")
_RATE_SANITY_LOW = Decimal("50")
_RATE_SANITY_HIGH = Decimal("150")
_FY_LABEL = re.compile(r"^FY(\d{4})-(\d{2})$")
_FY_LABEL_CALENDAR = re.compile(r"^FY(\d{4})$")
_LEDGER_KEYS = frozenset(
    {"remittance_id", "remitted_on", "inr_amount", "usd_amount", "purpose", "note", "recorded_at"}
)

UNVERIFIED_TCS_WARNING = (
    "TCS rate/threshold are configurable estimates and UNVERIFIED; "
    "confirm with your bank or tax adviser."
)
LRS_SCOPE_NOTE = (
    "LRS limit applies per individual across ALL LRS purposes and banks; "
    "this tracker only knows what is recorded in it."
)


class LRSLedgerError(Exception):
    """Raised when the LRS ledger is inconsistent or an operation is refused."""


class LRSLimitError(LRSLedgerError):
    """Raised when recording a remittance would breach LRS constraints."""


class LRSConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    annual_limit_usd: Decimal = Decimal("250000")
    tcs_threshold_inr: Decimal = Decimal("1000000")
    tcs_rates: dict[str, Decimal] = Field(default_factory=lambda: {"investment": Decimal("0.20")})
    default_tcs_rate: Decimal = Decimal("0.20")
    tcs_rates_verified: bool = False
    fy_start_month: int = Field(default=4, ge=1, le=12)
    ledger_path: str | None = None

    @field_validator("annual_limit_usd")
    @classmethod
    def _positive_limit(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value <= 0:
            raise ValueError("annual_limit_usd must be a finite amount > 0")
        return value

    @field_validator("tcs_threshold_inr")
    @classmethod
    def _non_negative_threshold(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value < 0:
            raise ValueError("tcs_threshold_inr must be a finite amount >= 0")
        return value

    @field_validator("default_tcs_rate")
    @classmethod
    def _valid_default_rate(cls, value: Decimal) -> Decimal:
        return _validate_rate("default_tcs_rate", value)

    @field_validator("tcs_rates")
    @classmethod
    def _valid_rates(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        for purpose, rate in value.items():
            if not purpose.strip():
                raise ValueError("tcs_rates purposes must be non-empty")
            _validate_rate(f"tcs_rates[{purpose!r}]", rate)
        return value

    def tcs_rate_for(self, purpose: str) -> Decimal:
        return self.tcs_rates.get(purpose, self.default_tcs_rate)


def _validate_rate(name: str, value: Decimal) -> Decimal:
    if not value.is_finite() or not (_ZERO <= value <= Decimal("1")):
        raise ValueError(f"{name} must be within [0, 1]")
    return value


def _validate_start_month(start_month: int) -> None:
    if isinstance(start_month, bool) or not isinstance(start_month, int) or not 1 <= start_month <= 12:
        raise ValueError(f"start_month must be an integer in 1..12, got {start_month!r}")


def _fy_label(start_year: int, start_month: int) -> str:
    if start_month == 1:
        return f"FY{start_year}"
    return f"FY{start_year}-{(start_year + 1) % 100:02d}"


def financial_year(d: date, start_month: int = 4) -> str:
    """Return the financial-year label containing ``d`` (e.g. ``FY2026-27``)."""
    _validate_start_month(start_month)
    if not isinstance(d, date):
        raise TypeError(f"expected a date, got {type(d).__name__}")
    start_year = d.year if d.month >= start_month else d.year - 1
    return _fy_label(start_year, start_month)


def financial_year_bounds(label: str, start_month: int = 4) -> tuple[date, date]:
    """Return the inclusive (first_day, last_day) of a financial-year label."""
    _validate_start_month(start_month)
    if not isinstance(label, str):
        raise ValueError(f"financial year label must be a string, got {type(label).__name__}")
    if start_month == 1:
        calendar_match = _FY_LABEL_CALENDAR.fullmatch(label)
        if calendar_match is None:
            raise ValueError(f"invalid financial year label {label!r}; expected 'FYYYYY'")
        start_year = int(calendar_match.group(1))
    else:
        match = _FY_LABEL.fullmatch(label)
        if match is None:
            raise ValueError(f"invalid financial year label {label!r}; expected 'FYYYYY-YY'")
        start_year = int(match.group(1))
        if int(match.group(2)) != (start_year + 1) % 100:
            raise ValueError(f"invalid financial year label {label!r}; years are not consecutive")
    if not 1 <= start_year <= 9998:
        raise ValueError(f"financial year label {label!r} is out of range")
    first = date(start_year, start_month, 1)
    next_first = date(start_year + 1, start_month, 1)
    return first, next_first - timedelta(days=1)


def _require_decimal(name: str, value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise TypeError(f"{name} must be a Decimal, got {type(value).__name__}")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def _require_date(name: str, value: object) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError(f"{name} must be a date, got {type(value).__name__}")
    return value


@dataclass(frozen=True)
class Remittance:
    remittance_id: str
    remitted_on: date
    inr_amount: Decimal
    usd_amount: Decimal
    purpose: str = "investment"
    note: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.remittance_id, str) or not self.remittance_id.strip():
            raise ValueError("remittance_id must be a non-empty string")
        _require_date("remitted_on", self.remitted_on)
        inr = _require_decimal("inr_amount", self.inr_amount)
        usd = _require_decimal("usd_amount", self.usd_amount)
        if inr <= 0:
            raise ValueError("inr_amount must be > 0")
        if usd <= 0:
            raise ValueError("usd_amount must be > 0")
        if not isinstance(self.purpose, str) or not self.purpose.strip():
            raise ValueError("purpose must be a non-empty string")
        if not isinstance(self.note, str):
            raise TypeError("note must be a string")
        object.__setattr__(self, "inr_amount", inr)
        object.__setattr__(self, "usd_amount", usd)

    @property
    def implied_rate(self) -> Decimal:
        return self.inr_amount / self.usd_amount


@dataclass(frozen=True)
class LRSCheck:
    allowed: bool
    financial_year: str
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    usd_used_before: Decimal
    usd_used_after: Decimal
    usd_headroom_after: Decimal
    inr_cumulative_before: Decimal
    inr_cumulative_after: Decimal
    estimated_tcs_inr: Decimal


@dataclass(frozen=True)
class LRSSummary:
    financial_year: str
    remittance_count: int
    usd_total: Decimal
    usd_headroom: Decimal
    inr_total: Decimal
    inr_until_tcs_threshold: Decimal
    estimated_tcs_total_inr: Decimal
    warnings: tuple[str, ...]


def _tcs_for(rate: Decimal, threshold: Decimal, before: Decimal, after: Decimal) -> Decimal:
    taxable = max(_ZERO, after - max(threshold, before))
    return (rate * taxable).quantize(_CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class _TcsItem:
    remitted_on: date
    inr_amount: Decimal
    purpose: str


def _chronological(items: Iterable[_TcsItem]) -> list[_TcsItem]:
    """Order by date; ties keep insertion order (sorted() is stable)."""
    return sorted(items, key=lambda item: item.remitted_on)


def _chronological_tcs_total(items: Iterable[_TcsItem], config: LRSConfig) -> Decimal:
    cumulative = _ZERO
    total = _ZERO.quantize(_CENT)
    for item in _chronological(items):
        before = cumulative
        cumulative += item.inr_amount
        total += _tcs_for(config.tcs_rate_for(item.purpose), config.tcs_threshold_inr, before, cumulative)
    return total


def _as_tcs_item(remittance: Remittance) -> _TcsItem:
    return _TcsItem(remittance.remitted_on, remittance.inr_amount, remittance.purpose)


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


@contextmanager
def _exclusive_file_lock(lock_path: Path, timeout_s: float = 30.0) -> Iterator[None]:
    """Hold an exclusive inter-process lock on ``lock_path`` (created if missing)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + timeout_s
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise LRSLedgerError(f"timed out acquiring ledger lock {lock_path}") from exc
                    time.sleep(0.01)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class LRSLedger:
    """Per-financial-year LRS usage and TCS estimates backed by an append-only JSONL file."""

    def __init__(
        self,
        config: LRSConfig | None = None,
        path: str | os.PathLike[str] | None = None,
        *,
        today: Callable[[], date] | None = None,
    ) -> None:
        self._config = config if config is not None else LRSConfig()
        raw_path = path if path is not None else self._config.ledger_path
        self._path: Path | None = Path(raw_path) if raw_path is not None else None
        self._today = today if today is not None else date.today
        self._lock = threading.Lock()
        self._entries: list[Remittance] = []
        self._ids: set[str] = set()
        if self._path is not None and self._path.exists():
            with _exclusive_file_lock(_lock_path(self._path)):
                self._reload_locked(self._path)

    @property
    def config(self) -> LRSConfig:
        return self._config

    @property
    def path(self) -> Path | None:
        return self._path

    def remittances(self, financial_year: str | None = None) -> tuple[Remittance, ...]:
        if financial_year is None:
            return tuple(self._entries)
        financial_year_bounds(financial_year, self._config.fy_start_month)
        return tuple(self._in_year(financial_year))

    def check(
        self,
        inr_amount: Decimal,
        usd_amount: Decimal,
        remitted_on: date,
        purpose: str = "investment",
    ) -> LRSCheck:
        cfg = self._config
        inr = _require_decimal("inr_amount", inr_amount)
        usd = _require_decimal("usd_amount", usd_amount)
        _require_date("remitted_on", remitted_on)
        if not isinstance(purpose, str):
            raise TypeError("purpose must be a string")

        fy = financial_year(remitted_on, cfg.fy_start_month)
        existing = self._in_year(fy)
        usd_before = sum((r.usd_amount for r in existing), _ZERO)
        inr_before = sum((r.inr_amount for r in existing), _ZERO)

        reasons: list[str] = []
        if inr <= 0:
            reasons.append(f"inr_amount must be > 0, got {inr}")
        if usd <= 0:
            reasons.append(f"usd_amount must be > 0, got {usd}")
        if not purpose.strip():
            reasons.append("purpose must be non-empty")

        usd_after = usd_before + max(usd, _ZERO)
        inr_after = inr_before + max(inr, _ZERO)
        if usd_after > cfg.annual_limit_usd:
            reasons.append(
                f"LRS limit exceeded: {fy} used {usd_before:.2f} + {usd:.2f} > {cfg.annual_limit_usd}"
            )

        warnings = self._standing_warnings()
        if remitted_on > self._today():
            warnings.append(f"remittance date {remitted_on.isoformat()} is in the future (planning only)")
        if inr > 0 and usd > 0:
            rate = inr / usd
            if not _RATE_SANITY_LOW <= rate <= _RATE_SANITY_HIGH:
                warnings.append(
                    f"implied INR/USD rate {rate:.4f} is outside the sanity band "
                    f"{_RATE_SANITY_LOW}..{_RATE_SANITY_HIGH}; check the amounts"
                )
        if existing and remitted_on < max(r.remitted_on for r in existing):
            warnings.append(
                "remittance is dated before an existing remittance in the same financial year; "
                "estimated TCS is the change in chronologically re-attributed FY TCS"
            )

        tcs = _ZERO.quantize(_CENT)
        if inr > 0:
            current = [_as_tcs_item(r) for r in existing]
            candidate = _TcsItem(remitted_on, inr, purpose)
            tcs = _chronological_tcs_total([*current, candidate], cfg) - _chronological_tcs_total(current, cfg)
        return LRSCheck(
            allowed=not reasons,
            financial_year=fy,
            reasons=tuple(reasons),
            warnings=tuple(warnings),
            usd_used_before=usd_before,
            usd_used_after=usd_after,
            usd_headroom_after=cfg.annual_limit_usd - usd_after,
            inr_cumulative_before=inr_before,
            inr_cumulative_after=inr_after,
            estimated_tcs_inr=tcs,
        )

    def record(self, remittance: Remittance) -> LRSCheck:
        if not isinstance(remittance, Remittance):
            raise TypeError(f"expected Remittance, got {type(remittance).__name__}")
        with self._lock:
            if self._path is None:
                return self._record_locked(remittance, None)
            with _exclusive_file_lock(_lock_path(self._path)):
                self._reload_locked(self._path)
                return self._record_locked(remittance, self._path)

    def reload(self) -> None:
        """Re-read the ledger file from disk under the inter-process lock."""
        if self._path is None:
            return
        with self._lock, _exclusive_file_lock(_lock_path(self._path)):
            self._reload_locked(self._path)

    def summary(self, financial_year: str) -> LRSSummary:
        cfg = self._config
        financial_year_bounds(financial_year, cfg.fy_start_month)
        entries = self._in_year(financial_year)
        inr_total = sum((r.inr_amount for r in entries), _ZERO)
        usd_total = sum((r.usd_amount for r in entries), _ZERO)
        tcs_total = _chronological_tcs_total((_as_tcs_item(r) for r in entries), cfg)
        warnings = self._standing_warnings()
        if usd_total > cfg.annual_limit_usd:
            warnings.append(
                f"recorded remittances for {financial_year} total {usd_total:.2f} USD, "
                f"above the LRS limit of {cfg.annual_limit_usd}"
            )
        return LRSSummary(
            financial_year=financial_year,
            remittance_count=len(entries),
            usd_total=usd_total,
            usd_headroom=max(_ZERO, cfg.annual_limit_usd - usd_total),
            inr_total=inr_total,
            inr_until_tcs_threshold=max(_ZERO, cfg.tcs_threshold_inr - inr_total),
            estimated_tcs_total_inr=tcs_total,
            warnings=tuple(warnings),
        )

    def _standing_warnings(self) -> list[str]:
        warnings: list[str] = []
        if not self._config.tcs_rates_verified:
            warnings.append(UNVERIFIED_TCS_WARNING)
        warnings.append(LRS_SCOPE_NOTE)
        return warnings

    def _in_year(self, label: str) -> list[Remittance]:
        start_month = self._config.fy_start_month
        return [r for r in self._entries if financial_year(r.remitted_on, start_month) == label]

    def _record_locked(self, remittance: Remittance, path: Path | None) -> LRSCheck:
        if remittance.remittance_id in self._ids:
            raise LRSLedgerError(f"duplicate remittance_id {remittance.remittance_id!r}")
        result = self.check(
            remittance.inr_amount,
            remittance.usd_amount,
            remittance.remitted_on,
            remittance.purpose,
        )
        if not result.allowed:
            raise LRSLimitError("; ".join(result.reasons))
        if path is not None:
            self._append(path, remittance)
        self._entries.append(remittance)
        self._ids.add(remittance.remittance_id)
        return result

    def _reload_locked(self, path: Path) -> None:
        entries = _read_ledger(path) if path.exists() else []
        self._entries = entries
        self._ids = {r.remittance_id for r in entries}

    @staticmethod
    def _append(path: Path, remittance: Remittance) -> None:
        payload = {
            "remittance_id": remittance.remittance_id,
            "remitted_on": remittance.remitted_on.isoformat(),
            "inr_amount": str(remittance.inr_amount),
            "usd_amount": str(remittance.usd_amount),
            "purpose": remittance.purpose,
            "note": remittance.note,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def _read_ledger(path: Path) -> list[Remittance]:
    entries: list[Remittance] = []
    ids: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                remittance = _parse_line(line)
            except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
                raise LRSLedgerError(f"{path}: malformed ledger line {lineno}: {exc}") from exc
            if remittance.remittance_id in ids:
                raise LRSLedgerError(
                    f"{path}: duplicate remittance_id {remittance.remittance_id!r} on line {lineno}"
                )
            entries.append(remittance)
            ids.add(remittance.remittance_id)
    return entries


def _parse_line(line: str) -> Remittance:
    data: Any = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError("record must be a JSON object")
    keys = set(data)
    if keys != _LEDGER_KEYS:
        missing = sorted(_LEDGER_KEYS - keys)
        extra = sorted(keys - _LEDGER_KEYS)
        raise ValueError(f"unexpected fields (missing={missing}, extra={extra})")
    _expect_strings(data, _LEDGER_KEYS)
    datetime.fromisoformat(data["recorded_at"])
    return Remittance(
        remittance_id=data["remittance_id"],
        remitted_on=date.fromisoformat(data["remitted_on"]),
        inr_amount=Decimal(data["inr_amount"]),
        usd_amount=Decimal(data["usd_amount"]),
        purpose=data["purpose"],
        note=data["note"],
    )


def _expect_strings(data: dict[str, Any], keys: Iterable[str]) -> None:
    for key in keys:
        if not isinstance(data[key], str):
            raise TypeError(f"field {key!r} must be a string")
