import copy
import json
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

import india_forward_paper as india_forward
import us_forward_paper as forward


CALENDAR = {
    "years": [2026, 2027],
    "holidays": {"2026-11-26": "Thanksgiving", "2026-12-25": "Christmas",
                 "2027-01-01": "New Year"},
    "early_closes": {"2026-11-27": "13:00", "2026-12-24": "13:00"},
}


def now(value):
    return datetime.fromisoformat(value)


def prepared():
    state = {"freeze_at_ist": "2026-11-07T16:00:00+05:30", "accounts": forward.accounts(),
             "last_date": None, "start_date": None,
             "pending": {"created_at_ist": "2026-11-07T16:00:00+05:30",
                         "signal_date": "2026-11-06", "fill_date": "2026-11-09",
                         "weights": {"etf_dual_momentum": {"BIL": 1.},
                                     "core80_satellite20": {"SPY": .8, "STOCK": .2},
                                     "SPY_buy_hold": {"SPY": 1.}},
                         "anchors": {"SPY": 100., "BIL": 100., "STOCK": 100.},
                         "cost_rates": {"SPY": .0005, "BIL": .0005, "STOCK": .001},
                         "initial": True}}
    frames = {symbol: pd.DataFrame({"Close": [100., 110.], "Open": [100., 105.],
                                   "AdjustedClose": [50., 55.], "AdjustedOpen": [50., 52.5],
                                   "Volume": [1e6, 1e6]},
                                  index=pd.to_datetime(["2026-11-06", "2026-11-09"]))
              for symbol in ("SPY", "BIL", "STOCK")}
    return state, {"date": "2026-11-09", "histories": frames, "sources": {},
                   "issues": [], "universe": {}}


def test_dst_aware_completion_and_next_open():
    assert forward.latest_completed(now("2026-11-10T02:29:59+05:30"), CALENDAR) == date(2026, 11, 6)
    assert forward.latest_completed(now("2026-11-10T02:30:00+05:30"), CALENDAR) == date(2026, 11, 9)
    assert forward.latest_completed(now("2026-07-08T01:30:00+05:30"), CALENDAR) == date(2026, 7, 7)
    assert forward.future_open(now("2026-11-09T19:00:00+05:30"), CALENDAR) == date(2026, 11, 9)
    assert forward.future_open(now("2026-11-09T20:01:00+05:30"), CALENDAR) == date(2026, 11, 10)


def test_holiday_early_close_month_end_and_unknown_year():
    assert forward.hours(date(2026, 11, 26), CALENDAR) is None
    assert forward.next_session(date(2026, 11, 25), CALENDAR) == date(2026, 11, 27)
    assert forward.latest_completed(now("2026-11-27T23:30:00+05:30"), CALENDAR) == date(2026, 11, 27)
    assert forward.is_month_end(date(2026, 11, 30), CALENDAR)
    assert not forward.is_month_end(date(2026, 11, 27), CALENDAR)
    with pytest.raises(ValueError, match="does not cover"):
        forward.hours(date(2028, 1, 4), CALENDAR)


def test_calendar_parser_fails_closed():
    with pytest.raises(ValueError, match="unavailable or incomplete"):
        forward.parse_calendar("<html>Sign in</html>")
    rows = "".join(f"<tr><td>Holiday{i}</td><td>Monday, January {i}</td></tr>" for i in range(1, 10))
    html = f"<table><tr><th>Holiday</th><th>2027</th></tr>{rows}</table>"
    with pytest.raises(ValueError, match="Thanksgiving"):
        forward.parse_calendar(html)
    calendar = forward.parse_calendar(html.replace("</table>", "<tr><td>Thanksgiving Day</td><td>Thursday, November 25</td></tr></table>"))
    assert calendar["years"] == [2027] and len(calendar["holidays"]) == 10


def test_future_only_common_start_and_fee_reconciliation():
    state, data = prepared()
    original = copy.deepcopy(state)
    updated, record = forward.advance(state, data, now("2026-11-10T19:00:00+05:30"), CALENDAR)
    assert state == original
    assert updated["start_date"] == "2026-11-09" and updated["pending"] is None
    assert len(record["trades"]) == 4
    assert all(row["fill_price"] == 105. for row in record["trades"])
    assert all(row["signal_date"] < row["date"] for row in record["trades"])
    for row in record["daily"]:
        fills = [fill for fill in record["trades"] if fill["account"] == row["account"]]
        assert row["fees_usd"] == pytest.approx(sum(fill["estimated_fee"] for fill in fills))
        for fill in fills:
            assert fill["notional"] == pytest.approx(fill["quantity"] * fill["fill_price"])
        assert row["cash_usd"] >= -1e-6
    with pytest.raises(ValueError, match="Duplicate"):
        forward.advance(updated, data, now("2026-11-10T19:00:00+05:30"), CALENDAR)


