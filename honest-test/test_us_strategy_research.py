"""Tests for us_strategy_research: no look-ahead, purged/embargoed CV, accounting helpers, stage guards."""

import json

import numpy as np
import pandas as pd
import pytest

import us_strategy_research as usr


def synthetic_inputs(end="2013-12-31", n_stocks=45, seed=3):
    """Deterministic random-walk market. Perturbing anything after a cutoff must not change the past."""
    rng = np.random.default_rng(seed)
    calendar = pd.bdate_range("2003-01-01", "2013-12-31")
    n = len(calendar)
    market = rng.normal(0.0003, 0.011, n)
    spy = 100 * np.cumprod(1 + market)
    ief = 80 * np.cumprod(1 + rng.normal(0.0001, 0.004, n))
    names = [f"S{i:02d}" for i in range(n_stocks)]
    stock = {}
    for i, name in enumerate(names):
        beta = 0.5 + i / n_stocks
        r = beta * market + rng.normal(0.0002 * (i % 5 - 2) / 2, 0.006 + 0.0004 * i, n)
        stock[name] = 30 * np.cumprod(1 + r)
    closes = pd.DataFrame(stock, index=calendar)
    closes["SPY"] = spy
    closes.loc[calendar > pd.Timestamp("2011-06-30"), "S07"] = np.nan   # vanishes (acquired)
    opens = closes.shift(1) * (1 + rng.normal(0, 0.002, closes.shape))
    opens.iloc[0] = closes.iloc[0]
    opens = opens.where(closes.notna())
    volumes = pd.DataFrame(1e6, index=calendar, columns=closes.columns)
    stock_cal = calendar[calendar >= pd.Timestamp("2006-01-01")]
    members, counts = {}, {}
    for p in usr.monthly_signal_dates(stock_cal):
        day = stock_cal[p]
        live = {s for s in names if not (s == "S03" and day > pd.Timestamp("2010-03-01"))}
        members[day], counts[day] = live, len(live) + 1
    etf_closes = pd.DataFrame({"SPY": spy, "IEF": ief}, index=calendar)
    etf_opens = etf_closes.shift(1).fillna(etf_closes.iloc[0])
    irx = pd.Series(2.0 + np.sin(np.arange(n) / 400), index=calendar)
    cash_close, cash_open = usr.build_cash(calendar, irx, None)
    etf_closes["CASH"], etf_opens["CASH"] = cash_close, cash_open
    cut = pd.Timestamp(end)
    sc = closes.loc[stock_cal]
    inputs = usr.Inputs(
        etf_closes.loc[:cut], etf_opens.loc[:cut], sc.loc[:cut], opens.loc[stock_cal].loc[:cut],
        sc.loc[:cut], volumes.loc[stock_cal].loc[:cut],
        {d: m for d, m in members.items() if d <= cut}, counts, cash_close.pct_change().fillna(0).loc[:cut])
    return inputs


def perturb_after(frame, cutoff, factor=1.7):
    out = frame.copy()
    out.loc[out.index > cutoff] *= factor
    return out


def test_purged_kfold_purges_overlaps_and_embargoes():
    starts = np.repeat(np.arange(0, 400, 20), 5)
    ends = starts + 21
    seen = []
    for train, test in usr.purged_kfold(starts, ends, n_folds=4, embargo=21):
        seen.extend(test)
        t0, t1 = starts[test].min(), ends[test].max()
        assert not np.any((starts[train] <= t1) & (ends[train] >= t0)), "train label overlaps test span"
        assert not np.any((starts[train] > t1) & (starts[train] <= t1 + 21)), "embargo violated"
        assert len(set(train) & set(test)) == 0
    assert sorted(seen) == list(range(len(starts)))


def test_walk_forward_mask_requires_realized_labels_plus_embargo():
    end_pos = np.array([100, 178, 179, 180, 200])
    ok = np.array([True, True, True, True, False])
    mask = usr.walk_forward_mask(end_pos, ok, fit_pos=200, embargo=21)
    assert mask.tolist() == [True, True, True, False, False]


