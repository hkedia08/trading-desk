"""Portfolio-level controls: drawdown de-risk levels, daily loss limit, volatility targeting."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal
from itertools import pairwise

from .config import DrawdownLevel, PortfolioControls, VolTargetConfig

ZERO = Decimal("0")
ONE = Decimal("1")
_SIX = Decimal("0.000001")


def drawdown(equity: Decimal, high_water_mark: Decimal | None) -> Decimal:
    if high_water_mark is None or high_water_mark <= 0 or equity >= high_water_mark:
        return ZERO
    return ONE - equity / high_water_mark


def active_drawdown_level(dd: Decimal, levels: Sequence[DrawdownLevel]) -> tuple[int, DrawdownLevel] | None:
    """Deepest configured level whose threshold is reached (``dd >= level.drawdown``)."""
    hit: tuple[int, DrawdownLevel] | None = None
    for index, level in enumerate(levels):
        if dd >= level.drawdown:
            hit = (index, level)
    return hit


def daily_returns(equity_by_day: dict[date, Decimal], lookback: int) -> list[float]:
    days = sorted(equity_by_day)[-(lookback + 1):]
    values = [equity_by_day[d] for d in days]
    return [float(b / a - 1) for a, b in pairwise(values) if a > 0]


def realized_annual_vol(returns: Sequence[float], annualization_days: int) -> float | None:
    if len(returns) < 2:
        return None
    return statistics.stdev(returns) * math.sqrt(annualization_days)


def vol_target_scale(returns: Sequence[float], cfg: VolTargetConfig) -> tuple[Decimal, float | None]:
    """Exposure multiplier ``clip(target / realized, min_scale, 1)``; 1 when disabled or data is thin.

    The cap at 1 is deliberate: the system is long-only cash with no leverage.
    """
    if not cfg.enabled:
        return ONE, None
    window = list(returns)[-cfg.lookback_days:]
    if len(window) < cfg.min_observations:
        return ONE, None
    realized = realized_annual_vol(window, cfg.annualization_days)
    if realized is None or realized <= 0:
        return ONE, realized
    ratio = float(cfg.target_annual_vol) / realized
    if ratio >= 1:
        return ONE, realized
    scale = Decimal(str(ratio)).quantize(_SIX, rounding=ROUND_DOWN)
    return max(cfg.min_scale, scale), realized


@dataclass(frozen=True)
class PortfolioRiskStatus:
    account_id: str
    equity: Decimal
    high_water_mark: Decimal | None
    drawdown: Decimal
    drawdown_level: int | None
    drawdown_gross_cap: Decimal
    start_of_day_equity: Decimal | None
    daily_return: Decimal | None
    daily_loss_breached: bool
    vol_scale: Decimal
    realized_vol: float | None
    effective_gross_cap: Decimal
    gross_exposure: Decimal
    kill_switch_required: bool
    buy_block_reasons: tuple[str, ...] = ()
    sector_weights: dict[str, Decimal] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def evaluate_controls(*, account_id: str, equity: Decimal, high_water_mark: Decimal | None,
                      sod_equity: Decimal | None, breached_today: bool,
                      equity_history: dict[date, Decimal], gross_exposure: Decimal,
                      max_gross_exposure: Decimal, cfg: PortfolioControls,
                      sector_weights: dict[str, Decimal] | None = None,
                      warnings: Sequence[str] = ()) -> PortfolioRiskStatus:
    dd = drawdown(equity, high_water_mark)
    level = active_drawdown_level(dd, cfg.drawdown_levels)
    dd_cap = level[1].max_gross_exposure if level else ONE
    kill = bool(level and level[1].kill_switch)
    blocks: list[str] = []
    daily_ret = (equity / sod_equity - ONE) if sod_equity and sod_equity > 0 else None
    breached = breached_today or (cfg.daily_loss_limit_pct is not None and daily_ret is not None
                                  and daily_ret <= -cfg.daily_loss_limit_pct)
    if breached:
        blocks.append(f"daily loss limit: return {_pct(daily_ret)} breached -{_pct(cfg.daily_loss_limit_pct)} "
                      "today; new buys blocked")
        if cfg.daily_loss_action.value == "kill_switch":
            kill = True
    if level is not None:
        idx, lvl = level
        if lvl.kill_switch:
            blocks.append(f"drawdown {_pct(dd)} reached halt level {idx + 1} ({_pct(lvl.drawdown)}); kill switch")
    scale, realized = vol_target_scale(daily_returns(equity_history, cfg.vol_target.lookback_days), cfg.vol_target)
    return PortfolioRiskStatus(
        account_id=account_id, equity=equity, high_water_mark=high_water_mark, drawdown=dd,
        drawdown_level=level[0] + 1 if level else None, drawdown_gross_cap=dd_cap,
        start_of_day_equity=sod_equity, daily_return=daily_ret, daily_loss_breached=breached,
        vol_scale=scale, realized_vol=realized,
        effective_gross_cap=min(max_gross_exposure, dd_cap) * scale,
        gross_exposure=gross_exposure, kill_switch_required=kill, buy_block_reasons=tuple(blocks),
        sector_weights=dict(sector_weights or {}), warnings=tuple(warnings),
    )


def _pct(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    return f"{(value * 100).quantize(Decimal('0.01'))}%"
