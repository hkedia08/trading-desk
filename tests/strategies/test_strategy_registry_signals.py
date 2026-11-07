"""Registry, ported signal-function exactness against research, and Decimal weight conversion."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from trading_system.core.models import Market
from trading_system.strategies import (
    STRATEGY_NAMES,
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumStrategy,
    IndiaMomentumStrategy,
    USCoreSatelliteStrategy,
    USEtfDualMomentumStrategy,
    build_strategy,
    signals,
    us_instrument,
)
from trading_system.strategies.instruments import INDIA_ETFS, US_ETF_RISK


def test_build_strategy_names(india):
    universe = india.universe()
    built = {
        "in_momentum": build_strategy("in_momentum", Market.IN, universe_provider=universe),
        "in_etf_dual_momentum": build_strategy("in_etf_dual_momentum", "IN"),
        "in_buy_hold": build_strategy("in_buy_hold"),
        "us_etf_dual_momentum": build_strategy("us_etf_dual_momentum", Market.US),
        "us_core_satellite": build_strategy("us_core_satellite", universe_provider=lambda _day: []),
        "us_buy_hold": build_strategy("us_buy_hold", Market.US, holdings_provider=lambda: {"SPY"}),
    }
    assert set(built) == set(STRATEGY_NAMES)
    assert isinstance(built["in_momentum"], IndiaMomentumStrategy)
    assert isinstance(built["in_etf_dual_momentum"], IndiaEtfDualMomentumStrategy)
    assert isinstance(built["us_etf_dual_momentum"], USEtfDualMomentumStrategy)
    assert isinstance(built["us_core_satellite"], USCoreSatelliteStrategy)
    assert isinstance(built["in_buy_hold"], BuyAndHoldStrategy)
    assert built["in_buy_hold"].instrument.symbol == "NIFTYBEES"
    assert built["us_buy_hold"].instrument.symbol == "SPY"
    assert all(strategy.strategy_id == name for name, strategy in built.items())
    assert [s.symbol for s in built["in_etf_dual_momentum"].instruments] == list(INDIA_ETFS)
    assert [s.symbol for s in built["us_etf_dual_momentum"].risk_instruments] == list(US_ETF_RISK)
    assert built["us_etf_dual_momentum"].defensive == "BIL"
    assert all(i.currency == "USD" for i in built["us_etf_dual_momentum"].instruments)
    assert build_strategy("in_momentum", universe_provider=universe, strategy_id="IN-mom").strategy_id == "IN-mom"


def test_build_strategy_errors():
    with pytest.raises(ValueError, match="Unknown strategy"):
        build_strategy("nope")
    with pytest.raises(ValueError, match="trades IN"):
        build_strategy("in_buy_hold", Market.US)
    with pytest.raises(ValueError, match="universe_provider"):
        build_strategy("in_momentum")
    with pytest.raises(TypeError, match="Unexpected"):
        build_strategy("in_etf_dual_momentum", universe_provider=lambda _day: [])
    with pytest.raises(ValueError, match="must be a IN"):
        build_strategy("in_buy_hold", instrument=us_instrument("SPY"))


def test_ported_features_equal_research_exactly(india, us, honest):
    sessions = pd.DatetimeIndex([pd.Timestamp(day) for day in india.sessions if day <= date(2026, 9, 30)])
    symbols = [*india.stock_symbols[:40], "NIFTYBEES", "LIQUIDBEES"]
    adj = pd.DataFrame({s: india.frames[s].adj_close.reindex(sessions) for s in symbols})
    raw = pd.DataFrame({s: india.frames[s].close.reindex(sessions) for s in symbols})
    vol = pd.DataFrame({s: india.frames[s].volume.reindex(sessions) for s in symbols})
    ported, original = signals.india_features(adj, raw, vol), honest.india.features(adj, raw, vol)
    assert set(ported) == set(original)
    for key in original:
        pd.testing.assert_frame_equal(ported[key], original[key])
    when = sessions[-1]
    rank_p, stage_p = signals.india_stock_rank(ported, when)
    rank_o, stage_o = honest.india.stock_rank(original, when)
    pd.testing.assert_series_equal(rank_p, rank_o)
    assert stage_p["quality_pass"] == stage_o["quality_pass"]
    momentum = original["momentum"].loc[when, ["NIFTYBEES", "LIQUIDBEES", *symbols[:5]]]
    assert signals.dual_weights(momentum, "LIQUIDBEES") == honest.india.dual_weights(momentum)

    us_symbols = us.stock_symbols[:40]
    us_index = pd.DatetimeIndex([pd.Timestamp(day) for day in us.sessions if day <= date(2026, 9, 30)])
    us_adj = pd.DataFrame({s: us.frames[s].adj_close.reindex(us_index) for s in us_symbols})
    us_raw = pd.DataFrame({s: us.frames[s].close.reindex(us_index) for s in us_symbols})
    us_vol = pd.DataFrame({s: us.frames[s].volume.reindex(us_index) for s in us_symbols})
    flags = pd.DataFrame(False, index=us_index, columns=us_symbols)
    ported_us = signals.us_stock_features(us_adj, us_raw, us_vol, flags)
    original_us = honest.improvements.stock_features(us_adj, us_raw, us_vol, flags)
    for key in original_us:
        pd.testing.assert_frame_equal(ported_us[key], original_us[key])
    rank_p, _ = signals.us_liquid_rank(ported_us, us_index[-1])
    rank_o, _ = honest.improvements.liquid_rank(original_us, us_index[-1])
    pd.testing.assert_series_equal(rank_p, rank_o)
    previous = [*list(rank_o.index[20:30]), "ZZZ"]
    assert signals.buffered_holdings(rank_p, previous, 15, 25) == honest.improvements.buffered_holdings(
        rank_o, previous, 15, 25)
    etf_momentum = pd.Series({"SPY": 0.1, "QQQ": 0.05, "TLT": np.nan, "IEF": 0.02, "BIL": 0.04})
    assert signals.dual_weights(etf_momentum, "BIL") == honest.improvements.dual_weights(etf_momentum)
    with pytest.raises(ValueError):
        signals.dual_weights(etf_momentum.drop("BIL"), "BIL")


def test_exact_trailing_volatility_matches_rolling(us):
    index = pd.DatetimeIndex([pd.Timestamp(day) for day in us.sessions[:300]])
    closes = pd.DataFrame({s: us.frames[s].adj_close.reindex(index) for s in us.stock_symbols[:30]})
    rolling = closes.pct_change(fill_method=None).rolling(63, min_periods=63).std() * np.sqrt(252)
    exact = signals.trailing_volatility(closes, index[-1])
    np.testing.assert_allclose(exact.to_numpy(), rolling.iloc[-1].to_numpy(), rtol=1e-12, equal_nan=True)
    flat = pd.DataFrame({"F": [1.0, 2.0, 3.0, *[5.0] * 70]})
    assert signals.trailing_volatility(flat, flat.index[-1])["F"] == 0.0
    short = pd.DataFrame({"S": [1.0, 2.0]})
    assert np.isnan(signals.trailing_volatility(short, short.index[-1])["S"])


def test_decimal_weights_truncate_and_never_exceed_one():
    assert signals.to_decimal_weight(1 / 3) == Decimal("0.3333333333")
    assert signals.to_decimal_weight(2 / 3) == Decimal("0.6666666666")
    assert signals.to_decimal_weight(0.004) == Decimal("0.0040000000")
    assert sum([signals.to_decimal_weight(1 / 30)] * 30) <= 1
    assert signals.to_decimal_weight(0.8) + 50 * signals.to_decimal_weight(0.004) == Decimal(1)
    with pytest.raises(ValueError):
        signals.to_decimal_weight(float("nan"))
    with pytest.raises(ValueError):
        signals.to_decimal_weight(-0.1)
    assert signals.required_sessions() == 254