def test_stock_features_and_scores_ignore_future_prices():
    inputs = synthetic_inputs()
    cutoff = pd.Timestamp("2011-03-31")
    p = inputs.stock_closes.index.get_loc(cutoff)
    changed = perturb_after(inputs.stock_closes, cutoff)
    a = usr.stock_features(inputs.stock_closes, inputs.stock_raw, inputs.stock_volumes)
    b = usr.stock_features(changed, perturb_after(inputs.stock_raw, cutoff), inputs.stock_volumes)
    for key in a:
        pd.testing.assert_frame_equal(a[key].iloc[:p + 1], b[key].iloc[:p + 1])
    symbols = usr.eligible_at(a, inputs.stock_closes, inputs.members[cutoff], p, need757=True)
    assert len(symbols) > 30
    for name in ("S1", "S2", "S3", "S4", "S5"):
        pd.testing.assert_series_equal(
            usr.rule_scores(name, a, inputs.stock_closes, inputs.stock_closes["SPY"], p, symbols),
            usr.rule_scores(name, b, changed, changed["SPY"], p, symbols))


def test_ml_features_ignore_future_and_labels_are_forward_only():
    inputs = synthetic_inputs()
    cutoff = pd.Timestamp("2011-03-31")
    sc, raw, vol = inputs.stock_closes, inputs.stock_raw, inputs.stock_volumes
    month_ends = usr.monthly_signal_dates(sc.index)
    feats = usr.stock_features(sc, raw, vol)
    a = usr.ml_samples(sc, raw, vol, sc["SPY"], inputs.stock_opens, feats, inputs.members, month_ends, sc.index[0])
    changed = perturb_after(sc, cutoff)
    feats_b = usr.stock_features(changed, perturb_after(raw, cutoff), vol)
    b = usr.ml_samples(changed, perturb_after(raw, cutoff), vol, changed["SPY"],
                       perturb_after(inputs.stock_opens, cutoff), feats_b, inputs.members, month_ends, sc.index[0])
    p = sc.index.get_loc(cutoff)
    past_a = a[a.index.get_level_values("position") <= p]
    past_b = b[b.index.get_level_values("position") <= p]
    pd.testing.assert_frame_equal(past_a[usr.ML_FEATURES], past_b[usr.ML_FEATURES])
    # labels start at the next open and end after the signal: they must be strictly in the future
    labelled = a[a["label_rank"].notna()]
    assert (labelled["label_end_pos"].to_numpy() > labelled.index.get_level_values("position").to_numpy() + 1).all()


def test_etf_weights_ignore_future_prices():
    inputs = synthetic_inputs()
    cutoff = pd.Timestamp("2009-06-30")
    positions = usr.signal_positions(inputs.etf_closes.index, pd.Timestamp("2005-01-03"))
    a = usr.etf_weights(inputs.etf_closes, positions)
    b = usr.etf_weights(perturb_after(inputs.etf_closes, cutoff, 0.4), positions)
    p = inputs.etf_closes.index.get_loc(cutoff)
    for name in a:
        assert {k: v for k, v in a[name].items() if k <= p} == {k: v for k, v in b[name].items() if k <= p}
    assert set(a) == {"E1", "E2", "E3", "E4", "E5", "E6"}


def test_full_pipeline_truncation_invariance():
    """The holdout-stage check in miniature: equity before the cut must not depend on later data."""
    kwargs = dict(first_fit=pd.Timestamp("2009-12-01"), cv_train_end=pd.Timestamp("2010-12-31"),
                  dev_validation=("2011-01-03", "2012-06-29"))
    short = usr.run_all(synthetic_inputs(end="2012-06-29"), **kwargs)
    full = usr.run_all(synthetic_inputs(), choices=short.choices, **kwargs)
    a, b = usr.equity_table(short), usr.equity_table(full)
    assert set(a.columns) == {*usr.VARIANTS, *usr.BENCHMARKS}
    common = a.index.intersection(b.index)
    assert len(common) > 500
    np.testing.assert_allclose(b.loc[common, a.columns].to_numpy(), a.loc[common].to_numpy(), rtol=1e-12)
    assert full.ml["fits"][0]["last_train_label_end"] < full.ml["fits"][0]["fit_signal_date"]


