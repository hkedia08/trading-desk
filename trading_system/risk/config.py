"""Validated risk configuration (YAML, TOML or JSON) built on pydantic v2.

Every model forbids unknown keys so a typo in a limit name fails loudly instead
of silently disabling a control. Fractions are expressed as decimals of equity
(0.20 == 20%). Relative file paths are resolved against the config file folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from datetime import date, time
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from trading_system.core.models import Market, TradingMode

from .lrs import LRSConfig

ZERO = Decimal("0")
ONE = Decimal("1")


class ConfigError(ValueError):
    """Raised when a risk configuration file cannot be loaded or validated."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _strict_time(value: Any) -> Any:
    # PyYAML reads unquoted 15:30 as the base-60 integer 930; refuse anything but text/time.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raise ValueError("times must be quoted strings such as '09:15'")
    return value


class FeeConfig(_Model):
    """Conservative per-order fee estimate: max(min_per_order, fixed + notional * bps / 10_000)."""

    buy_bps: Decimal = Field(default=ZERO, ge=0, le=1000)
    sell_bps: Decimal = Field(default=ZERO, ge=0, le=1000)
    buy_fixed: Decimal = Field(default=ZERO, ge=0)
    sell_fixed: Decimal = Field(default=ZERO, ge=0)
    min_per_order: Decimal = Field(default=ZERO, ge=0)


