"""Focused tests for the India momentum v2 research round (synthetic data; no network, no cache)."""

import math

import india_momentum_v2 as v2
import numpy as np
import pandas as pd
import pytest


def ts(text):
    return pd.Timestamp(text)


def test_short_and_long_term_classification_and_rates():
    book = v2.TaxBook()
    book.buy("A", 10, 100.0, ts("2024-05-01"))
    book.buy("B", 10, 100.0, ts("2023-05-01"))
    book.sell("A", 10, 150.0, ts("2024-12-01"))      # 7 months: short term, gain 500
    book.sell("B", 10, 30_000.0, ts("2024-12-01"))   # > 12 months: long term, gain 299,000
    tax = book.due_before(ts("2025-04-02"))
    expected = (500 * 0.20 + (299_000 - 125_000) * 0.125) * 1.04
    assert tax == pytest.approx(expected)
    assert book.due_before(ts("2025-05-02")) == 0  # settled only once


def test_exactly_twelve_months_is_short_term():
    book = v2.TaxBook()
    book.buy("A", 1, 100.0, ts("2023-06-01"))
    book.sell("A", 1, 200.0, ts("2024-06-01"))
    assert book.realized[2024]["st"] == pytest.approx(100)
    assert book.realized[2024]["lt"] == 0


def test_short_term_loss_offsets_long_term_but_not_vice_versa_and_carries_forward():
    book = v2.TaxBook()
    book.realized[2020] = {"st": -50_000.0, "lt": 300_000.0, "slab": 0.0}
    assert book.settle(2020) == pytest.approx((250_000 - 125_000) * 0.125 * 1.04)
    book.realized[2021] = {"st": 100_000.0, "lt": -80_000.0, "slab": 0.0}
    assert book.settle(2021) == pytest.approx(100_000 * 0.20 * 1.04)   # LT loss cannot absorb ST gain
    book.realized[2022] = {"st": 0.0, "lt": 200_000.0, "slab": 0.0}
    assert book.settle(2022) == pytest.approx(0.0)                      # 200k - 80k carried = 120k < exemption
    book.realized[2023] = {"st": -10_000.0, "lt": 0.0, "slab": 0.0}
    book.settle(2023)
    book.realized[2032] = {"st": 10_000.0, "lt": 0.0, "slab": 0.0}
    assert book.settle(2032) == pytest.approx(10_000 * 0.20 * 1.04)    # 9 years later: expired


def test_cash_sleeve_taxed_at_slab_without_set_off():
    book = v2.TaxBook()
    book.buy(v2.CASH, 100, 10.0, ts("2020-05-01"))
    book.buy("A", 10, 100.0, ts("2020-05-01"))
    book.sell(v2.CASH, 100, 11.0, ts("2020-10-01"))
    book.sell("A", 10, 50.0, ts("2020-10-01"))
    assert book.due_before(ts("2021-04-05")) == pytest.approx(100 * 0.30 * 1.04)
    assert book.carry == [[2020, "st", pytest.approx(500.0)]]


def test_fifo_lots_and_holding_period():
    book = v2.TaxBook()
    book.buy("A", 5, 10.0, ts("2020-01-01"))
    book.buy("A", 5, 20.0, ts("2020-06-01"))
    book.sell("A", 7, 30.0, ts("2021-03-01"))
    assert book.realized[2020]["lt"] == pytest.approx(5 * 20)   # first lot > 12 months
    assert book.realized[2020]["st"] == pytest.approx(2 * 10)
    assert book.lots["A"][0][0] == pytest.approx(3)
    with pytest.raises(ValueError):
        book.sell("A", 10, 30.0, ts("2021-03-02"))


def test_regime_uses_only_history_and_fails_closed():
    days = pd.bdate_range("2020-01-01", periods=260)
    prices = pd.Series(np.r_[np.linspace(100, 200, 230), np.linspace(200, 120, 30)], index=days)
    assert v2.regime_off(prices, days[220]) is False
    assert v2.regime_off(prices, days[-1]) is True
    future_changed = prices.copy()
    future_changed.iloc[221:] = 1.0
    assert v2.regime_off(future_changed, days[220]) is False
    missing = prices.copy()
    missing.iloc[-1] = np.nan
    assert v2.regime_off(missing, days[-1]) is True       # one stale day: last close within 5 sessions
    missing.iloc[-5:] = np.nan
    with pytest.raises(ValueError):
        v2.regime_off(missing, days[-1])
    with pytest.raises(ValueError):
        v2.regime_off(prices, days[100])