def test_delisting_exit_sells_at_last_close_at_first_rebalance_after_history_ends():
    calendar = pd.bdate_range("2020-01-01", periods=80)
    closes = pd.DataFrame({"A": np.linspace(10, 20, 80), "B": 5.0}, index=calendar)
    closes.loc[calendar[30]:, "A"] = np.nan
    opens = closes.copy()
    out, events = usr.delisting_exits(closes, opens, [25, 40, 52])
    assert out.iat[25, 0] == opens.iat[25, 0]      # still trading: real open untouched
    assert out.iat[40, 0] == closes.iat[29, 0]     # first rebalance after the last close: last close
    assert out.iat[52, 0] == closes.iat[29, 0]
    assert not out["B"].isna().any() and (out["B"] == 5.0).all()
    assert events[0] == {"execution_date": str(calendar[40].date()), "symbol": "A",
                         "last_close_date": str(calendar[29].date()), "exit_price": closes.iat[29, 0]}
    # a stock with a close at the signal but a missing next open is left frozen (no fabricated fill)
    glitch = opens.copy()
    glitch.iat[25, 1] = np.nan
    out2, _ = usr.delisting_exits(closes, glitch, [25])
    assert np.isnan(out2.iat[25, 1])


def test_build_cash_accrues_prior_yield_and_splices_bil_continuously():
    calendar = pd.bdate_range("2007-01-01", periods=30)
    irx = pd.Series(3.6, index=calendar)
    close, opened = usr.build_cash(calendar, irx, None)
    daily = close.pct_change().iloc[2]
    expected = 3.6 / 100 / 360 - usr.BIL_EXPENSE / 365
    assert daily == pytest.approx(expected, rel=1e-9)
    assert opened.iloc[5] == close.iloc[4]
    bil = pd.DataFrame({"AdjustedClose": np.linspace(50, 50.1, 15), "AdjustedOpen": np.linspace(50, 50.1, 15)},
                       index=calendar[15:])
    close2, open2 = usr.build_cash(calendar, irx, bil)
    assert open2.iloc[15] == pytest.approx(close2.iloc[14])
    assert close2.iloc[:15].equals(close.iloc[:15])


def test_window_metrics_on_known_path():
    days = pd.bdate_range("2021-01-01", periods=5)
    daily = pd.DataFrame({"daily_return": [0.10, -0.20, 0.05, 0.0, 0.10], "equity": [110, 88, 92.4, 92.4, 101.64],
                          "turnover": [1.0, 0, 0, 0, 0], "one_way_turnover": [1.0, 0, 0, 0, 0], "fee": [5.0, 0, 0, 0, 0],
                          "gross_exposure_percent": 100.0}, index=days)
    m = usr.window_metrics(daily, pd.Series(0.0, index=days), pd.Series(0.0, index=days), days[0], days[-1])
    assert m["total_return"] == pytest.approx(0.0164)
    assert m["max_drawdown"] == pytest.approx(-0.20)
    assert m["turnover_per_year"] == pytest.approx(1.0 / (5 / 252))