def test_no_backdate_and_no_unfinished_close():
    state, data = prepared()
    with pytest.raises(ValueError, match="latest completed"):
        forward.advance(state, data, now("2026-11-10T02:29:00+05:30"), CALENDAR)
    state["freeze_at_ist"] = "2026-11-09T20:01:00+05:30"
    with pytest.raises(ValueError, match="No backdating"):
        forward.advance(state, data, now("2026-11-10T19:00:00+05:30"), CALENDAR)
    state["freeze_at_ist"] = "2026-11-07T16:00:00+05:30"
    state["pending"]["created_at_ist"] = "2026-11-09T20:01:00+05:30"
    with pytest.raises(ValueError, match="before the open"):
        forward.advance(state, data, now("2026-11-10T19:00:00+05:30"), CALENDAR)


def test_atomic_missing_open_failure():
    state, data = prepared()
    original = copy.deepcopy(state)
    data["histories"]["SPY"].loc["2026-11-09", "AdjustedOpen"] = np.nan
    with pytest.raises(ValueError, match="next-open"):
        forward.advance(state, data, now("2026-11-10T19:00:00+05:30"), CALENDAR)
    assert state == original


def test_rebased_adjusted_history_keeps_recorded_units():
    state, data = prepared()
    first, _ = forward.advance(state, data, now("2026-11-10T19:00:00+05:30"), CALENDAR)
    data["date"] = "2026-11-10"
    for frame in data["histories"].values():
        frame.loc[pd.Timestamp("2026-11-10")] = [121., 115., 60.5, 57.5, 1e6]
        frame[["AdjustedOpen", "AdjustedClose"]] *= .5
    final, _ = forward.advance(first, data, now("2026-11-11T19:00:00+05:30"), CALENDAR)
    for name, account in final["accounts"].items():
        assert account["units"] == first["accounts"][name]["units"]
        assert list(account["marks"].values()) == pytest.approx([121.] * len(account["units"]))


def test_missed_fill_expires_without_historical_orders(monkeypatch):
    state, data = prepared()
    data["date"] = "2026-11-10"
    monkeypatch.setattr(forward, "pending_targets", lambda *args, **kwargs: ({"fill_date": "2026-11-11"}, []))
    final, record = forward.advance(state, data, now("2026-11-11T19:00:00+05:30"), CALENDAR)
    assert record["trades"] == [] and final["start_date"] is None
    assert "Expired" in record["issues"][0]
    assert all(row["equity_usd"] == 100_000 for row in record["daily"])


def test_selection_buffer_core_weights_and_close_only_data():
    state, _ = prepared()
    symbols = [f"S{i}" for i in range(60)]
    index = pd.to_datetime(["2026-11-06"])
    def frame(value):
        return pd.DataFrame(value, index=index, columns=symbols)
    features = {"close": frame(100.), "adv63": frame(1e8), "adv20": frame(1e8),
                "complete253": frame(True), "vol63": frame(.2), "jump253": frame(False),
                "momentum": frame(np.arange(60)[None, :] / 100)}
    dates = pd.bdate_range(end="2026-11-06", periods=254)
    histories = {symbol: pd.DataFrame({"Close": 100., "AdjustedClose": np.linspace(90., 110., len(dates))}, index=dates)
                 for symbol in [*symbols, *forward.ETF_SYMBOLS]}
    histories["BIL"]["AdjustedClose"] = 100.
    state["accounts"]["core80_satellite20"]["units"] = {"S0": 1., "SPY": 1.}
    data = {"date": "2026-11-06", "histories": histories, "stock_features": features}
    pending, _ = forward.pending_targets(state, data, now("2026-11-07T16:00:00+05:30"), CALENDAR, True)
    weights = pending["weights"]["core80_satellite20"]
    assert weights["SPY"] == .8 and weights["S0"] == .004
    assert len(weights) == 51 and sum(weights.values()) == pytest.approx(1.)
    assert pending["fill_date"] == "2026-11-09"
    assert all(value == 100. for value in pending["anchors"].values())
    assert sum(pending["weights"]["etf_dual_momentum"].values()) == pytest.approx(1.)


