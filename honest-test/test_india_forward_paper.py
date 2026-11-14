import copy
import json
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

import india_forward_paper as forward


HOLIDAYS = {date(2026, 11, 10): "Diwali", date(2026, 11, 24): "Gurpurb",
            date(2026, 12, 25): "Christmas"}


def timestamp(text):
    return datetime.fromisoformat(text + "+05:30")


def setup_state():
    accounts = forward.new_accounts()
    weights = {"stock_momentum": {"STOCK": 1.}, "etf_dual_momentum": {"LIQUIDBEES": 1.},
               "NIFTYBEES_buy_hold": {"NIFTYBEES": 1.}}
    state = {"freeze_date": "2026-11-07", "accounts": accounts, "last_date": None, "start_date": None,
             "pending": {"fill_date": "2026-11-08", "signal_date": "2026-11-06",
                         "created_at_ist": "2026-11-07T17:00:00+05:30", "weights": weights,
                         "anchors": {symbol: 100. for symbol in ("STOCK", "LIQUIDBEES", "NIFTYBEES")},
                         "adv20": {symbol: 1e9 for symbol in ("STOCK", "LIQUIDBEES", "NIFTYBEES")},
                         "initial": True}}
    frames = {symbol: pd.DataFrame({"Close": [100., 110.], "Open": [100., 105.],
                                   "AdjustedClose": [50., 55.], "AdjustedOpen": [50., 52.5],
                                   "Volume": [1e6, 1e6]},
                                  index=pd.to_datetime(["2026-11-06", "2026-11-08"]))
              for symbol in ("STOCK", "LIQUIDBEES", "NIFTYBEES")}
    return state, {"date": "2026-11-08", "histories": frames, "sources": {}, "scan": {}, "official": {}}


def test_special_session_and_holiday_skip():
    assert forward.session_hours(date(2026, 11, 7), HOLIDAYS) is None
    assert forward.session_hours(date(2026, 11, 10), HOLIDAYS) is None
    assert forward.session_hours(date(2026, 11, 8), HOLIDAYS)[0].isoformat() == "14:20:00"
    assert forward.next_session(date(2026, 11, 7), HOLIDAYS) == date(2026, 11, 8)
    assert forward.next_session(date(2026, 11, 9), HOLIDAYS) == date(2026, 11, 11)


def test_calendar_year_not_guessed():
    with pytest.raises(ValueError, match="Unknown official"):
        forward.session_hours(date(2027, 1, 4), HOLIDAYS)


def test_rebalance_last_session_not_last_calendar_day():
    assert forward.month_end(date(2026, 11, 30), HOLIDAYS)
    assert not forward.month_end(date(2026, 11, 27), HOLIDAYS)
    assert forward.month_end(date(2026, 12, 31), {**HOLIDAYS, date(2027, 1, 26): "Republic Day"})


def test_next_open_fill_and_adjustment_chain():
    state, bundle = setup_state()
    original = copy.deepcopy(state)
    result, record = forward.advance(state, bundle, timestamp("2026-11-08T19:00:00"), HOLIDAYS)
    assert state == original
    assert result["start_date"] == "2026-11-08"
    assert result["pending"] is None
    assert len(record["trades"]) == 3
    assert all(row["fill_price"] == 105. for row in record["trades"])
    assert all(row["date"] > row["signal_date"] for row in record["trades"])
    assert all(row["holdings_count"] == 1 for row in record["daily"])
    assert all(account["marks"][next(iter(account["marks"]))] == 110. for account in result["accounts"].values())
    with pytest.raises(ValueError, match="Duplicate"):
        forward.advance(result, bundle, timestamp("2026-11-08T19:00:00"), HOLIDAYS)


@pytest.mark.parametrize("now", ["2026-11-06T19:00:00", "2026-11-08T15:00:00", "2026-11-10T19:00:00"])
def test_no_backdating_or_unfinished_sessions(now):
    state, bundle = setup_state()
    bundle["date"] = now[:10]
    with pytest.raises(ValueError):
        forward.advance(state, bundle, timestamp(now), HOLIDAYS)


def test_orders_must_exist_before_open():
    state, bundle = setup_state()
    state["pending"]["created_at_ist"] = "2026-11-08T14:21:00+05:30"
    with pytest.raises(ValueError, match="before the session open"):
        forward.advance(state, bundle, timestamp("2026-11-08T19:00:00"), HOLIDAYS)


