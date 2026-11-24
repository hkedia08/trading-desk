"""Unit tests for IndiaLowVolStrategy (in_low_vol) and IndiaMomentumV1Strategy (in_momentum_v1)."""

from __future__ import annotations

import itertools
import math
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from strategy_fixtures import as_floats, holdings_of, quality_error

from trading_system.core.models import Market
from trading_system.data.errors import DataQualityError
from trading_system.strategies import (
    IndiaLowVolStrategy,
    IndiaMomentumConfig,
    IndiaMomentumStrategy,
    IndiaMomentumV1Strategy,
    signals,
)

SIGNAL = date(2026, 9, 30)
MID_MONTH = date(2026, 9, 15)


# ------------------------------------------------------------------ IndiaLowVolStrategy


def test_india_low_vol_ranks_by_lowest_252d_volatility_and_equal_weights(india):
    strategy = IndiaLowVolStrategy(india.universe())
    targets = strategy.compute_targets(SIGNAL, india.provider())
    assert len(targets) == 30
    expected_weight = signals.to_decimal_weight(1 / 30)
    assert all(t.weight == expected_weight for t in targets)
    assert all(t.as_of == SIGNAL and t.strategy_id == "in_low_vol" for t in targets)
    assert sum((t.weight for t in targets), Decimal(0)) <= Decimal(1)

    # Verify ordering matches exact 252-session annualized daily adjusted-close volatility (ddof=1).
    diag = strategy.last_diagnostics
    ranked = diag["ranking"]
    assert diag["selected"] == ranked[:30]
    assert diag["stages"]["quality_pass"] >= 30
    assert diag["lv_mean_vol252"] > 0 and diag["lv_max_vol252"] >= diag["lv_mean_vol252"]
    window_end = pd.Timestamp(SIGNAL)
    vols = []
    for sym in ranked[:35]:
        adj = india.frames[sym]["adj_close"].loc[:window_end]
        rets = adj.pct_change(fill_method=None).tail(252)
        vols.append(float(rets.std(ddof=1) * math.sqrt(252)))
    assert all(a <= b + 1e-12 for a, b in itertools.pairwise(vols))
    # Special invalid stocks are filtered out (low price, jump, wild vol, gap, short, stale, dq_fail).
    for bad in ("INS003", "INS007", "INS015", "INS019", "INS023", "INS027", "INS031"):
        assert bad not in ranked
    assert "252d vol" in targets[0].reason


def test_india_low_vol_tie_breaks_by_symbol_ascending(india):
    frames = dict(india.frames)
    # Pick a clean stock and clone its exact frame onto two symbols with known alphabetical order
    # and very low volatility so both land at the very top of the ranking.
    template = frames["INS001"].copy()
    n = len(template)
    rng = np.random.default_rng(42)
    base_close = 500.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.001, n)))
    template["close"] = base_close
    template["adj_close"] = base_close
    template["open"] = base_close
    template["high"] = base_close * 1.001
    template["low"] = base_close * 0.999
    template["volume"] = 1_000_000.0
    frames["INS050"] = template.copy()
    frames["INS010"] = template.copy()
    frames["INS090"] = template.copy()
    data = india.provider()
    data.frames = frames
    # Pass universe in reverse order to prove tie-break is by symbol ascending, not universe order.
    reversed_universe = lambda _day: list(reversed(india.stocks))
    strategy = IndiaLowVolStrategy(reversed_universe)
    targets = strategy.compute_targets(SIGNAL, data)
    top3 = [t.instrument.symbol for t in targets[:3]]
    assert top3 == ["INS010", "INS050", "INS090"]


def test_india_low_vol_buffer_retains_rank_le_60_and_drops_above_60(india):
    baseline = IndiaLowVolStrategy(india.universe())
    baseline.compute_targets(SIGNAL, india.provider())
    ranked = baseline.last_diagnostics["ranking"]
    keep_incumbent = ranked[45]   # rank 46 <= 60 -> retained
    drop_incumbent = ranked[70]   # rank 71 > 60  -> dropped
    buffered = IndiaLowVolStrategy(india.universe(), holdings_of([keep_incumbent, drop_incumbent]))
    targets = buffered.compute_targets(SIGNAL, india.provider())
    selected = [t.instrument.symbol for t in targets]
    assert len(selected) == 30
    assert keep_incumbent in selected
    assert drop_incumbent not in selected
    assert keep_incumbent in buffered.last_diagnostics["buffer_retained"]
    retained_target = next(t for t in targets if t.instrument.symbol == keep_incumbent)
    assert "incumbent retained" in retained_target.reason


def test_india_low_vol_fails_closed_below_30_eligible(india):
    tiny_universe = india.universe(india.stock_symbols[:25])
    strategy = IndiaLowVolStrategy(tiny_universe)
    with pytest.raises(ValueError, match="fewer than 30 eligible stocks"):
        strategy.compute_targets(SIGNAL, india.provider())


def test_india_low_vol_fails_closed_on_missing_signal_anchor(india):
    baseline = IndiaLowVolStrategy(india.universe())
    selected = [t.instrument.symbol for t in baseline.compute_targets(SIGNAL, india.provider())]
    frames = dict(india.frames)
    frames[selected[0]] = frames[selected[0]].drop(pd.Timestamp(SIGNAL))
    data = india.provider()
    data.frames = frames
    # Passing selected[0] as an incumbent makes its missing signal bar fail closed.
    strategy = IndiaLowVolStrategy(india.universe(), holdings_of([selected[0]]))
    with pytest.raises(ValueError, match=f"Missing signal-close anchor {selected[0]}"):
        strategy.compute_targets(SIGNAL, data)