def test_vol_exposure_caps_at_one_and_needs_history():
    days = pd.bdate_range("2020-01-01", periods=200)
    rng = np.random.default_rng(1)
    calm = pd.Series(rng.normal(0, 0.005, 200), index=days)
    wild = pd.Series(rng.normal(0, 0.04, 200), index=days)
    assert v2.vol_exposure(calm, days[-1])[0] == 1.0
    exposure, vol = v2.vol_exposure(wild, days[-1])
    assert exposure == pytest.approx(v2.VOL_TARGET / vol)
    assert exposure < 0.5
    assert v2.vol_exposure(wild, days[30]) == (1.0, None)


def _toy_data():
    days = pd.bdate_range("2020-01-01", periods=300)
    regime = pd.Series(np.linspace(100, 200, 300), index=days)
    vol = pd.DataFrame({"A": 0.2, "B": 0.4, "C": 0.8}, index=days)
    d = v2.ResearchData(days, *(pd.DataFrame() for _ in range(7)), cash_nav=pd.Series(dtype=float),
                        regime_close=regime)
    return days, d, {"vol63": vol}


def test_inverse_vol_weights_keep_v0_gross_and_names():
    days, d, f = _toy_data()
    signals = [{"position": 280, "signal_date": days[279], "holdings": ["A", "B", "C"]}]
    targets, _ = v2.variant_targets("V3", signals, f, d, None)
    weights = targets[280]["weights"]
    assert set(weights) == {"A", "B", "C"}
    assert sum(weights.values()) == pytest.approx(3 / 30)
    assert weights["A"] == pytest.approx(2 * weights["B"]) == pytest.approx(4 * weights["C"])


def test_regime_and_vol_variants_route_to_cash():
    days, d, f = _toy_data()
    d.regime_close.iloc[-30:] = 50.0                     # crash below SMA200
    signals = [{"position": 299, "signal_date": days[298], "holdings": ["A", "B"]}]
    v1, _ = v2.variant_targets("V1", signals, f, d, None)
    assert v1[299]["weights"] == {v2.CASH: 1.0}
    rng = np.random.default_rng(2)
    shadow = pd.Series(rng.normal(0, 0.04, 300), index=days)
    v2_targets, log = v2.variant_targets("V2", signals, f, d, shadow)
    exposure = log[0]["exposure"]
    assert exposure < 1
    assert v2_targets[299]["weights"][v2.CASH] == pytest.approx(1 - exposure)
    assert v2_targets[299]["weights"]["A"] == pytest.approx(exposure / 30)
    v4, _ = v2.variant_targets("V4", signals, f, d, shadow)
    assert v4[299]["weights"] == {v2.CASH: 1.0}


def test_after_tax_account_pays_tax_at_first_rebalance_of_next_financial_year():
    days = pd.bdate_range("2023-03-01", "2024-06-28")
    price = pd.Series(np.linspace(100, 200, len(days)), index=days)
    closes = pd.DataFrame({"X": price, v2.CASH: 10.0})
    opens = closes.copy()
    adv = pd.DataFrame({"X": 2e9, v2.CASH: np.nan}, index=days)
    month_ends = [days.get_loc(g.index[-1]) for _, g in pd.Series(days, index=days).groupby(days.to_period("M"))]
    targets = {}
    for i, position in enumerate(month_ends[:-1]):
        weights = {"X": 1.0} if i % 2 == 0 else {v2.CASH: 1.0}
        targets[position + 1] = {"signal_date": days[position], "weights": weights}
    pre = v2.run_account(closes, opens, adv, targets, days[0], days[-1], taxed=False)
    post = v2.run_account(closes, opens, adv, targets, days[0], days[-1], taxed=True)
    paid = post["taxes_paid"]
    assert paid and paid[0]["date"] == "2024-04-01"   # FY2023 gains settled at the first FY2024 fill
    assert all(pd.Timestamp(p["date"]).month == 4 for p in paid)
    assert post["liquidation_value"] < pre["liquidation_value"]
    assert post["daily"]["equity"].iloc[-1] < pre["daily"]["equity"].iloc[-1]


def test_liquid_fund_rebase_is_removed(monkeypatch):
    nav = pd.Series([10.0, 10.01, 1001.5, 1002.0], index=pd.to_datetime(["2006-04-03", "2006-04-04",
                                                                         "2006-04-05", "2006-04-06"]))
    monkeypatch.setattr(v2.data, "fund_nav", lambda name: nav.copy())
    calendar = pd.DatetimeIndex(nav.index)
    series, audit = v2.liquid_fund_nav(calendar)
    assert audit["rebases"] == [{"date": "2006-04-05", "factor": 100}]
    assert series.pct_change().abs().max() < 0.01
    bad = nav.copy()
    bad.iloc[2] = 30.0
    monkeypatch.setattr(v2.data, "fund_nav", lambda name: bad.copy())
    with pytest.raises(ValueError):
        v2.liquid_fund_nav(calendar)