def test_missing_open_rolls_back_all_accounts():
    state, bundle = setup_state()
    original = copy.deepcopy(state)
    bundle["histories"]["NIFTYBEES"].loc["2026-11-08", "AdjustedOpen"] = np.nan
    with pytest.raises(ValueError, match="opening price"):
        forward.advance(state, bundle, timestamp("2026-11-08T19:00:00"), HOLIDAYS)
    assert state == original


def test_adjusted_history_rebase_does_not_rewrite_saved_units():
    state, bundle = setup_state()
    first, _ = forward.advance(state, bundle, timestamp("2026-11-08T19:00:00"), HOLIDAYS)
    bundle["date"] = "2026-11-09"
    for frame in bundle["histories"].values():
        frame.loc[pd.Timestamp("2026-11-09")] = [121., 115., 60.5, 57.5, 1e6]
        frame[["AdjustedClose", "AdjustedOpen"]] *= .5
    result, _ = forward.advance(first, bundle, timestamp("2026-11-09T19:00:00"), HOLIDAYS)
    for name, account in result["accounts"].items():
        assert account["units"] == first["accounts"][name]["units"]
        assert list(account["marks"].values()) == pytest.approx([121.])


def test_missed_open_expires_without_backfilled_trades(monkeypatch):
    state, bundle = setup_state()
    bundle["date"] = "2026-11-09"
    for frame in bundle["histories"].values():
        frame.loc[pd.Timestamp("2026-11-09")] = frame.iloc[-1]
    monkeypatch.setattr(forward, "make_pending", lambda *args, **kwargs: ({"fill_date": "2026-11-11"}, []))
    result, record = forward.advance(state, bundle, timestamp("2026-11-09T19:00:00"), HOLIDAYS)
    assert record["trades"] == []
    assert result["start_date"] is None
    assert "Expired" in record["issues"][0]
    assert all(row["equity_inr"] == 1e6 for row in record["daily"])


def test_fingerprint_detects_config_and_dependency_changes():
    sources = forward.code_sources()
    assert "india_momentum.py" in sources and "india_market_scan.py" in sources
    assert "audit_momentum_data.py" in sources
    digest, _ = forward.fingerprint(forward.DESIGNS, sources)
    changed = copy.deepcopy(forward.DESIGNS)
    changed["stocks"]["holdings"] = 31
    assert forward.fingerprint(changed, sources)[0] != digest
    sources["india_momentum.py"] += b"\n"
    assert forward.fingerprint(forward.DESIGNS, sources)[0] != digest


def test_official_turnover_requires_63_sessions_and_ranks_by_median():
    universe = [{"symbol": "A"}, {"symbol": "B"}, {"symbol": "C"}]
    sessions = {}
    for day in pd.date_range("2026-01-01", periods=63):
        sessions[day] = {
            "A": {"CLOSE_PRICE": "100", "TURNOVER_LACS": "100"},
            "B": {"CLOSE_PRICE": "100", "TURNOVER_LACS": "200"},
            "C": {"CLOSE_PRICE": "49", "TURNOVER_LACS": "10000"},
        }
    sessions[pd.Timestamp("2026-03-04")]["A"]["TURNOVER_LACS"] = "1000000"
    decision_date, liquidity, top = forward.official_liquidity(universe, sessions)
    assert decision_date == max(sessions)
    assert liquidity["A"] == 10_000_000
    assert top == ["B", "A"]
    with pytest.raises(ValueError, match="Expected 63"):
        forward.official_liquidity(universe, dict(list(sessions.items())[:-1]))


def test_non_required_fetch_404_is_recorded_without_aborting():
    histories = {"REQUIRED": pd.DataFrame({"AdjustedClose": [1.]})}
    optional, attempts = forward.resolve_fetch_failures(
        histories, [{"symbol": "OPTIONAL", "error": "HTTP Error 404: Not Found"}], {"REQUIRED"})
    assert optional == [{"symbol": "OPTIONAL", "error": "HTTP Error 404: Not Found"}]
    assert attempts == []
    assert "REQUIRED" in histories


def test_required_fetch_failure_attempts_nse_fallback_then_aborts():
    called = []

    def failed_fallback(symbol):
        called.append(symbol)
        raise ValueError("unadjusted NSE fallback cannot satisfy the frozen basis")

    with pytest.raises(ValueError, match="Required adjusted history unavailable"):
        forward.resolve_fetch_failures(
            {}, [{"symbol": "REQUIRED", "error": "Yahoo 404"}], {"REQUIRED"}, failed_fallback)
    assert called == ["REQUIRED"]