def test_success_rule_requires_finalist_return_and_dsr():
    rows = [{"window": "holdout", "variant": "SPY", "total_return": 0.80, "cagr": 0.17, "max_drawdown": -0.20,
             "dsr": None}]
    for name in usr.VARIANTS:
        rows.append({"window": "holdout", "variant": name, "total_return": 0.5, "cagr": 0.10,
                     "max_drawdown": -0.30, "dsr": 0.5})
    rows[1].update(total_return=0.9, cagr=0.18, dsr=0.95)                  # E1 beats, finalist
    rows[2].update(total_return=0.78, cagr=0.165, max_drawdown=-0.14, dsr=0.92)  # E2 lower DD, finalist
    rows[3].update(total_return=0.9, cagr=0.18, dsr=0.95)                  # E3 beats but not a finalist
    rows[4].update(total_return=0.9, cagr=0.18, dsr=0.85)                  # E4 low DSR
    out = {r["variant"]: r for r in usr.evaluate_success(pd.DataFrame(rows), ["E1", "E2", "E4"])}
    assert out["E1"]["passes"] and out["E2"]["passes"]
    assert not out["E3"]["passes"] and not out["E4"]["passes"]


def test_stage_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(usr, "FINALISTS", tmp_path / "finalists.json")
    monkeypatch.setattr(usr, "HOLDOUT_RESULTS", tmp_path / "results.csv")
    with pytest.raises(SystemExit, match="dev stage first"):
        usr.stage_holdout()
    usr.FINALISTS.write_text(json.dumps({"finalists": []}), encoding="utf-8")
    with pytest.raises(SystemExit, match="already exists"):
        usr.stage_dev()
    usr.HOLDOUT_RESULTS.write_text("done", encoding="utf-8")
    with pytest.raises(SystemExit, match="only once"):
        usr.stage_holdout()


def test_trial_count_is_prior_plus_new():
    assert usr.TRIALS == 78 + 14 == 92


def test_both_stages_end_to_end_on_synthetic_data(tmp_path, monkeypatch):
    """Smoke test of the real stage code paths (outputs, guards, look-ahead check) on fake data."""
    windows = {
        "etf": {"train": ("2005-01-03", "2009-12-31"), "validation": ("2010-01-04", "2011-12-30"),
                "holdout": ("2012-01-02", "2013-12-31"), "full": ("2005-01-03", "2013-12-31")},
        "stock": {"train": ("2010-01-04", "2010-12-31"), "validation": ("2011-01-03", "2011-12-30"),
                  "holdout": ("2012-01-02", "2013-12-31"), "full": ("2010-01-04", "2013-12-31")},
    }
    monkeypatch.setattr(usr, "WINDOWS", windows)
    monkeypatch.setattr(usr, "DEV_END", pd.Timestamp("2011-12-30"))
    for name, value in {"OUTPUT": tmp_path, "FINALISTS": tmp_path / "finalists.json",
                        "DEV_EQUITY": tmp_path / "dev_equity.csv.gz", "HOLDOUT_RESULTS": tmp_path / "results.csv",
                        "PREREG": tmp_path / "PREREGISTRATION.md"}.items():
        monkeypatch.setattr(usr, name, value)
    usr.PREREG.write_text("fixed plan", encoding="utf-8")
    monkeypatch.setattr(usr, "load_inputs", lambda stage: synthetic_inputs(
        end="2011-12-30" if stage == "dev" else "2013-12-31"))
    usr.stage_dev()
    fixed = json.loads(usr.FINALISTS.read_text(encoding="utf-8"))
    assert len(fixed["finalists"]) == 3 and set(fixed["choices"]) == {"C1_satellite", "C2_sleeve"}
    dev = pd.read_csv(tmp_path / "dev_results.csv")
    assert set(dev["window"]) == {"train", "validation"}
    usr.stage_holdout()
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["lookahead_check"]["identical_within_1e-9"]
    assert summary["trials"]["total_for_dsr"] == 92
    results = pd.read_csv(tmp_path / "results.csv")
    assert set(results["window"]) == {"train", "validation", "holdout", "full"}
    trial_rows = results[(results["window"] == "holdout") & (results["kind"] == "trial")]
    assert trial_rows["dsr"].notna().all() and len(trial_rows) == 14
    assert "<svg" in (tmp_path / "charts.html").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="only once"):
        usr.stage_holdout()