def test_idempotent_sqlite_runner_exports_and_hash_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(forward, "OUTPUT", tmp_path)
    config = {"basis": "total_return_proxy"}
    digest, hashes = forward.fingerprint(config, forward.code_sources())
    manifest = {"version": "test", "config": config, "sha256_config_and_code": digest, "code_sha256": hashes}
    directory = tmp_path / "versions" / "test"
    directory.mkdir(parents=True)
    (tmp_path / "active.json").write_text(json.dumps({"version": "test"}))
    (directory / "manifest.json").write_text(json.dumps(manifest))
    state, data = prepared()
    with forward.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    monkeypatch.setattr(forward, "calendar_snapshot", lambda now: (CALENDAR, {}))
    monkeypatch.setattr(forward, "bundle", lambda *args: data)
    assert forward.run(now("2026-11-09T19:00:00+05:30"))["status"] == "skip"
    assert forward.run(now("2026-11-10T19:00:00+05:30"))["status"] == "updated"
    before = (directory / "state.json").read_bytes()
    assert forward.run(now("2026-11-10T20:00:00+05:30"))["status"] == "already_recorded"
    assert (directory / "state.json").read_bytes() == before
    assert len(pd.read_csv(directory / "daily.csv")) == 3
    assert len(pd.read_csv(directory / "trades.csv")) == 4
    assert (tmp_path / "reports" / "2026-11-09.md").exists()
    manifest["config"]["basis"] = "price_only"
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Frozen config/code"):
        forward.run(now("2026-11-11T19:00:00+05:30"))


def test_source_tree_covers_decision_cost_and_persistence():
    sources = forward.code_sources()
    assert {"us_forward_paper.py", "momentum_improvements.py", "momentum_portfolio.py",
            "us_market_scan.py"} <= sources.keys()
    assert "india_forward_paper.py" not in sources
    assert "us_forward_paper.py" not in india_forward.code_sources()


def test_non_required_raw_failures_do_not_block_but_required_history_does(monkeypatch, tmp_path):
    cutoff = pd.Timestamp("2026-11-06")
    index = pd.bdate_range(end=cutoff, periods=260)
    close = pd.Series(np.linspace(80., 110., len(index)), index=index)
    raw = {"GOOD": pd.DataFrame({"Close": close, "Volume": 1_000_000.}, index=index)}
    failure = [{"symbol": "OPTIONAL", "error": "persistent 404"}]
    monkeypatch.setattr(forward, "raw_universe", lambda *_: (
        raw, failure, {"counts": {"listed": 2}, "sources": {}, "sha256": {}}))

    def adjusted(symbol, *_):
        price = close if symbol == "GOOD" else pd.Series(100., index=index)
        frame = pd.DataFrame({"Open": price, "Close": price, "Volume": 1_000_000.,
                              "AdjustedClose": price, "AdjustedOpen": price}, index=index)
        return frame, {"sha256": symbol}

    monkeypatch.setattr(forward, "fetch_adjusted", adjusted)
    monkeypatch.setattr(forward, "CACHE", tmp_path)
    data = forward.bundle(now("2026-11-07T16:00:00+05:30"), cutoff, True)
    assert any("OPTIONAL" in issue and "persistent 404" in issue for issue in data["issues"])
    assert "GOOD" in data["histories"]

    def failed_required(symbol, *_):
        if symbol == "GOOD":
            raise OSError("required candidate unavailable")
        return adjusted(symbol)

    monkeypatch.setattr(forward, "fetch_adjusted", failed_required)
    with pytest.raises(ValueError, match="Required top-liquidity/ETF/held history failed GOOD"):
        forward.bundle(now("2026-11-07T16:00:00+05:30"), cutoff, True)

US_DAYS = pd.DatetimeIndex([day for day in pd.bdate_range("2026-11-02", "2026-12-04")
                            if str(day.date()) not in CALENDAR["holidays"]])