def test_pending_selection_excludes_etfs_and_uses_signal_close(monkeypatch):
    state, _ = setup_state()
    stocks = [f"S{i}" for i in range(35)]
    symbols = stocks + forward.model.ETFS
    index = pd.to_datetime(["2026-11-30", "2026-12-01"])
    def frame(value):
        return pd.DataFrame(value, index=index, columns=symbols)
    features = {
        "price": frame(100.), "adv63": frame(1e9), "adv20": frame(1e9),
        "vol63": frame(.2), "complete": frame(True), "jump": frame(False),
        "median20": frame(1e8), "momentum": frame(.1),
    }
    features["momentum"].loc["2026-11-30", stocks] = np.arange(35) / 100
    features["momentum"].loc["2026-12-01", stocks] = np.arange(35)[::-1] * 100
    features["momentum"].loc["2026-11-30", "LIQUIDBEES"] = .01
    histories = {symbol: pd.DataFrame({"Close": [100., 900.]}, index=index) for symbol in symbols}
    bundle = {"date": "2026-11-30", "features": features, "stock_symbols": stocks, "histories": histories}
    state["accounts"]["stock_momentum"]["units"] = {"S0": 10.}
    pending, issues = forward.make_pending(state, bundle, timestamp("2026-11-30T19:00:00"), HOLIDAYS)
    stock_weights = pending["weights"]["stock_momentum"]
    assert len(stock_weights) == 30 and "S0" in stock_weights
    assert set(stock_weights) <= set(stocks)
    assert "S34" in stock_weights
    assert all(value == 100. for value in pending["anchors"].values())
    assert pending["fill_date"] == "2026-12-01" and issues == []
    features["momentum"].loc["2026-11-30", "LIQUIDBEES"] = np.nan
    skipped, issues = forward.make_pending(state, bundle, timestamp("2026-11-30T19:00:00"), HOLIDAYS)
    assert "etf_dual_momentum" not in skipped["weights"] and issues
    with pytest.raises(ValueError, match="common initial"):
        forward.make_pending(state, bundle, timestamp("2026-11-30T19:00:00"), HOLIDAYS, initial=True)


def test_run_idempotency_and_atomic_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(forward, "OUTPUT", tmp_path)
    sources = forward.code_sources()
    config = {"freeze_date": "2026-11-07"}
    digest, hashes = forward.fingerprint(config, sources)
    manifest = {"version": "test", "config": config, "sha256_config_and_code": digest, "code_sha256": hashes}
    directory = tmp_path / "versions" / "test"
    directory.mkdir(parents=True)
    (tmp_path / "active.json").write_text(json.dumps({"version": "test"}))
    (directory / "manifest.json").write_text(json.dumps(manifest))
    state, bundle = setup_state()
    with forward.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    monkeypatch.setattr(forward, "official_calendar", lambda now: (HOLIDAYS, {}))
    monkeypatch.setattr(forward, "data_bundle", lambda *args: bundle)
    assert forward.run(timestamp("2026-11-07T19:00:00"))["status"] == "skip"
    assert forward.run(timestamp("2026-11-08T19:00:00"))["status"] == "updated"
    before = (directory / "state.json").read_bytes()
    assert forward.run(timestamp("2026-11-08T20:00:00"))["status"] == "already_recorded"
    assert (directory / "state.json").read_bytes() == before
    assert len(pd.read_csv(directory / "daily.csv")) == 3
    assert len(pd.read_csv(directory / "trades.csv")) == 3
    assert (tmp_path / "reports" / "2026-11-08.md").exists()
    manifest["config"]["freeze_date"] = "2026-11-06"
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        forward.run(timestamp("2026-11-09T19:00:00"))

CATCH_DAYS = pd.DatetimeIndex([day for day in pd.bdate_range("2026-11-02", "2026-12-04")
                               if day.date() not in HOLIDAYS])
SYMBOLS = ["STOCK", *dict.fromkeys(forward.model.ETFS)]


