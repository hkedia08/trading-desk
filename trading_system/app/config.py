"""Per-market application configuration (strategies, broker, capital, planner, universe, risk).

Layering: the packaged ``trading_system/app/config/<environment>.toml`` (paper/backtest share
``paper.toml``), then an optional user file from ``pipeline.app_config`` (ops config / env
``TS__PIPELINE__APP_CONFIG``) deep-merged on top. Relative paths in the packaged file resolve
against the package config directory; in a user file against that file's directory.

LIVE is deliberately not configurable here: no packaged LIVE wiring exists (see factory).
"""

from __future__ import annotations

import copy
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any

from trading_system.core.models import Market, OrderType
from trading_system.oms import PlannerConfig

BROKERS = ("paper", "kite_dry_run", "alpaca_paper", "dhan_sandbox", "dhan_dry_run", "ibkr_paper")
# Market each broker can serve (none of them is LIVE: see trading_system.app.factory).
BROKER_MARKETS: Mapping[str, frozenset[Market]] = {
    "paper": frozenset({Market.IN, Market.US}),
    "kite_dry_run": frozenset({Market.IN}),
    "dhan_sandbox": frozenset({Market.IN}),
    "dhan_dry_run": frozenset({Market.IN}),
    "alpaca_paper": frozenset({Market.US}),
    "ibkr_paper": frozenset({Market.US}),
}
PACKAGED_DIR = Path(str(resources.files("trading_system.app").joinpath("config")))


class AppConfigError(ValueError):
    """Invalid or unsafe application configuration."""


@dataclass(frozen=True)
class SleeveConfig:
    strategy: str
    allocation: Decimal
    params: Mapping[str, Any] = field(default_factory=dict)
    # Scheduled sleeve mix: active for signal sessions in [effective_from, effective_until) (None = unbounded).
    # A changeover date must be the month-end signal session (checked against the calendar at run time).
    effective_from: date | None = None
    effective_until: date | None = None


