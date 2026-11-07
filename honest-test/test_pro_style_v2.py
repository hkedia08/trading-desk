import numpy as np
import pandas as pd

from pro_style_v2 import backtest, signals, stats


def idx(n):
    return pd.bdate_range("2020-01-01", periods=n)


def test_drawdown_counts_first_day_fall():
    r = pd.Series([-0.10, 0.05], index=idx(2))
    assert round(stats(r)["max_drawdown_%"], 6) == -10.0


def test_cost_only_on_trades():
    out = backtest(pd.Series([1.0, 1.0, 1.0], index=idx(3)), pd.Series([0.0, 0.0, 0.0], index=idx(3)), fee=0.001)
    assert np.isclose(out["cost"].sum(), 0.001)
    assert np.isclose(out["turnover"].sum(), 1.0)


def test_weight_drifts_with_price():
    out = backtest(pd.Series([0.5, 0.5], index=idx(2)), pd.Series([1.0, 0.0], index=idx(2)), buffer=0.4, fee=0.0)
    # 50/50, index doubles -> 2/3 invested; buffer blocks re-trade so drifted weight is held
    assert np.isclose(out["w"].iloc[1], 2 / 3)
    out2 = backtest(pd.Series([0.5, 0.0], index=idx(2)), pd.Series([1.0, 0.0], index=idx(2)), buffer=0.0, fee=0.0)
    assert np.isclose(out2["turnover"].iloc[1], 2 / 3)


def test_signal_has_no_lookahead():
    close = pd.Series(np.linspace(100, 200, 400), index=idx(400))
    base = signals(close)
    changed = close.copy()
    changed.iloc[-1] = 1.0
    assert base.iloc[:-1].equals(signals(changed).iloc[:-1])


def test_no_leverage():
    close = pd.Series(100 * np.exp(np.cumsum(np.full(400, 0.0001))), index=idx(400))
    assert signals(close).dropna().max() <= 1.0