def catch_up_ledger(tmp_path, monkeypatch, state_changes=None, missing=None):
    monkeypatch.setattr(forward, "OUTPUT", tmp_path)
    config = {"freeze_date": "2026-11-07"}
    digest, hashes = forward.fingerprint(config, forward.code_sources())
    directory = tmp_path / "versions" / "test"
    directory.mkdir(parents=True)
    (tmp_path / "active.json").write_text(json.dumps({"version": "test"}))
    (directory / "manifest.json").write_text(json.dumps(
        {"version": "test", "config": config, "sha256_config_and_code": digest, "code_sha256": hashes}))
    accounts = forward.new_accounts()
    for name, symbol in (("stock_momentum", "STOCK"), ("etf_dual_momentum", "LIQUIDBEES"),
                         ("NIFTYBEES_buy_hold", "NIFTYBEES")):
        accounts[name].update(cash=0., units={symbol: 10_000.}, marks={symbol: 100.})
    state = {"freeze_date": "2026-11-07", "accounts": accounts, "start_date": "2026-11-09",
             "last_date": "2026-11-26", "pending": None, **(state_changes or {})}
    with forward.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    monkeypatch.setattr(forward, "official_calendar", lambda now: (HOLIDAYS, {}))
    monkeypatch.setattr(forward, "seed_listing_snapshot", lambda day: str(day))
    calls, refetched = [], []
    monkeypatch.setattr(forward.scan, "fetch_history", lambda symbol, refresh=False: refetched.append(symbol))

    def fake_bundle(as_of, required, holidays, catch_up):
        day = as_of.astimezone(forward.scan.IST).date()
        calls.append((str(day), catch_up))
        index = CATCH_DAYS[CATCH_DAYS <= pd.Timestamp(day)]  # as-of: nothing after the session
        prices = 100. + np.arange(len(index))
        frames = {symbol: pd.DataFrame({"Close": prices, "Open": prices - .5, "AdjustedClose": prices,
                                        "AdjustedOpen": prices - .5, "Volume": 1e6}, index=index)
                  for symbol in SYMBOLS}
        for symbol in (missing or {}).get(str(day), []):
            frames[symbol].loc[pd.Timestamp(day), ["Close", "AdjustedClose"]] = np.nan
        return {"date": str(day), "histories": frames, "sources": {}, "scan": {}, "official": {},
                "stock_symbols": []}

    def fake_pending(state, bundle, now, holidays, initial=False):
        day = pd.Timestamp(bundle["date"])
        return {"signal_date": bundle["date"], "fill_date": str(forward.next_session(day.date(), holidays)),
                "created_at_ist": now.astimezone(forward.scan.IST).isoformat(),
                "weights": {"stock_momentum": {"STOCK": .5}},
                "anchors": {"STOCK": float(bundle["histories"]["STOCK"].at[day, "Close"])},
                "adv20": {"STOCK": 1e9}, "initial": initial}, []

    monkeypatch.setattr(forward, "data_bundle", fake_bundle)
    monkeypatch.setattr(forward, "make_pending", fake_pending)
    return directory, calls, refetched


def ledger_days(directory):
    with forward.connect(directory) as db:
        return [row[0] for row in db.execute("SELECT date FROM days ORDER BY date")]


def ledger_state(directory):
    with forward.connect(directory) as db:
        return json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])


def test_catch_up_spans_month_end_and_never_backdates_the_new_order(tmp_path, monkeypatch):
    directory, calls, _ = catch_up_ledger(tmp_path, monkeypatch)
    outcome = forward.run(timestamp("2026-12-02T10:00:00"))
    assert outcome["status"] == "updated"
    assert outcome["sessions_recorded"] == ["2026-11-27", "2026-11-30", "2026-12-01"]
    assert calls == [("2026-11-27", True), ("2026-11-30", True), ("2026-12-01", True)]
    pending = ledger_state(directory)["pending"]
    assert pending["signal_date"] == "2026-11-30" and pending["created_at_ist"] == "2026-12-02T10:00:00+05:30"
    assert pending["fill_date"] == "2026-12-03"  # 2 Dec opened before the order was saved
    assert len(pd.read_csv(directory / "trades.csv")) == 0
    before = (directory / "ledger.sqlite").read_bytes()
    assert forward.run(timestamp("2026-12-02T11:00:00"))["status"] == "skip"
    assert (directory / "ledger.sqlite").read_bytes() == before
    outcome = forward.run(timestamp("2026-12-03T19:00:00"))
    assert outcome["sessions_recorded"] == ["2026-12-02", "2026-12-03"] and calls[-1] == ("2026-12-03", False)
    trades = pd.read_csv(directory / "trades.csv")
    assert set(trades["date"]) == {"2026-12-03"} and set(trades["signal_date"]) == {"2026-11-30"}
    assert ledger_state(directory)["pending"] is None
    assert forward.run(timestamp("2026-12-03T20:00:00"))["status"] == "already_recorded"
    assert ledger_days(directory) == ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]


