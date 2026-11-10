"""Tests for us_sec_research: filing-date PIT factors, PEAD timing, CIK/Tiingo rules, no look-ahead, stages."""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

import us_sec_research as sec
from test_us_strategy_research import synthetic_inputs
from trading_system.data.sec_edgar import fundamental_factors


def fact(val, end, filed, start=None, form="10-K"):
    row = {"val": val, "end": end, "filed": filed, "form": form, "fy": int(end[:4]), "fp": "FY",
           "accn": f"{filed}-{end}-{val}"}
    if start:
        row["start"] = start
    return row


def companyfacts(scale=1.0, years=range(2008, 2023), restated_2015=None):
    tags = {"Assets": [], "GrossProfit": [], "NetIncomeLoss": [], "StockholdersEquity": []}
    for y in years:
        end, start, filed = f"{y}-12-31", f"{y}-01-01", f"{y + 1}-02-20"
        tags["Assets"].append(fact(1000 * scale * (1 + 0.05 * (y - 2008)), end, filed))
        tags["GrossProfit"].append(fact(300 * scale, end, filed, start))
        tags["NetIncomeLoss"].append(fact(90 * scale + y - 2008, end, filed, start))
        tags["StockholdersEquity"].append(fact(500 * scale, end, filed))
        tags["NetIncomeLoss"].append(fact(5 * scale, f"{y}-06-30", f"{y}-08-01", f"{y}-04-01", form="10-Q"))
    if restated_2015 is not None:
        tags["GrossProfit"].append(fact(restated_2015, "2015-12-31", "2017-03-01", "2015-01-01", form="10-K/A"))
    return {"facts": {"us-gaap": {t: {"units": {"USD": rows}} for t, rows in tags.items()}}}


@pytest.mark.parametrize("as_of", [date(2011, 2, 19), date(2011, 2, 20), date(2016, 6, 30), date(2017, 3, 2)])
def test_factors_at_matches_repo_fundamental_factors(as_of):
    cf = companyfacts(restated_2015=420.0)
    mine = sec.factors_at(sec.fact_lists(cf), as_of)
    ref = fundamental_factors(cf, as_of)
    assert mine["gpa"] == pytest.approx(ref["gross_profitability"]) if ref["gross_profitability"] else mine["gpa"] is None
    assert mine["roe"] == pytest.approx(ref["roe"]) if ref["roe"] else mine["roe"] is None


def test_factors_ignore_filings_after_as_of():
    cf = companyfacts()
    later = companyfacts()
    later["facts"]["us-gaap"]["GrossProfit"]["units"]["USD"].append(
        fact(999, "2015-12-31", "2016-07-01", "2015-01-01", form="10-K/A"))
    before = date(2016, 6, 30)
    assert sec.factors_at(sec.fact_lists(cf), before) == sec.factors_at(sec.fact_lists(later), before)
    assert sec.factors_at(sec.fact_lists(later), date(2016, 7, 2))["gpa"] != sec.factors_at(
        sec.fact_lists(cf), date(2016, 7, 2))["gpa"]
    lev = sec.factors_at(sec.fact_lists(cf), before)["leverage"]
    assert lev == pytest.approx(1 - 500 / (1000 * 1.35))


def test_factor_panel_uses_day_before_signal():
    calendar = pd.DatetimeIndex(["2011-02-18", "2011-02-21", "2011-02-22"])
    lists = {1: sec.fact_lists(companyfacts(years=range(2010, 2012)))}
    members = {d: {"AAA"} for d in calendar}
    panel = sec.factor_panel(calendar, [1, 2], members, {"AAA": 1}, lists)
    # FY2010 10-K filed 2011-02-20: usable from the 2011-02-22 signal (as_of 02-21), and at 02-21 (as_of 02-20)
    assert (1, "AAA") in panel["gpa"].index and (2, "AAA") in panel["gpa"].index
    early = sec.factor_panel(pd.DatetimeIndex(["2011-02-20"]), [0], {pd.Timestamp("2011-02-20"): {"AAA"}},
                             {"AAA": 1}, lists)
    assert early["gpa"].empty  # as_of 2011-02-19: the filing is not yet public


