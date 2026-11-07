from __future__ import annotations

import itertools
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from risk_testkit import INFY, NOW, SPY, TCS, Env, position, reasons_text

from trading_system.core.models import Side, TradingMode
from trading_system.risk.config import DrawdownLevel, VolTargetConfig
from trading_system.risk.portfolio import (
    active_drawdown_level,
    daily_returns,
    drawdown,
    realized_annual_vol,
    vol_target_scale,
)

D = Decimal
LEVELS = (
    DrawdownLevel(drawdown=D("0.10"), max_gross_exposure=D("0.70")),
    DrawdownLevel(drawdown=D("0.15"), max_gross_exposure=D("0.40")),
    DrawdownLevel(drawdown=D("0.25"), max_gross_exposure=D("0"), kill_switch=True),
)
LEVELS_CFG = [{"drawdown": "0.10", "max_gross_exposure": "0.70"},
              {"drawdown": "0.15", "max_gross_exposure": "0.40"},
              {"drawdown": "0.25", "max_gross_exposure": "0", "kill_switch": True}]


@pytest.mark.parametrize("equity,hwm,expected", [
    (D(100), None, D(0)), (D(90), D(100), D("0.1")), (D(110), D(100), D(0)), (D(5), D(0), D(0)),
])
def test_drawdown(equity, hwm, expected):
    assert drawdown(equity, hwm) == expected


@pytest.mark.parametrize("dd,level", [
    ("0", None), ("0.0999", None), ("0.10", 0), ("0.1499", 0), ("0.15", 1), ("0.2499", 1), ("0.25", 2), ("0.9", 2),
])
def test_active_drawdown_level_boundaries(dd, level):
    hit = active_drawdown_level(D(dd), LEVELS)
    assert (hit[0] if hit else None) == level


def test_daily_returns_from_equity_history():
    history = {date(2026, 11, d): D(v) for d, v in [(2, 100), (3, 110), (4, 99)]}
    assert daily_returns(history, 5) == pytest.approx([0.1, -0.1])
    assert daily_returns(history, 1) == pytest.approx([-0.1])


def test_vol_target_scale_cases():
    cfg = VolTargetConfig(enabled=True, target_annual_vol=D("0.10"), lookback_days=4, min_observations=4,
                          min_scale=D("0.25"))
    returns = [0.01, -0.01, 0.01, -0.01]
    realized = realized_annual_vol(returns, 252)
    scale, got = vol_target_scale(returns, cfg)
    assert got == pytest.approx(realized)
    assert float(scale) == pytest.approx(0.10 / realized, abs=1e-6)
    assert vol_target_scale(returns, cfg.model_copy(update={"enabled": False}))[0] == 1
    assert vol_target_scale(returns[:3], cfg)[0] == 1                       # too few observations
    assert vol_target_scale([0.0001, -0.0001] * 2, cfg)[0] == 1            # low vol never levers up
    assert vol_target_scale([0.2, -0.2] * 2, cfg)[0] == D("0.25")          # floored at min_scale
    assert vol_target_scale([0.0] * 4, cfg)[0] == 1                          # zero vol


def test_vol_target_scale_property():
    hypothesis = pytest.importorskip("hypothesis")
    st = pytest.importorskip("hypothesis.strategies")

    @hypothesis.given(st.lists(st.floats(-0.2, 0.2, allow_nan=False), min_size=0, max_size=40),
                      st.decimals(D("0.01"), D("1"), places=2), st.decimals(D("0"), D("1"), places=2))
    def run(returns, target, floor):
        cfg = VolTargetConfig(enabled=True, target_annual_vol=target, lookback_days=20, min_observations=5,
                              min_scale=floor)
        scale, realized = vol_target_scale(returns, cfg)
        assert floor <= scale <= 1 or scale == 1
        if realized and realized > 0 and len(returns) >= 5:
            assert scale <= max(floor, D(str(float(target) / realized)) + D("0.000001"))

    run()


# ----------------------------------------------------------- daily loss limit

def _loss_env(**extra):
    return Env({"portfolio": {"daily_loss_limit_pct": "0.03", **extra}})


