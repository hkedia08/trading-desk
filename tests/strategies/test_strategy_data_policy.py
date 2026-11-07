"""Data-failure policy: candidates are excluded and recorded; required instruments fail closed."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from strategy_fixtures import as_floats, quality_error

from trading_system.core.models import Market
from trading_system.data.errors import DataQualityError, SchemaError, TransientSourceError
from trading_system.strategies import (
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumStrategy,
    IndiaMomentumConfig,
    IndiaMomentumStrategy,
    USCoreSatelliteStrategy,
    USEtfDualMomentumStrategy,
    india_instrument,
    us_instrument,
)
from trading_system.strategies.base import validate_bars

SIGNAL = date(2026, 9, 30)


def holdings_of(symbols):
    frozen = frozenset(symbols)
    return lambda: frozen


def test_candidate_quality_failure_is_excluded_and_recorded(india):
    healthy = IndiaMomentumStrategy(india.universe())
    # Remove the fixture's default failure to show INS003 (strong momentum) would otherwise be selected.
    healthy_data = india.provider()
    healthy_data.failures.clear()
    with_data = as_floats(healthy.compute_targets(SIGNAL, healthy_data))
    assert "INS003" in with_data
    gated = IndiaMomentumStrategy(india.universe())
    targets = as_floats(gated.compute_targets(SIGNAL, india.provider()))
    assert "INS003" not in targets and len(targets) == 30
    excluded = gated.last_diagnostics["excluded"]
    assert set(excluded) == {"INS003"} and excluded["INS003"].startswith("DataQualityError")


def test_candidate_transient_error_is_excluded(us):
    strategy = USCoreSatelliteStrategy(us.universe())
    data = us.provider(failures={"USS100": TransientSourceError("timeout")})
    targets = as_floats(strategy.compute_targets(SIGNAL, data))
    assert "USS100" not in targets
    assert strategy.last_diagnostics["excluded"]["USS100"].startswith("TransientSourceError")


def test_held_stock_quality_failure_propagates(india):
    strategy = IndiaMomentumStrategy(india.universe(), holdings_of(["INS003"]))
    with pytest.raises(DataQualityError):
        strategy.compute_targets(SIGNAL, india.provider())


def test_held_stock_outside_universe_is_ranked_and_required(india):
    outsider = india.stock_symbols[100]
    universe = [symbol for symbol in india.stock_symbols if symbol != outsider]
    strategy = IndiaMomentumStrategy(india.universe(universe), holdings_of([outsider]))
    strategy.compute_targets(SIGNAL, india.provider())
    assert outsider in strategy.last_diagnostics["universe_notes"]
    assert outsider in strategy.last_diagnostics["ranking"]
    with pytest.raises(DataQualityError):
        strategy.compute_targets(SIGNAL, india.provider(failures={outsider: quality_error(outsider, Market.IN)}))


@pytest.mark.parametrize("symbol", ["GOLDBEES", "LIQUIDBEES", "PHARMABEES"])
def test_india_etf_failure_propagates(india, symbol):
    with pytest.raises(DataQualityError):
        IndiaEtfDualMomentumStrategy().compute_targets(
            SIGNAL, india.provider(failures={symbol: quality_error(symbol, Market.IN)}))


@pytest.mark.parametrize("symbol", ["QQQ", "BIL"])
def test_us_etf_failure_propagates(us, symbol):
    with pytest.raises(DataQualityError):
        USEtfDualMomentumStrategy().compute_targets(SIGNAL, us.provider(failures={symbol: quality_error(symbol,
                                                                                                         Market.US)}))


def test_core_and_buy_hold_failures_propagate(us, india):
    with pytest.raises(DataQualityError):
        USCoreSatelliteStrategy(us.universe()).compute_targets(
            SIGNAL, us.provider(failures={"SPY": quality_error("SPY", Market.US)}))
    with pytest.raises(DataQualityError):
        BuyAndHoldStrategy(us_instrument("SPY")).compute_targets(
            SIGNAL, us.provider(failures={"SPY": quality_error("SPY", Market.US)}))
    with pytest.raises(DataQualityError):
        BuyAndHoldStrategy(india_instrument("NIFTYBEES")).target_weights(
            SIGNAL, india.provider(failures={"NIFTYBEES": quality_error("NIFTYBEES", Market.IN)}))


def test_too_many_candidate_failures_refuse_reduced_universe(india):
    failures = {symbol: TransientSourceError("down") for symbol in india.stock_symbols[:60]}
    with pytest.raises(ValueError, match="candidate data failures"):
        IndiaMomentumStrategy(india.universe()).compute_targets(SIGNAL, india.provider(failures=failures))
    lenient = IndiaMomentumStrategy(india.universe(), config=IndiaMomentumConfig(max_candidate_failure_fraction=0.5))
    assert len(lenient.compute_targets(SIGNAL, india.provider(failures=failures))) == 30


def test_missing_signal_bar_for_required_etf_fails(india):
    frames = dict(india.frames)
    frames["NIFTYBEES"] = frames["NIFTYBEES"].drop(pd.Timestamp(SIGNAL))
    data = india.provider()
    data.frames = frames
    strategy = IndiaEtfDualMomentumStrategy(holdings_of(["NIFTYBEES"]))
    with pytest.raises(ValueError, match="Missing signal-close anchor NIFTYBEES"):
        strategy.compute_targets(SIGNAL, data)


def test_malformed_bars_are_schema_errors():
    frame = pd.DataFrame({"close": [1.0], "volume": [1.0]}, index=pd.DatetimeIndex(["2026-01-02"]))
    with pytest.raises(SchemaError, match="adj_close"):
        validate_bars(frame, "X")
    aware = pd.DataFrame({"close": [1.0], "adj_close": [1.0], "volume": [1.0]},
                         index=pd.DatetimeIndex(["2026-01-02"]).tz_localize("UTC"))
    with pytest.raises(SchemaError, match="tz-naive"):
        validate_bars(aware, "X")
    duplicated = pd.DataFrame({"close": [1.0, 1.0], "adj_close": [1.0, 1.0], "volume": [1.0, 1.0]},
                              index=pd.DatetimeIndex(["2026-01-02", "2026-01-02"]))
    with pytest.raises(SchemaError, match="unique"):
        validate_bars(duplicated, "X")


def test_universe_market_mismatch_rejected(india, us):
    strategy = IndiaMomentumStrategy(lambda _day: [us_instrument("AAPL")])
    with pytest.raises(ValueError, match="strategy market"):
        strategy.compute_targets(SIGNAL, india.provider())


def test_insufficient_calendar_window_raises(india):
    config = IndiaMomentumConfig(lookback_calendar_days=200)
    with pytest.raises(ValueError, match="Increase lookback_calendar_days"):
        IndiaMomentumStrategy(india.universe(), config=config).compute_targets(SIGNAL, india.provider())