def test_crash_window_drawdown_starts_from_prior_close():
    days = pd.bdate_range("2019-12-20", "2020-07-31")
    equity = pd.Series(100.0, index=days)
    equity.loc["2020-02-03":"2020-03-20"] = np.linspace(100, 60, len(equity.loc["2020-02-03":"2020-03-20"]))
    equity.loc["2020-03-21":] = 70.0
    account = {"daily": pd.DataFrame({"equity": equity})}
    rows = {r["window"]: r for r in v2.crash_rows(account, "x")}
    covid = rows["2020 COVID crash"]
    assert covid["max_drawdown_percent"] == pytest.approx(-40.0)
    assert covid["return_percent"] == pytest.approx(-30.0)
    assert "2008 global financial crisis" not in rows


def test_fund_account_long_term_tax_and_exemption():
    days = pd.bdate_range("2021-04-01", "2023-04-28")
    nav = pd.Series(np.linspace(10, 20, len(days)), index=days)
    acct = v2.fund_account(nav, days, days[0], days[-1], taxed=True)
    final = acct["daily"]["equity"].iloc[-1]
    gain = final - v2.CAPITAL                 # STT is not deductible
    assert acct["exit_tax"] == pytest.approx((gain - 125_000) * 0.125 * 1.04)
    assert math.isclose(acct["liquidation_value"], final - acct["exit_costs"] - acct["exit_tax"])


def test_infer_splits_matches_open_gaps_but_not_intraday_crashes():
    days = pd.bdate_range("2005-01-03", periods=6)
    close = pd.DataFrame({"SPLIT": [100, 101, 10.2, 10.3, 10.1, 10.0],      # 1:10 split, open 10.4
                          "BONUS": [300, 301, 160, 158, 157, 156],          # 1:1 bonus, open 158 (gap 1.905)
                          "CRASH": [200, 201, 60, 55, 50, 52],              # opens near prior close, crashes
                          "HALF": [100, 100, 99, 66, 66, 66]}, index=days, dtype=float)   # gap 1.5: 1:2 bonus
    open_ = close.copy()
    open_.loc[days[2], ["SPLIT", "BONUS", "CRASH"]] = [10.4, 158.0, 195.0]
    open_.loc[days[3], "HALF"] = 66.6
    found = {(a.symbol, str(a.ex_date)): a.value for a in v2.infer_splits(close, open_, [])}
    assert found == {("SPLIT", "2005-01-05"): 10.0, ("BONUS", "2005-01-05"): 2.0, ("HALF", "2005-01-06"): 1.5}
    already = [{"symbol": "SPLIT", "trading_day": "2005-01-05", "kind": "split"}]
    assert ("SPLIT", "2005-01-05") not in {(a.symbol, str(a.ex_date)) for a in v2.infer_splits(close, open_, already)}


def test_lookahead_check_fails_closed_when_nothing_compared_or_decisions_differ():
    cutoff = ts("2010-12-31")
    empty = {"accounts": {}, "logs": {}}
    assert v2.lookahead_check(empty, empty, cutoff)["passed"] is False
    days = pd.bdate_range("2010-01-01", "2011-03-31")
    equity = pd.DataFrame({"equity": np.linspace(1e6, 1.2e6, len(days))}, index=days)
    full = {"accounts": {("A_holdout", "V0", "pre_tax"): {"daily": equity}},
            "logs": {"V1": [{"signal_date": "2010-06-30", "risk_off": False}]}}
    truncated = {"accounts": {("A_holdout", "V0", "pre_tax"): {"daily": equity.loc[:cutoff]}},
                 "logs": {"V1": [{"signal_date": "2010-06-30", "risk_off": False}]}}
    assert v2.lookahead_check(full, truncated, cutoff)["passed"] is True
    truncated["logs"]["V1"][0]["risk_off"] = True
    assert v2.lookahead_check(full, truncated, cutoff)["passed"] is False


def test_fund_prior_nav_entry_captures_first_day_move():
    days = pd.bdate_range("2021-03-29", "2021-04-30")
    nav = pd.Series(np.linspace(10, 11, len(days)), index=days)
    fill = days[3]
    same = v2.fund_account(nav, days, fill, days[-1], taxed=False)
    prior = v2.fund_account(nav, days, fill, days[-1], taxed=False, prior_nav_entry=True)
    assert prior["daily"]["equity"].iloc[0] > same["daily"]["equity"].iloc[0] == pytest.approx(v2.CAPITAL)