@pytest.mark.parametrize("equity,buy_ok", [(970_001, True), (970_000, False), (900_000, False)])
def test_daily_loss_limit_blocks_buys(equity, buy_ok):
    env = _loss_env()
    assert env.check().approved                              # sets start-of-day equity 1_000_000
    acct = env.account(cash=equity - 10_000, positions=(position(INFY, 100),), equity=equity)
    d = env.check(env.order(qty=1), acct)
    assert d.approved is buy_ok
    if not buy_ok:
        assert "daily loss limit" in reasons_text(d)
    assert env.check(env.order(qty=1, side=Side.SELL), acct).approved


def test_daily_loss_breach_latches_for_the_day_then_resets():
    env = _loss_env()
    env.check()
    env.check(account=env.account(equity=960_000, cash=960_000))
    assert not env.check(account=env.account()).approved               # recovered, still latched today
    env.now = NOW + timedelta(days=1)
    assert env.check(env.order(created=env.now)).approved


def test_daily_loss_action_kill_switch():
    env = _loss_env(daily_loss_action="kill_switch")
    env.check()
    d = env.check(account=env.account(equity=960_000, cash=960_000))
    assert not d.approved and "kill switch active" in reasons_text(d)
    assert env.engine.kill_switch_active()
    acct = env.account(positions=(position(INFY, 10),))
    assert not env.check(env.order(side=Side.SELL), acct).approved


def test_pinned_start_of_day_equity():
    env = _loss_env()
    env.engine.set_start_of_day_equity("acct", D("1050000"), date(2026, 11, 9))
    d = env.check()
    assert not d.approved and "daily loss limit" in reasons_text(d)


# ----------------------------------------------------------- drawdown de-risking

def test_drawdown_level_caps_gross_exposure():
    env = Env({"portfolio": {"drawdown_levels": LEVELS_CFG}})
    assert env.check().approved                                         # HWM 1_000_000
    acct = env.account(cash=900_000)                                    # 10% drawdown -> 70% cap
    assert env.check(env.order(qty=6290), acct).approved                # 6290 + 10 pending = 630_000
    d = env.check(env.order(qty=1), acct)
    assert not d.approved and "gross exposure" in reasons_text(d)


def test_drawdown_level_allows_sells():
    env = Env({"portfolio": {"drawdown_levels": LEVELS_CFG}})
    env.check()
    acct = env.account(cash=100_000, positions=(position(INFY, 7000),), equity=800_000)  # 20% dd, 40% cap
    assert env.check(env.order(qty=100, side=Side.SELL), acct).approved
    assert not env.check(env.order(qty=1), acct).approved


def test_halt_level_trips_kill_switch():
    env = Env({"portfolio": {"drawdown_levels": LEVELS_CFG}})
    env.check()
    d = env.check(account=env.account(cash=750_000))
    assert not d.approved and "kill switch active" in reasons_text(d)
    status = env.engine.kill_switch.status()
    assert status.source == "portfolio_control" and "halt level 3" in status.reason


def test_portfolio_status_reports_controls():
    env = Env({"portfolio": {"drawdown_levels": LEVELS_CFG,
                             "sectors": {"sector_map": {"INFY": "IT"}, "max_sector_weight": "0.5"}}})
    env.engine.portfolio_status(env.account(), env.prices)
    acct = env.account(cash=600_000, positions=(position(INFY, 2000), position(TCS, 1000)), equity=880_000)
    status = env.engine.portfolio_status(acct, env.prices)
    assert status.drawdown == D("0.12") and status.drawdown_level == 1
    assert status.effective_gross_cap == D("0.70")
    assert status.sector_weights["IT"] == D(200_000) / D(880_000)
    assert "UNCLASSIFIED" in status.sector_weights
    assert not status.kill_switch_required


def test_missing_position_price_blocks_buys_but_not_sells():
    env = Env()
    acct = env.account(positions=(position(INFY, 10, "90"), position(TCS, 10)), equity=1_001_900,
                       cash=1_000_000)
    prices = {"TCS": D("100")}
    d = env.check(env.order(instrument=TCS), acct, prices=prices)
    assert not d.approved and "valuation: no price for held IN:INFY" in reasons_text(d)
    assert env.check(env.order(instrument=TCS, side=Side.SELL), acct, prices=prices).approved