def test_order_saved_before_a_missed_open_fills_at_that_open(tmp_path, monkeypatch):
    pending = {"signal_date": "2026-11-30", "fill_date": "2026-12-01", "created_at_ist": "2026-11-30T19:05:00+05:30",
               "weights": {"stock_momentum": {"STOCK": .5}}, "anchors": {"STOCK": 119.}, "adv20": {"STOCK": 1e9},
               "initial": False}
    directory, calls, _ = catch_up_ledger(tmp_path, monkeypatch, {"last_date": "2026-11-30", "pending": pending})
    outcome = forward.run(timestamp("2026-12-02T19:00:00"))
    assert outcome["sessions_recorded"] == ["2026-12-01", "2026-12-02"]
    assert calls == [("2026-12-01", True), ("2026-12-02", False)]
    trades = pd.read_csv(directory / "trades.csv")
    assert set(trades["date"]) == {"2026-12-01"} and not any("Expired" in i for i in outcome["issues"])


def test_catch_up_waits_in_order_and_writes_nothing_for_incomplete_sessions(tmp_path, monkeypatch):
    directory, calls, refetched = catch_up_ledger(tmp_path, monkeypatch, missing={"2026-11-30": ["BANKBEES"]})
    outcome = forward.run(timestamp("2026-12-02T10:00:00"))
    assert outcome["sessions_recorded"] == ["2026-11-27"]
    assert outcome["waiting_for_data"]["date"] == "2026-11-30" and "BANKBEES" in outcome["waiting_for_data"]["reason"]
    assert refetched == ["BANKBEES.NS"] and ledger_days(directory) == ["2026-11-27"]
    assert ledger_state(directory)["pending"] is None
    directory, _, _ = catch_up_ledger(tmp_path / "b", monkeypatch, missing={"2026-11-27": ["NIFTYBEES"]})
    before = (directory / "ledger.sqlite").read_bytes()
    outcome = forward.run(timestamp("2026-12-02T10:00:00"))
    assert outcome["status"] == "waiting_for_data" and outcome["written"] is False
    assert (directory / "ledger.sqlite").read_bytes() == before


def test_unpublished_bhavcopy_waits(tmp_path, monkeypatch):
    directory, _, _ = catch_up_ledger(tmp_path, monkeypatch)
    real = forward.data_bundle
    monkeypatch.setattr(forward, "data_bundle", lambda *args: {**real(*args), "date": "2026-11-26"})
    outcome = forward.run(timestamp("2026-11-27T19:00:00"))
    assert outcome["status"] == "waiting_for_data" and "not yet published" in outcome["reason"]
    assert ledger_days(directory) == []


def test_listing_snapshot_is_as_of_the_session(tmp_path, monkeypatch):
    monkeypatch.setattr(forward.scan, "CACHE", tmp_path)
    root = tmp_path / "official"
    for day in ("2026-11-11", "2026-11-20"):
        for name in forward.LISTING_FILES:
            (root / day).mkdir(parents=True, exist_ok=True)
            (root / day / name).write_text(day)
    assert forward.seed_listing_snapshot(date(2026, 11, 13)) == "2026-11-11"
    assert (root / "2026-11-13" / "EQUITY_L.csv").read_text() == "2026-11-11"
    assert forward.seed_listing_snapshot(date(2026, 11, 20)) == "2026-11-20"
    with pytest.raises(forward.DataNotReady):
        forward.seed_listing_snapshot(date(2026, 11, 2))