class MarketConfig(_Model):
    timezone: str
    session_open: time
    session_close: time
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    holidays: tuple[date, ...] = ()
    enforce_hours: bool = True
    moo_cutoff_minutes: int = Field(default=0, ge=0, le=24 * 60)
    moo_max_lead_hours: Decimal = Field(default=Decimal("96"), gt=0)
    allow_moo_during_session: bool = False
    max_order_notional: Decimal | None = Field(default=None, gt=0)
    min_order_notional: Decimal = Field(default=ZERO, ge=0)
    fees: FeeConfig = FeeConfig()

    @field_validator("session_open", "session_close", mode="before")
    @classmethod
    def _quoted_times(cls, value: Any) -> Any:
        return _strict_time(value)

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @field_validator("weekdays")
    @classmethod
    def _valid_weekdays(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value or any(d < 0 or d > 6 for d in value) or len(set(value)) != len(value):
            raise ValueError("weekdays must be unique integers 0 (Mon) .. 6 (Sun)")
        return value

    @model_validator(mode="after")
    def _open_before_close(self) -> MarketConfig:
        if self.session_open >= self.session_close:
            raise ValueError("session_open must be before session_close")
        return self


def _default_markets() -> dict[Market, MarketConfig]:
    return {
        Market.IN: MarketConfig(
            timezone="Asia/Kolkata", session_open=time(9, 15), session_close=time(15, 30),
            moo_cutoff_minutes=7,
            fees=FeeConfig(buy_bps=Decimal("12"), sell_bps=Decimal("11"), sell_fixed=Decimal("20")),
        ),
        Market.US: MarketConfig(
            timezone="America/New_York", session_open=time(9, 30), session_close=time(16, 0),
            moo_cutoff_minutes=2,
            fees=FeeConfig(buy_bps=Decimal("5"), sell_bps=Decimal("5"), min_per_order=Decimal("1")),
        ),
    }


class Limits(_Model):
    max_position_weight: Decimal = Field(default=Decimal("0.20"), gt=0, le=1)
    max_gross_exposure: Decimal = Field(default=ONE, gt=0, le=1)
    max_order_pct_equity: Decimal = Field(default=Decimal("0.20"), gt=0, le=1)
    max_orders_per_day: int = Field(default=50, ge=1)
    max_turnover_pct_per_day: Decimal = Field(default=ONE, gt=0, le=10)
    price_collar_pct: Decimal = Field(default=Decimal("0.05"), gt=0, lt=1)
    market_order_price_buffer_pct: Decimal = Field(default=Decimal("0.02"), ge=0, lt=1)
    cash_buffer_pct: Decimal = Field(default=ZERO, ge=0, lt=1)
    duplicate_window_seconds: int = Field(default=300, ge=0)
    max_positions: int | None = Field(default=None, ge=1)
    max_order_age_seconds: int = Field(default=300, ge=1)
    max_account_age_seconds: int = Field(default=300, ge=1)
    max_clock_skew_seconds: int = Field(default=60, ge=0)
    allow_downsize: bool = False
    # Rebalances that switch holdings: let MOO buys be funded by MOO sells approved moments earlier for the
    # SAME open (same market and trading day, still open, approved within ``max_order_age_seconds``). The
    # cash and gross-exposure sizing rules then count those sells' proceeds (reference price minus
    # ``market_order_price_buffer_pct``, minus estimated fees) and their value. Rejected or withdrawn sells
    # are never credited; brokers fill MOO sells before buys and refuse unfunded buys.
    credit_pending_sells: bool = False
    # Per-instrument caps overriding ``max_position_weight`` ('SYMBOL' or 'MARKET:SYMBOL'; the
    # latter wins), e.g. 10% for single stocks by default and 40% for diversified ETFs.
    position_weight_overrides: dict[str, Decimal] = Field(default_factory=dict)

    @field_validator("position_weight_overrides")
    @classmethod
    def _normalise_overrides(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        cleaned: dict[str, Decimal] = {}
        for key, cap in value.items():
            name = key.strip().upper()
            if not name:
                raise ValueError("position_weight_overrides keys must be non-empty")
            if not ZERO < cap <= ONE:
                raise ValueError(f"position_weight_overrides[{key}] must be in (0, 1]")
            cleaned[name] = cap
        return cleaned

    def position_cap(self, market: str, symbol: str) -> Decimal:
        overrides = self.position_weight_overrides
        key = f"{market}:{symbol}".upper()
        if key in overrides:
            return overrides[key]
        return overrides.get(symbol.upper(), self.max_position_weight)


class RestrictedSymbols(_Model):
    """Entries are 'SYMBOL' (any market) or 'MARKET:SYMBOL' such as 'IN:YESBANK'."""

    blocked: tuple[str, ...] = ()
    allowed: tuple[str, ...] | None = None
    allow_reducing_sells: bool = True

    @field_validator("blocked", "allowed")
    @classmethod
    def _normalise(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        cleaned = tuple(v.strip().upper() for v in value)
        if any(not v for v in cleaned):
            raise ValueError("symbol entries must be non-empty")
        return cleaned


class StrategyAllocation(_Model):
    allocations: dict[str, Decimal] = Field(default_factory=dict)
    require_known_strategy: bool = True

    @field_validator("allocations")
    @classmethod
    def _valid_allocations(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        if any(v <= 0 or v > 1 for v in value.values()):
            raise ValueError("each strategy allocation must be in (0, 1]")
        if sum(value.values(), ZERO) > 1:
            raise ValueError("strategy allocations must sum to <= 1 (no leverage)")
        return value


class DailyLossAction(StrEnum):
    BLOCK_BUYS = "block_buys"
    KILL_SWITCH = "kill_switch"


class DrawdownLevel(_Model):
    drawdown: Decimal = Field(gt=0, lt=1)
    max_gross_exposure: Decimal = Field(ge=0, le=1)
    kill_switch: bool = False


class VolTargetConfig(_Model):
    enabled: bool = False
    target_annual_vol: Decimal = Field(default=Decimal("0.15"), gt=0, le=2)
    lookback_days: int = Field(default=20, ge=2, le=756)
    min_observations: int = Field(default=10, ge=2)
    min_scale: Decimal = Field(default=Decimal("0.25"), ge=0, le=1)
    annualization_days: int = Field(default=252, ge=1)

    @model_validator(mode="after")
    def _observations_fit(self) -> VolTargetConfig:
        if self.min_observations > self.lookback_days:
            raise ValueError("min_observations must be <= lookback_days")
        return self


class SectorLimits(_Model):
    sector_map: dict[str, str] = Field(default_factory=dict)
    max_sector_weight: Decimal | None = Field(default=None, gt=0, le=1)
    max_unclassified_weight: Decimal | None = Field(default=None, gt=0, le=1)

    @field_validator("sector_map")
    @classmethod
    def _upper_keys(cls, value: dict[str, str]) -> dict[str, str]:
        return {k.strip().upper(): v.strip() for k, v in value.items()}


class PortfolioControls(_Model):
    timezone: str = "Asia/Kolkata"
    # Risk day = [day_boundary, next day_boundary) in `timezone`; 06:00 IST splits neither NSE nor NYSE.
    day_boundary: time = time(6, 0)
    daily_loss_limit_pct: Decimal | None = Field(default=Decimal("0.03"), gt=0, lt=1)
    daily_loss_action: DailyLossAction = DailyLossAction.BLOCK_BUYS
    # False: buys need set_start_of_day_equity() (broker prior close) every risk day outside backtests.
    allow_inferred_start_of_day: bool = False
    drawdown_levels: tuple[DrawdownLevel, ...] = (
        DrawdownLevel(drawdown=Decimal("0.10"), max_gross_exposure=Decimal("0.70")),
        DrawdownLevel(drawdown=Decimal("0.15"), max_gross_exposure=Decimal("0.40")),
        DrawdownLevel(drawdown=Decimal("0.25"), max_gross_exposure=ZERO, kill_switch=True),
    )
    vol_target: VolTargetConfig = VolTargetConfig()
    sectors: SectorLimits = SectorLimits()
    equity_history_days: int = Field(default=260, ge=2)

    @field_validator("day_boundary", mode="before")
    @classmethod
    def _quoted_boundary(cls, value: Any) -> Any:
        return _strict_time(value)

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @field_validator("drawdown_levels")
    @classmethod
    def _monotone_levels(cls, value: tuple[DrawdownLevel, ...]) -> tuple[DrawdownLevel, ...]:
        for prev, cur in pairwise(value):
            if cur.drawdown <= prev.drawdown:
                raise ValueError("drawdown_levels must be strictly increasing in drawdown")
            if cur.max_gross_exposure > prev.max_gross_exposure:
                raise ValueError("drawdown_levels max_gross_exposure must be non-increasing")
            if prev.kill_switch and not cur.kill_switch:
                raise ValueError("once a drawdown level trips the kill switch, deeper levels must too")
        return value


class PathsConfig(_Model):
    """None keeps the component in memory (backtests); set paths for paper/live."""

    state_path: str | None = None
    audit_log_path: str | None = None
    kill_switch_state_path: str | None = None
    kill_switch_flag_path: str | None = None
    order_record_retention_days: int = Field(default=7, ge=1)
    stale_order_hours: int = Field(default=96, ge=1)
    verify_audit_on_start: bool = True


class RiskConfig(_Model):
    version: int = 1
    allowed_modes: tuple[TradingMode, ...] = (TradingMode.BACKTEST, TradingMode.PAPER, TradingMode.SANDBOX)
    require_calendar_in: tuple[TradingMode, ...] = (TradingMode.PAPER, TradingMode.SANDBOX, TradingMode.LIVE)
    require_durable_paths_in: tuple[TradingMode, ...] = (TradingMode.PAPER, TradingMode.SANDBOX,
                                                         TradingMode.LIVE)
    use_order_time_in_backtest: bool = True
    limits: Limits = Limits()
    restricted: RestrictedSymbols = RestrictedSymbols()
    markets: dict[Market, MarketConfig] = Field(default_factory=_default_markets)
    strategies: StrategyAllocation = StrategyAllocation()
    portfolio: PortfolioControls = PortfolioControls()
    paths: PathsConfig = PathsConfig()
    lrs: LRSConfig = LRSConfig()

    @field_validator("version")
    @classmethod
    def _supported_version(cls, value: int) -> int:
        if value != 1:
            raise ValueError("only risk config version 1 is supported")
        return value

    @field_validator("allowed_modes")
    @classmethod
    def _non_empty_modes(cls, value: tuple[TradingMode, ...]) -> tuple[TradingMode, ...]:
        if not value:
            raise ValueError("allowed_modes must not be empty")
        return value

    def fingerprint(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _parse_text(text: str, suffix: str) -> dict[str, Any]:
    if suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise ConfigError("PyYAML is required for YAML configs; use TOML or JSON instead") from exc
        data = yaml.safe_load(text)
    elif suffix == ".toml":
        data = tomllib.loads(text)
    elif suffix == ".json":
        data = json.loads(text)
    else:
        raise ConfigError(f"unsupported config extension {suffix!r}; use .yaml, .yml, .toml or .json")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("risk config root must be a mapping")
    return data


def _resolve_paths(data: dict[str, Any], base: Path) -> dict[str, Any]:
    paths = data.get("paths")
    if isinstance(paths, dict):
        for key, value in list(paths.items()):
            if key.endswith("_path") and isinstance(value, str) and value:
                expanded = Path(os.path.expandvars(Path(value).expanduser()))
                paths[key] = str(expanded if expanded.is_absolute() else (base / expanded).resolve())
    lrs = data.get("lrs")
    if isinstance(lrs, dict) and isinstance(lrs.get("ledger_path"), str) and lrs["ledger_path"]:
        expanded = Path(os.path.expandvars(Path(lrs["ledger_path"]).expanduser()))
        lrs["ledger_path"] = str(expanded if expanded.is_absolute() else (base / expanded).resolve())
    return data


def parse_config(data: dict[str, Any]) -> RiskConfig:
    try:
        return RiskConfig.model_validate(data)
    except Exception as exc:
        raise ConfigError(f"invalid risk config: {exc}") from exc


def load_config(path: str | os.PathLike[str]) -> RiskConfig:
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"cannot read risk config {source}: {exc}") from exc
    try:
        data = _parse_text(text, source.suffix.lower())
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(f"cannot parse risk config {source}: {exc}") from exc
    return parse_config(_resolve_paths(data, source.parent.resolve()))


def config_json_schema() -> dict[str, Any]:
    return RiskConfig.model_json_schema()