def test_daily_loss_baseline_uses_prior_close_after_restart_midday():
    env = _loss_env()
    env.now = NOW - timedelta(days=3)                                  # Friday: prior close 1_000_000
    env.engine.portfolio_status(env.account(), env.prices)
    env.now = NOW                                                      # Monday noon, first snapshot
    d = env.check(account=env.account(cash=960_000))
    assert not d.approved and "daily loss limit" in reasons_text(d)


def test_pinned_baseline_satisfies_default_policy():
    env = _loss_env(allow_inferred_start_of_day=False)
    assert not env.check().approved
    env.engine.set_start_of_day_equity("acct", D("1000000"), date(2026, 11, 9))
    assert env.check().approved
    with pytest.raises(ValueError):
        env.engine.set_start_of_day_equity("acct", D("0"), date(2026, 11, 9))


def test_first_observation_baseline_is_flagged():
    env = Env()
    d = env.check()
    assert d.approved and any("baseline inferred (first_observation)" in r for r in d.reasons)


def test_inferred_baseline_blocks_buys_by_default():
    env = Env({"portfolio": {"allow_inferred_start_of_day": False}})
    d = env.check()
    assert not d.approved and "inferred (first_observation)" in reasons_text(d)
    assert env.check(env.order(side=Side.SELL), env.account(positions=(position(INFY, 10),))).approved
    assert env.check(env.order(mode=TradingMode.BACKTEST), env.account(mode=TradingMode.BACKTEST)).approved
    env.now = NOW + timedelta(days=1)                                 # yesterday's sample is not a close
    d = env.check(env.order(created=env.now))
    assert not d.approved and "inferred (previous_observation)" in reasons_text(d)
    env.engine.set_start_of_day_equity("acct", D("1000000"), date(2026, 11, 10))
    assert env.check(env.order(created=env.now)).approved


def test_daily_loss_latch_survives_ist_midnight_during_us_session():
    us_evening = datetime(2026, 11, 9, 17, 0, tzinfo=timezone.utc)   # 22:30 IST, 12:00 EST
    env = Env({"portfolio": {"daily_loss_limit_pct": "0.03"}}, now=us_evening)
    usd = dict(currency="USD", cash=100_000)
    env.engine.set_start_of_day_equity("acct", D("100000"), date(2026, 11, 9))
    assert not env.check(env.order(instrument=SPY, limit="500.00"),
                         env.account(currency="USD", cash=96_000)).approved
    env.now = datetime(2026, 11, 9, 19, 0, tzinfo=timezone.utc)      # 00:30 IST next calendar day
    d = env.check(env.order(instrument=SPY, limit="500.00", created=env.now), env.account(**usd))
    assert not d.approved and "daily loss limit" in reasons_text(d)
    env.now = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)      # 06:30 IST: new risk day
    assert env.engine.portfolio_status(env.account(**usd), env.prices).daily_loss_breached is False


# ----------------------------------------------------------- vol targeting in the engine

def test_vol_target_scales_gross_cap():
    env = Env({"portfolio": {"vol_target": {"enabled": True, "target_annual_vol": "0.10", "lookback_days": 5,
                                            "min_observations": 4, "min_scale": "0.25"}}})
    equities = [1_000_000, 1_030_000, 1_000_000, 1_030_000, 1_000_000]
    for i, eq in enumerate(equities):
        env.now = NOW + timedelta(days=i)
        status = env.engine.portfolio_status(env.account(cash=eq), env.prices)
    returns = [b / a - 1 for a, b in itertools.pairwise(equities)]
    realized = math.sqrt(252) * __import__("statistics").stdev(returns)
    assert status.vol_scale == max(D("0.25"), D(str(0.10 / realized)).quantize(D("0.000001"), rounding="ROUND_DOWN"))
    assert status.effective_gross_cap == status.vol_scale
    cap_qty = int(status.effective_gross_cap * 1_000_000 / 100)
    assert env.check(env.order(qty=cap_qty, created=env.now)).approved
    assert not env.check(env.order(qty=1, created=env.now)).approved