def test_pinned_amendment_matches_the_frozen_v2_ledger_and_is_recorded_once(tmp_path, monkeypatch):
    active = json.loads((forward.ROOT / "india-forward" / "active.json").read_text())
    manifest = json.loads((forward.ROOT / "india-forward" / "versions" / active["version"] / "manifest.json")
                          .read_text())
    digest, hashes = forward.fingerprint(manifest["config"], forward.code_sources())
    accepted = forward.accepted_record(manifest)["code_sha256"]
    assert hashes == accepted or forward.pending_amendment(manifest, active["version"], hashes, digest) is not None
    directory, _, _ = catch_up_ledger(tmp_path, monkeypatch)
    stored = json.loads((directory / "manifest.json").read_text())
    stored["code_sha256"] = {**stored["code_sha256"], "india_forward_paper.py": "0" * 64}
    stored["sha256_config_and_code"] = "f" * 64
    (directory / "manifest.json").write_text(json.dumps(stored))
    entry = {"id": 1, "version": "test", "changed_files": ["india_forward_paper.py"],
             "from_code_sha256": {"india_forward_paper.py": "0" * 64}}
    monkeypatch.setattr(forward, "AMENDMENTS", (entry,))
    pins = tmp_path / "pins.json"
    monkeypatch.setattr(forward, "AMENDMENT_PINS", pins)
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        forward.run(timestamp("2026-11-28T09:00:00"))  # approved file set but no pinned destination
    digest, hashes = forward.fingerprint(stored["config"], forward.code_sources())
    pins.write_text(json.dumps({"test/1": {"sha256_config_and_code": "e" * 64, "code_sha256": hashes}}))
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        forward.run(timestamp("2026-11-28T09:30:00"))  # destination differs from the pin
    pins.write_text(json.dumps({"test/1": {"sha256_config_and_code": digest, "code_sha256": hashes}}))
    assert forward.run(timestamp("2026-11-28T10:00:00"))["amendment_recorded"] == 1
    assert "amendment_recorded" not in forward.run(timestamp("2026-11-28T11:00:00"))
    recorded = json.loads((directory / "manifest.json").read_text())
    assert len(recorded["amendments"]) == 1 and recorded["code_sha256"] == stored["code_sha256"]
    assert (directory / "amendments" / "1" / "code" / "india_forward_paper.py").exists()
    monkeypatch.setattr(forward, "AMENDMENTS", ())
    recorded["amendments"] = []
    (directory / "manifest.json").write_text(json.dumps(recorded))
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        forward.run(timestamp("2026-11-28T12:00:00"))


def test_catch_up_signal_older_than_fifteen_sessions_still_gets_a_future_open():
    assert forward.first_open_after(date(2026, 11, 30), timestamp("2026-12-28T10:00:00"), HOLIDAYS) == date(2026, 12, 29)
    assert forward.first_open_after(date(2026, 11, 30), timestamp("2026-12-01T09:00:00"), HOLIDAYS) == date(2026, 12, 1)
    assert forward.first_open_after(date(2026, 11, 30), timestamp("2026-11-30T19:00:00"), HOLIDAYS) == date(2026, 12, 1)


def test_missing_niftybees_session_waits_instead_of_failing(tmp_path, monkeypatch):
    directory, _, refetched = catch_up_ledger(tmp_path, monkeypatch)

    def missing(*args):
        raise ValueError("NIFTYBEES is missing the official completed session 2026-11-27.")

    monkeypatch.setattr(forward, "data_bundle", missing)
    outcome = forward.run(timestamp("2026-11-27T19:00:00"))
    assert outcome["status"] == "waiting_for_data" and refetched == ["NIFTYBEES.NS"]
    assert ledger_days(directory) == []

def test_orders_are_stamped_at_commit_and_never_fill_at_an_open_that_began_before_saving():
    import sqlite3
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE days (date TEXT PRIMARY KEY, json TEXT NOT NULL)")
    db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, json TEXT NOT NULL)")
    pending = {"signal_date": "2026-11-30", "fill_date": "2026-12-01", "created_at_ist": "2026-12-01T09:14:00+05:30",
               "weights": {}}
    record = {"date": "2026-11-30", "pending": dict(pending), "issues": [], "daily": []}
    db.execute("INSERT INTO days VALUES(?,?)", (record["date"], json.dumps(record)))
    db.execute("INSERT INTO state VALUES(1,?)", (json.dumps({}),))
    state = {"pending": pending}
    forward.finalize_new_orders(db, state, [record], timestamp("2026-12-01T09:20:00"),
                                lambda day, saved: forward.first_open_after(day, saved, HOLIDAYS))
    assert state["pending"]["fill_date"] == "2026-12-02"
    assert state["pending"]["created_at_ist"] == "2026-12-01T09:20:00+05:30"
    stored = json.loads(db.execute("SELECT json FROM days").fetchone()[0])
    assert stored["pending"]["fill_date"] == "2026-12-02" and "finalized at commit" in stored["issues"][0]
    untouched = {"pending": {"signal_date": "2026-11-27", "fill_date": "2026-12-01"}}
    forward.finalize_new_orders(db, untouched, [record], timestamp("2026-12-01T09:20:00"), lambda *a: None)
    assert untouched["pending"]["fill_date"] == "2026-12-01"