def test_select_cik_tiers_validity_and_ties():
    months = list(pd.date_range("2012-01-31", "2015-12-31", freq="BME"))
    filings = {1: [date(2005, 3, 1)], 2: [date(2012, 3, 1), date(2013, 3, 1)], 3: [date(2013, 3, 1)],
               4: [date(2012, 3, 1), date(2013, 3, 1)], 5: [date(2014, 3, 1), date(2015, 3, 1)]}
    cand = pd.DataFrame({"symbol": "X", "cik": [1, 2, 3], "tier": [1, 2, 2]})
    assert sec.select_cik(cand, months, filings) == (2, "tier 2")      # tier-1 candidate has no filing in span
    tie = pd.DataFrame({"symbol": "X", "cik": [2, 4], "tier": [2, 2]})
    assert sec.select_cik(tie, months, filings) == (None, "tie in tier 2")
    lower = pd.DataFrame({"symbol": "X", "cik": [5, 2], "tier": [1, 3]})
    assert sec.select_cik(lower, months, filings)[0] == 5
    assert sec.select_cik(cand, [], filings) == (None, "no candidates")


def test_accept_tiingo_requires_90_percent_of_member_month_ends():
    days = pd.bdate_range("2012-01-01", "2014-12-31")
    frame = pd.DataFrame({"Close": 1.0}, index=days)
    months = [d for d in pd.date_range("2012-01-31", "2014-12-31", freq="BME")]
    assert sec.accept_tiingo(frame, months)[0]
    assert not sec.accept_tiingo(frame.loc[:"2014-08-01"], months)[0]   # 31/36 < 90%
    assert not sec.accept_tiingo(frame, [])[0]
    # Good Friday 2018-03-30: the month's last trading session is Thursday 03-29 (exact match required)
    sessions = pd.bdate_range("2018-03-01", "2018-04-30").drop(pd.Timestamp("2018-03-30"))
    ends = sec.trading_month_ends(sessions, [pd.Timestamp("2018-03-30"), pd.Timestamp("2018-04-30")])
    assert ends == [pd.Timestamp("2018-03-29"), pd.Timestamp("2018-04-30")]
    holiday = pd.DataFrame({"Close": 1.0}, index=pd.DatetimeIndex(["2018-03-29"]))
    assert sec.accept_tiingo(holiday, ends[:1])[0]
    stale = pd.DataFrame({"Close": 1.0}, index=pd.DatetimeIndex(["2018-03-28"]))
    assert not sec.accept_tiingo(stale, ends[:1])[0]


def test_manifest_detects_changed_or_missing_inputs(tmp_path, monkeypatch):
    import us_sec_data as data

    monkeypatch.setattr(data, "CACHE", tmp_path)
    monkeypatch.setattr(data, "TIINGO_DIR", tmp_path / "tiingo")
    monkeypatch.setattr(data, "SEC_DIR", tmp_path / "sec")
    monkeypatch.setattr(sec, "MANIFEST", tmp_path / "manifest.json")
    files = {"tiingo/OLD.json.gz": b"a", "sec/facts/1.json.gz": b"b", "sec/events/1.json.gz": b"c",
             "cik_candidates.csv": b"d"}
    for name, content in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(content)
    manifest = {"tiingo": {"OLD": {"sha256": sec.file_sha(tmp_path / "tiingo/OLD.json.gz")}},
                "facts": {"1": sec.file_sha(tmp_path / "sec/facts/1.json.gz")},
                "events": {"1": sec.file_sha(tmp_path / "sec/events/1.json.gz")},
                "cik_candidates_sha256": sec.file_sha(tmp_path / "cik_candidates.csv")}
    sec.MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    assert sec.verified_manifest()["facts"] == manifest["facts"]
    (tmp_path / "sec/events/1.json.gz").write_bytes(b"changed")
    with pytest.raises(SystemExit, match="changed or missing"):
        sec.verified_manifest()
    (tmp_path / "sec/events/1.json.gz").unlink()
    with pytest.raises(SystemExit, match="changed or missing"):
        sec.verified_manifest()


def test_tiingo_frame_maps_columns_and_rejects_errors():
    payload = [{"date": f"2012-01-0{i}T00:00:00.000Z", "open": 10.0 + i, "high": 11.0 + i, "low": 9.0 + i,
                "close": 10.5 + i, "volume": 1000, "adjClose": (10.5 + i) / 2, "divCash": 0.0, "splitFactor": 1.0}
               for i in range(3, 6)]
    frame = sec.tiingo_frame({"symbol": "OLD", "payload": payload}, pd.Timestamp("2006-01-01"),
                             pd.Timestamp("2026-11-05"))
    assert list(frame.columns) == ["Open", "Close", "Volume", "AdjustedClose", "AdjustedOpen"]
    assert frame["AdjustedOpen"].iloc[0] == pytest.approx(13.0 / 2)
    assert sec.tiingo_frame({"symbol": "OLD", "error": "404"}, pd.Timestamp("2006-01-01"),
                            pd.Timestamp("2026-11-05")) is None