# ------------------------------------------------------------------ IndiaMomentumV1Strategy


def _with_niftybees_regime(india, *, mode: str) -> object:
    """Return a FakeMarketData provider with NIFTYBEES engineered for the desired SMA200 regime."""
    frames = dict(india.frames)
    nifty = frames["NIFTYBEES"].copy()
    when = pd.Timestamp(SIGNAL)
    loc = nifty.index.get_loc(when)
    assert isinstance(loc, int) and loc >= 210
    if mode == "risk_on":
        # Flat 100 for prior 199 sessions, 120 on signal -> close > SMA200.
        nifty.iloc[loc - 199 : loc, nifty.columns.get_loc("close")] = 100.0
        nifty.iloc[loc, nifty.columns.get_loc("close")] = 120.0
    elif mode == "boundary_equal":
        # Flat 100 for all 200 sessions -> close == SMA200 -> risk-on (strict < triggers risk-off).
        nifty.iloc[loc - 199 : loc + 1, nifty.columns.get_loc("close")] = 100.0
    elif mode == "risk_off":
        # Flat 100 for prior 199 sessions, 90 on signal -> close < SMA200.
        nifty.iloc[loc - 199 : loc, nifty.columns.get_loc("close")] = 100.0
        nifty.iloc[loc, nifty.columns.get_loc("close")] = 90.0
    elif mode == "short_history":
        # Keep only 150 bars ending at SIGNAL (< 200 required).
        nifty = nifty.iloc[loc - 149 : loc + 1]
    elif mode == "missing_signal":
        nifty = nifty.drop(when)
    else:
        raise AssertionError(mode)
    frames["NIFTYBEES"] = nifty
    data = india.provider()
    data.frames = frames
    return data


@pytest.mark.parametrize("mode", ["risk_on", "boundary_equal"])
def test_india_momentum_v1_risk_on_matches_v0_targets(india, mode):
    data = _with_niftybees_regime(india, mode=mode)
    v0 = IndiaMomentumStrategy(india.universe())
    v1 = IndiaMomentumV1Strategy(india.universe())
    t0 = v0.compute_targets(SIGNAL, data)
    t1 = v1.compute_targets(SIGNAL, data)
    assert as_floats(t1) == as_floats(t0)
    assert [t.instrument.symbol for t in t1] == [t.instrument.symbol for t in t0]
    assert v1.last_diagnostics["regime"]["risk_off"] is False
    assert v1.last_diagnostics["regime"]["symbol"] == "NIFTYBEES"
    assert v1.last_diagnostics["regime"]["sma_sessions"] == 200


def test_india_momentum_v1_risk_off_returns_100pct_liquidbees(india):
    data = _with_niftybees_regime(india, mode="risk_off")
    v1 = IndiaMomentumV1Strategy(india.universe(), holdings_of(["INS001"]))
    targets = v1.compute_targets(SIGNAL, data)
    assert len(targets) == 1
    assert targets[0].instrument.symbol == "LIQUIDBEES"
    assert targets[0].weight == Decimal("1.0000000000")
    assert targets[0].as_of == SIGNAL
    assert "regime risk-off" in targets[0].reason and "LIQUIDBEES" in targets[0].reason
    assert v1.last_diagnostics["regime"]["risk_off"] is True
    assert v1.last_diagnostics["regime"]["close"] == pytest.approx(90.0)
    assert v1.last_diagnostics["selected"] == ["LIQUIDBEES"]


def test_india_momentum_v1_owned_symbols_includes_liquidbees_when_risk_off(india):
    # Holding LIQUIDBEES (from a risk-off rebalance) must not trigger mid-month initial_build.
    v1 = IndiaMomentumV1Strategy(india.universe(), holdings_of(["LIQUIDBEES"]))
    assert v1.owned_symbols({"LIQUIDBEES"}) == {"LIQUIDBEES"}
    assert v1.incumbents({"LIQUIDBEES"}) == []
    assert v1.due_reason(MID_MONTH, india.provider()) is None
    assert v1.due_reason(SIGNAL, india.provider()) == "month_end"


@pytest.mark.parametrize(("mode", "match"), [
    ("short_history", "fewer than 200 NIFTYBEES closes"),
    ("missing_signal", "Missing signal-close anchor NIFTYBEES"),
])
def test_india_momentum_v1_fails_closed_on_insufficient_or_missing_regime_data(india, mode, match):
    data = _with_niftybees_regime(india, mode=mode)
    v1 = IndiaMomentumV1Strategy(india.universe())
    with pytest.raises(ValueError, match=match):
        v1.compute_targets(SIGNAL, data)


@pytest.mark.parametrize("symbol", ["NIFTYBEES", "LIQUIDBEES"])
def test_india_momentum_v1_propagates_regime_and_defensive_quality_errors(india, symbol):
    v1 = IndiaMomentumV1Strategy(india.universe())
    with pytest.raises(DataQualityError):
        v1.compute_targets(SIGNAL, india.provider(failures={symbol: quality_error(symbol, Market.IN)}))


def test_india_regime_off_rejects_stale_series():
    idx = pd.date_range("2026-01-01", periods=210, freq="B")
    series = pd.Series(100.0, index=idx)
    series.iloc[-5:] = np.nan
    with pytest.raises(ValueError, match="within 5 sessions"):
        signals.india_regime_off(series, idx[-1])


def test_india_momentum_v1_requires_regime_symbol_when_custom_config_passed(india):
    with pytest.raises(ValueError, match="regime_symbol"):
        IndiaMomentumV1Strategy(india.universe(), config=IndiaMomentumConfig(regime_symbol=None))