@dataclass(frozen=True)
class MarketAppConfig:
    market: Market
    strategy_id: str
    account_id: str
    broker: str
    initial_cash: Decimal
    currency: str
    order_type: OrderType
    sleeves: tuple[SleeveConfig, ...]
    risk_config: Path
    planner: PlannerConfig
    universe: Mapping[str, Any]
    benchmark: str
    max_participation: Decimal | None
    cash_tolerance: Decimal
    data_lookback_days: int
    source: str
    # Non-paper environments only: broker used when the primary is unavailable (e.g. missing credentials),
    # and per-broker options (``[<M>.broker_options]``, e.g. IBKR port/account, Dhan amo_time).
    broker_fallback: str | None = None
    broker_options: Mapping[str, Any] = field(default_factory=dict)


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _read(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AppConfigError(f"cannot read app config {path}: {exc}") from exc


def _dec(value: Any, where: str) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception as exc:
        raise AppConfigError(f"{where}: not a number: {value!r}") from exc


def _bool(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    raise AppConfigError(f"{where}: expected true or false, got {value!r}")


def _date(value: Any, where: str) -> date | None:
    """A TOML date (``2026-11-30``) or ISO string (``"2026-11-30"``); absent/empty = unbounded."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        raise AppConfigError(f"{where}: expected a date (YYYY-MM-DD), got a date-time {value!r}")
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise AppConfigError(f"{where}: expected a date (YYYY-MM-DD), got {value!r}") from exc


def _check_sleeve_schedule(sleeves: tuple[SleeveConfig, ...], where: str) -> None:
    """Allocations > 0 and <= 1 in total for EVERY period of the (optionally dated) sleeve schedule."""
    from trading_system.strategies.allocator import schedule_segments

    try:
        schedule_segments([(sl.strategy, sl.allocation, sl.effective_from, sl.effective_until) for sl in sleeves])
    except ValueError as exc:
        raise AppConfigError(f"{where}.sleeves: {exc}") from exc


def load_app_config(environment: str, market: Market, *, user_file: str | Path | None = None) -> MarketAppConfig:
    env = "paper" if environment in ("paper", "backtest") else environment
    packaged = PACKAGED_DIR / f"{env}.toml"
    if env == "live" or not packaged.is_file():
        raise AppConfigError(
            f"no packaged application wiring for environment {environment!r}. LIVE trading is intentionally "
            "not wired: see docs/ARCHITECTURE.md (production readiness checklist).")
    data = _read(packaged)
    base_dir = dict.fromkeys(data, PACKAGED_DIR)
    source = f"package:app/config/{env}.toml"
    if user_file:
        path = Path(user_file).expanduser()
        overlay = _read(path)
        for key, section in overlay.items():
            # A fallback belongs to the primary broker of the same layer: a user who picks a broker without
            # naming a fallback does not inherit the packaged one (e.g. [IN] broker = "kite_dry_run").
            if (isinstance(section, Mapping) and "broker" in section and "broker_fallback" not in section
                    and isinstance(data.get(key), dict)):
                data[key].pop("broker_fallback", None)
            # Relative paths (risk_config) resolve against the file that set them.
            if isinstance(section, Mapping) and "risk_config" in section:
                base_dir[key] = path.parent
        _deep_merge(data, overlay)
        source += f" + {path}"
    section = data.get(market.value)
    if not isinstance(section, dict):
        raise AppConfigError(f"app config has no [{market.value}] section ({source})")
    return _build(market, section, base_dir.get(market.value, PACKAGED_DIR), source)


def _build(market: Market, s: Mapping[str, Any], base: Path, source: str) -> MarketAppConfig:
    where = f"[{market.value}]"
    try:
        broker = str(s["broker"])
        if broker not in BROKERS:
            raise AppConfigError(f"{where}.broker must be one of {BROKERS} (LIVE brokers are not wired)")
        if market not in BROKER_MARKETS[broker]:
            raise AppConfigError(f"{where}.broker {broker!r} cannot trade the {market.value} market")
        fallback = str(s.get("broker_fallback") or "") or None
        if fallback is not None:
            if fallback not in BROKERS or fallback == "paper" or broker == "paper":
                raise AppConfigError(f"{where}.broker_fallback must be a non-paper broker from {BROKERS} and is "
                                     "only allowed with a non-paper primary broker")
            if fallback == broker or market not in BROKER_MARKETS[fallback]:
                raise AppConfigError(f"{where}.broker_fallback {fallback!r} must differ from broker and trade "
                                     f"{market.value}")
        options = s.get("broker_options", {})
        if not isinstance(options, Mapping):
            raise AppConfigError(f"{where}.broker_options must be a table")
        sleeves = tuple(
            SleeveConfig(str(item["strategy"]), _dec(item["allocation"], f"{where}.sleeves.allocation"),
                         dict(item.get("params", {})),
                         _date(item.get("effective_from"), f"{where}.sleeves.effective_from"),
                         _date(item.get("effective_until"), f"{where}.sleeves.effective_until"))
            for item in s["sleeves"])
        if not sleeves:
            raise AppConfigError(f"{where}.sleeves must not be empty")
        _check_sleeve_schedule(sleeves, where)
        p = dict(s.get("planner", {}))
        planner = PlannerConfig(
            cash_buffer=_dec(p.get("cash_buffer", "0.02"), f"{where}.planner.cash_buffer"),
            min_notional=_dec(p.get("min_notional", "0"), f"{where}.planner.min_notional"),
            max_gross_weight=Decimal("1"),
            liquidate_unlisted=bool(p.get("liquidate_unlisted", True)),
            cost_reserve_bps=_dec(p.get("cost_reserve_bps", "50"), f"{where}.planner.cost_reserve_bps"),
            fractional_shares=_bool(p.get("fractional_shares", False), f"{where}.planner.fractional_shares"),
            qty_step=_dec(p.get("qty_step", "0.000001"), f"{where}.planner.qty_step"),
            fractional_min_notional=_dec(p.get("fractional_min_notional", "1"),
                                         f"{where}.planner.fractional_min_notional"),
        )
        if planner.fractional_shares and market is Market.IN:
            raise AppConfigError(f"{where}.planner.fractional_shares: NSE equities trade in whole shares only")
        risk_path = Path(str(s["risk_config"]))
        mp = s.get("max_participation")
        cfg = MarketAppConfig(
            market=market,
            strategy_id=str(s.get("strategy_id", f"{market.value}-core")),
            account_id=str(s["account_id"]),
            broker=broker,
            initial_cash=_dec(s["initial_cash"], f"{where}.initial_cash"),
            currency=str(s["currency"]),
            order_type=OrderType(str(s.get("order_type", "MOO")).upper()),
            sleeves=sleeves,
            risk_config=risk_path if risk_path.is_absolute() else base / risk_path,
            planner=planner,
            universe=dict(s.get("universe", {})),
            benchmark=str(s["benchmark"]),
            max_participation=_dec(mp, f"{where}.max_participation") if mp not in (None, "") else None,
            cash_tolerance=_dec(s.get("cash_tolerance", "1.00"), f"{where}.cash_tolerance"),
            data_lookback_days=int(s.get("data_lookback_days", 450)),
            source=source,
            broker_fallback=fallback,
            broker_options=dict(options),
        )
    except KeyError as exc:
        raise AppConfigError(f"{where}: missing key {exc} ({source})") from exc
    except ValueError as exc:
        if isinstance(exc, AppConfigError):
            raise
        raise AppConfigError(f"{where}: {exc} ({source})") from exc
    if cfg.initial_cash <= 0:
        raise AppConfigError(f"{where}.initial_cash must be positive")
    if cfg.order_type is not OrderType.MOO:
        raise AppConfigError(f"{where}.order_type: only MOO (signal at close, fill next open) is supported")
    return cfg