def test_pead_window_timing_and_no_lookahead():
    days = pd.bdate_range("2015-01-01", periods=200)
    closes = pd.DataFrame({"A": np.linspace(10, 20, 200), "SPY": np.linspace(100, 110, 200)}, index=days)
    events = sec.ear_events(closes, closes["SPY"], {"A": [days[50]]})
    assert events.loc[0, "ready"] == 51
    expected = closes["A"].iloc[51] / closes["A"].iloc[49] - closes["SPY"].iloc[51] / closes["SPY"].iloc[49]
    assert events.loc[0, "ear"] == pytest.approx(expected)
    assert sec.pead_scores(events, 50, ["A"]).empty                 # window not complete at signal 50
    assert "A" in sec.pead_scores(events, 51, ["A"]).index
    assert "A" in sec.pead_scores(events, 51 + 62, ["A"]).index
    assert sec.pead_scores(events, 51 + 63, ["A"]).empty            # older than 63 sessions
    later = closes.copy()
    later.iloc[60:] *= 3
    assert sec.ear_events(later, later["SPY"], {"A": [days[50]]}).equals(events)


def test_sized_holdings_and_start_rule():
    assert sec.sized_holdings(480) == (96, 144)
    assert sec.sized_holdings(1000) == (100, 150)
    assert sec.sized_holdings(12) == (2, 4)
    counts = {"F1": {1: 250, 2: 300}, "F2": {1: 250, 2: 300}, "F3": {1: 199, 2: 300}, "P1": {1: 300, 2: 300}}
    assert sec.first_start(counts, [1, 2]) == 2
    assert sec.first_start({k: {} for k in counts}, [1, 2]) is None


def make_sec_inputs(end, monkeypatch=None):
    core = synthetic_inputs(end=end)
    symbols = sorted(c for c in core.stock_closes.columns if c != "SPY")
    lists = {i: sec.fact_lists(companyfacts(scale=1 + i / 10, years=range(2005, 2014))) for i in range(len(symbols))}
    earnings = {s: [d for d in pd.date_range("2007-01-20", "2013-12-31", freq="QS-JAN") + pd.Timedelta(days=20 + i)
                    if d <= pd.Timestamp(end)] for i, s in enumerate(symbols)}
    return sec.SecInputs(core, set(core.stock_closes.columns), [], {s: i for i, s in enumerate(symbols)}, [],
                         lists, earnings, {})


def test_full_run_truncation_invariance(monkeypatch):
    monkeypatch.setattr(sec, "MIN_VALID", 10)
    validation = ("2011-01-03", "2012-06-29")
    short = sec.run_all(make_sec_inputs("2012-06-29"), validation=validation)
    full = sec.run_all(make_sec_inputs("2013-12-31"), choices=short.choices, validation=validation)
    a, b = sec.equity_table(short), sec.equity_table(full)
    assert set(a.columns) == {*sec.VARIANTS, *sec.BENCHMARKS}
    common = a.index.intersection(b.index)
    assert len(common) > 300
    np.testing.assert_allclose(b.loc[common, a.columns].to_numpy(), a.loc[common].to_numpy(), rtol=1e-12)
    assert short.start_signal is not None and short.pead_events > 0
    for name in ("F1", "F2", "F3", "P1", "C3"):
        assert sum(1 for t in full.accounts[name][1] if t.get("action") == "BUY") > 20, name


def test_stage_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(sec, "FINALISTS", tmp_path / "finalists.json")
    monkeypatch.setattr(sec, "RESULTS", tmp_path / "results.csv")
    monkeypatch.setattr(sec, "MANIFEST", tmp_path / "manifest.json")
    with pytest.raises(SystemExit, match="prepare first"):
        sec.verified_manifest()
    with pytest.raises(SystemExit, match="dev stage first"):
        sec.stage_second_look()
    sec.FINALISTS.write_text(json.dumps({}), encoding="utf-8")
    with pytest.raises(SystemExit, match="run once"):
        sec.stage_dev()
    sec.RESULTS.write_text("done", encoding="utf-8")
    with pytest.raises(SystemExit, match="only once"):
        sec.stage_second_look()


def test_trial_count():
    assert sec.TRIALS == 92 + 9 == 101
    assert set(sec.NEW) == {"F1", "F2", "F3", "P1", "C3", "C4"} and set(sec.SENSITIVITY) == {"S1t", "S5t", "C1t"}