def us_catch_up(tmp_path, monkeypatch, state_changes=None, missing=None):
    monkeypatch.setattr(forward, "OUTPUT", tmp_path)
    config = {"basis": "total_return_proxy"}
    digest, hashes = forward.fingerprint(config, forward.code_sources())
    directory = tmp_path / "versions" / "test"
    directory.mkdir(parents=True)
    (tmp_path / "active.json").write_text(json.dumps({"version": "test"}))
    (directory / "manifest.json").write_text(json.dumps(
        {"version": "test", "config": config, "sha256_config_and_code": digest, "code_sha256": hashes}))
    accounts = forward.accounts()
    for name, symbol in (("core80_satellite20", "SPY"), ("etf_dual_momentum", "BIL"), ("SPY_buy_hold", "SPY")):
        accounts[name].update(cash=0., units={symbol: 1_000.}, marks={symbol: 100.})
    state = {"freeze_at_ist": "2026-11-07T16:00:00+05:30", "accounts": accounts, "start_date": "2026-11-09",
             "last_date": "2026-11-25", "pending": None, **(state_changes or {})}
    with forward.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    monkeypatch.setattr(forward, "calendar_snapshot", lambda now: (CALENDAR, {}))
    cutoffs = []

    def fake_bundle(now, cutoff, selection, required=()):
        cutoffs.append((str(cutoff.date()), selection))
        index = US_DAYS[US_DAYS <= cutoff]
        prices = 100. + np.arange(len(index))
        frames = {symbol: pd.DataFrame({"Close": prices, "Open": prices - .5, "AdjustedClose": prices,
                                        "AdjustedOpen": prices - .5, "Volume": 1e6}, index=index)
                  for symbol in forward.ETF_SYMBOLS}
        for symbol in (missing or {}).get(str(cutoff.date()), []):
            frames[symbol].loc[cutoff, ["Close", "AdjustedClose"]] = np.nan
        return {"date": str(cutoff.date()), "histories": frames, "sources": {}, "issues": [], "universe": {}}

    def fake_targets(state, data, now, calendar, initial=False):
        cutoff = pd.Timestamp(data["date"])
        return {"signal_date": data["date"], "created_at_ist": now.astimezone(forward.IST).isoformat(),
                "fill_date": str(forward.future_open(now, calendar)), "weights": {"core80_satellite20": {"SPY": .9}},
                "anchors": {"SPY": float(data["histories"]["SPY"].at[cutoff, "Close"])},
                "cost_rates": {"SPY": .0005}, "initial": initial}, []

    monkeypatch.setattr(forward, "bundle", fake_bundle)
    monkeypatch.setattr(forward, "pending_targets", fake_targets)
    return directory, cutoffs


def us_days(directory):
    with forward.connect(directory) as db:
        return [row[0] for row in db.execute("SELECT date FROM days ORDER BY date")], \
            json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])


def test_us_catch_up_spans_month_end_without_backdated_fills(tmp_path, monkeypatch):
    directory, cutoffs = us_catch_up(tmp_path, monkeypatch)
    outcome = forward.run(now("2026-12-02T12:00:00+05:30"))
    assert outcome["sessions_recorded"] == ["2026-11-27", "2026-11-30", "2026-12-01"]
    assert cutoffs == [("2026-11-27", False), ("2026-11-30", True), ("2026-12-01", False)]
    days, state = us_days(directory)
    assert state["pending"]["signal_date"] == "2026-11-30" and state["pending"]["fill_date"] == "2026-12-02"
    assert state["pending"]["created_at_ist"] == "2026-12-02T12:00:00+05:30"
    assert forward.run(now("2026-12-02T13:00:00+05:30"))["status"] == "already_recorded"
    outcome = forward.run(now("2026-12-03T12:00:00+05:30"))
    assert outcome["date"] == "2026-12-02" and "sessions_recorded" not in outcome
    trades = pd.read_csv(directory / "trades.csv")
    assert set(trades["date"]) == {"2026-12-02"} and set(trades["signal_date"]) == {"2026-11-30"}


def test_us_catch_up_waits_on_incomplete_session(tmp_path, monkeypatch):
    directory, _ = us_catch_up(tmp_path, monkeypatch, missing={"2026-11-30": ["BIL"]})
    outcome = forward.run(now("2026-12-02T12:00:00+05:30"))
    assert outcome["sessions_recorded"] == ["2026-11-27"] and outcome["waiting_for_data"]["date"] == "2026-11-30"
    days, state = us_days(directory)
    assert days == ["2026-11-27"] and state["pending"] is None


def test_us_pinned_amendment_matches_the_frozen_ledger():
    active = json.loads((forward.OUTPUT / "active.json").read_text())
    manifest = json.loads((forward.OUTPUT / "versions" / active["version"] / "manifest.json").read_text())
    digest, hashes = forward.fingerprint(manifest["config"], forward.code_sources())
    assert hashes == forward.accepted_record(manifest)["code_sha256"] or \
        forward.pending_amendment(manifest, active["version"], hashes, digest) is not None
