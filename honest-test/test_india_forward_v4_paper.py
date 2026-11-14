"""Focused tests for the frozen V4 forward paper runner (synthetic data; no network)."""

import json
import math
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

import india_forward_v4_paper as v4

HOLIDAYS = {date(2025, 12, 25): "Christmas", date(2026, 1, 26): "Republic Day"}
STOCKS = [f"S{i:02d}" for i in range(40)]


def ist(text):
    return datetime.fromisoformat(text).replace(tzinfo=v4.scan.IST).astimezone(timezone.utc)


def calendar(end):
    days = pd.bdate_range("2025-06-02", end)
    return days[~days.isin([pd.Timestamp(d) for d in HOLIDAYS])]


def frame(prices):
    prices = pd.Series(prices)
    opens = prices.shift(1).fillna(prices.iloc[0])
    return pd.DataFrame({"Open": opens, "Close": prices, "AdjustedClose": prices, "AdjustedOpen": opens,
                         "Volume": 1e6})


def bundle(end="2026-11-11", regime="up", seed=0):
    days = calendar(end)
    rng = np.random.default_rng(seed)
    n = len(days)
    histories = {s: frame(pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .01, n))), index=days)) for s in STOCKS}
    drift = np.linspace(0, .3 if regime == "up" else -.3, n)
    histories["NIFTYBEES"] = frame(pd.Series(250 * np.exp(drift), index=days))
    histories["LIQUIDBEES"] = frame(pd.Series(1000 + np.arange(n) * .01, index=days))
    return {"date": end, "histories": histories,
            "features": {"adv20": pd.DataFrame(1e8, index=days, columns=list(histories))},
            "regime_close": histories["NIFTYBEES"]["Close"], "stock_symbols": STOCKS, "official_adv63": None,
            "data_issues": {}, "sources": {}, "official": {}}


@pytest.fixture(autouse=True)
def fixed_rank(monkeypatch):
    monkeypatch.setattr(v4.model, "stock_rank",
                        lambda f, day, adv=None: (pd.Series(range(len(STOCKS)), index=STOCKS), {"ranked": 40}))


def fresh_state(seed_vol=None, seed_obs=126):
    days = calendar("2026-11-05")[-seed_obs:]
    daily = (seed_vol or .2) / math.sqrt(252)
    seed = {str(d.date()): (daily if i % 2 else -daily) for i, d in enumerate(days)}
    return {"freeze_date": "2026-11-11", "accounts": v4.new_accounts(), "start_date": None, "last_date": None,
            "pending": None, "vol_seed_returns": seed, "v0_forward_returns": {}, "decisions": []}


def test_regime_and_vol_logic_match_preregistered_research_functions():
    research = pytest.importorskip("india_momentum_v2")
    assert (v4.VOL_TARGET, v4.VOL_LOOKBACK, v4.VOL_MIN_OBS, v4.SMA_SESSIONS, v4.ANNUAL) == (
        research.VOL_TARGET, research.VOL_LOOKBACK, research.VOL_MIN_OBS, research.SMA_SESSIONS, research.ANNUAL)
    rng = np.random.default_rng(3)
    days = pd.bdate_range("2024-01-01", periods=400)
    closes = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .012, 400))), index=days)
    returns = pd.Series(rng.normal(0, .02, 400), index=days)
    for day in days[220::17]:
        assert v4.regime_off(closes, day) == research.regime_off(closes, day)
        assert v4.vol_exposure(returns, day) == research.vol_exposure(returns, day)
    assert v4.vol_exposure(returns.iloc[:40], days[39]) == research.vol_exposure(returns.iloc[:40], days[39])


def test_v4_targets_scale_by_vol_and_share_v0_names():
    now = ist("2026-11-12T02:00:00")
    pending = v4.make_pending(fresh_state(seed_vol=.40), bundle(), now, HOLIDAYS, initial=True)
    weights, decision = pending["weights"], pending["v4_decision"]
    expected = .2 / (.4 * math.sqrt(126 / 125))  # sample std (ddof 1) of an alternating +/-d series
    assert not decision["risk_off"] and decision["exposure"] == pytest.approx(expected, rel=1e-9)
    assert set(weights[v4.V0]) == set(STOCKS[:30]) and all(w == pytest.approx(1 / 30) for w in weights[v4.V0].values())
    stocks = {s: w for s, w in weights[v4.V4].items() if s != v4.CASH}
    assert set(stocks) == set(weights[v4.V0])
    assert all(w == pytest.approx(expected / 30) for w in stocks.values())
    assert weights[v4.V4][v4.CASH] == pytest.approx(1 - expected)
    assert weights[v4.BENCH] == {"NIFTYBEES": 1.}
    assert pending["fill_date"] == "2026-11-12" and decision["seed_observations_in_window"] == 126


def test_v4_low_vol_is_fully_invested_and_risk_off_is_all_cash_sleeve():
    now = ist("2026-11-12T02:00:00")
    calm = v4.make_pending(fresh_state(seed_vol=.10), bundle(), now, HOLIDAYS)["weights"][v4.V4]
    assert v4.CASH not in calm and sum(calm.values()) == pytest.approx(1)
    short = v4.make_pending(fresh_state(seed_vol=.80, seed_obs=40), bundle(), now, HOLIDAYS)
    assert short["v4_decision"]["exposure"] == 1 and short["v4_decision"]["trailing_vol"] is None
    off = v4.make_pending(fresh_state(seed_vol=.40), bundle(regime="down"), now, HOLIDAYS)
    assert off["v4_decision"]["risk_off"] and off["weights"][v4.V4] == {v4.CASH: 1.0}
    assert len(off["weights"][v4.V0]) == 30


def test_regime_fails_closed_on_stale_niftybees():
    b = bundle()
    b["regime_close"] = b["regime_close"].copy()
    b["regime_close"].iloc[-5:] = np.nan
    with pytest.raises(ValueError, match="refusing to guess"):
        v4.make_pending(fresh_state(), b, ist("2026-11-12T02:00:00"), HOLIDAYS)


def test_fill_is_next_open_after_order_time_never_backdated():
    signal = date(2026, 11, 11)
    assert v4.fill_session(signal, ist("2026-11-11T19:00:00"), HOLIDAYS) == date(2026, 11, 12)
    assert v4.fill_session(signal, ist("2026-11-12T09:14:00"), HOLIDAYS) == date(2026, 11, 12)
    assert v4.fill_session(signal, ist("2026-11-12T09:15:00"), HOLIDAYS) == date(2026, 11, 13)
    assert v4.latest_completed_session(ist("2026-11-12T15:29:00"), HOLIDAYS) == date(2026, 11, 11)
    assert v4.latest_completed_session(ist("2026-11-12T15:30:00"), HOLIDAYS) == date(2026, 11, 12)


def test_advance_fills_marks_and_refuses_backdating_or_late_orders():
    state = fresh_state(seed_vol=.40)
    state["pending"] = v4.make_pending(state, bundle(), ist("2026-11-11T19:00:00"), HOLIDAYS, initial=True)
    day = bundle("2026-11-12", seed=0)
    with pytest.raises(ValueError, match="Not a completed"):
        v4.advance(state, day, ist("2026-11-12T15:00:00"), HOLIDAYS)
    after, record = v4.advance(state, day, ist("2026-11-12T19:00:00"), HOLIDAYS)
    assert after["start_date"] == "2026-11-12" and after["pending"] is None and not record["issues"]
    rows = {r["account"]: r for r in record["daily"]}
    assert rows[v4.V4]["equity_exposure_percent"] == pytest.approx(50, abs=1)
    assert rows[v4.V0]["equity_exposure_percent"] == pytest.approx(100, abs=1)
    assert len(after["accounts"][v4.V4]["units"]) == 31 and "2026-11-12" in after["v0_forward_returns"]
    with pytest.raises(ValueError, match="Duplicate"):
        v4.advance(after, day, ist("2026-11-12T20:00:00"), HOLIDAYS)
    late = fresh_state()
    late["pending"] = v4.make_pending(late, bundle(), ist("2026-11-11T19:00:00"), HOLIDAYS, initial=True)
    late["pending"]["created_at_ist"] = "2026-11-12T09:30:00+05:30"
    with pytest.raises(ValueError, match="before the session open"):
        v4.advance(late, day, ist("2026-11-12T19:00:00"), HOLIDAYS)


def test_missed_session_expires_fill_and_skips_multi_session_vol_return():
    state = fresh_state()
    state["pending"] = v4.make_pending(state, bundle(), ist("2026-11-11T19:00:00"), HOLIDAYS, initial=True)
    after, record = v4.advance(state, bundle("2026-11-13"), ist("2026-11-13T19:00:00"), HOLIDAYS)
    assert any("Expired" in issue for issue in record["issues"]) and after["start_date"] is None
    assert after["v0_forward_returns"] == {} and after["pending"]["fill_date"] == "2026-11-16"
    assert all(not a["units"] for a in after["accounts"].values())


def test_run_is_idempotent_one_mark_per_session(tmp_path, monkeypatch):
    monkeypatch.setattr(v4, "OUTPUT", tmp_path)
    monkeypatch.setattr(v4, "official_calendar", lambda now: (HOLIDAYS, {}))
    calls = []

    def fake_bundle(now, session, required=(), holidays=None):
        calls.append(session)
        return bundle(str(session))

    monkeypatch.setattr(v4, "data_bundle", fake_bundle)
    config = {**v4.DESIGNS, "decision_close": "2026-11-11"}
    digest, hashes = v4.base.fingerprint(config, v4.code_sources())
    directory = tmp_path / "versions" / "v4-test"
    directory.mkdir(parents=True)
    manifest = {"version": "v4-test", "sha256_config_and_code": digest, "config": config, "code_sha256": hashes}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "active.json").write_text(json.dumps({"version": "v4-test"}))
    state = fresh_state()
    state["pending"] = v4.make_pending(state, bundle(), ist("2026-11-11T19:00:00"), HOLIDAYS, initial=True)
    with v4.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    assert v4.run(ist("2026-11-12T08:00:00"))["status"] == "skip"
    assert v4.run(ist("2026-11-12T19:00:00"))["status"] == "updated"
    assert v4.run(ist("2026-11-12T23:00:00"))["status"] == "already_recorded"
    assert v4.run(ist("2026-11-13T06:00:00"))["status"] == "already_recorded"
    assert calls == [date(2026, 11, 12)]
    with v4.connect(directory) as db:
        assert [r[0] for r in db.execute("SELECT date FROM days")] == ["2026-11-12"]
    assert (directory / "decisions.csv").exists() and (tmp_path / "reports" / "2026-11-12.md").exists()
    manifest["config"]["v4"] = {**manifest["config"]["v4"], "vol_target": .25}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        v4.run(ist("2026-11-13T19:00:00"))


def test_order_time_after_download_moves_fill_past_an_open_that_already_started():
    state = fresh_state()
    state["pending"] = v4.make_pending(state, bundle(), ist("2026-11-11T19:00:00"), HOLIDAYS, initial=True)
    after, _ = v4.advance(state, bundle("2026-11-13"), ist("2026-11-13T19:00:00"), HOLIDAYS,
                          order_time=ist("2026-11-16T09:20:00"))
    assert after["pending"]["fill_date"] == "2026-11-17"
    assert after["pending"]["created_at_ist"].startswith("2026-11-16T09:20")


def test_year_end_month_end_and_deferred_fill_need_no_guessed_calendar():
    assert v4.month_end(date(2026, 11, 30), HOLIDAYS) and not v4.month_end(date(2026, 11, 27), HOLIDAYS)
    assert v4.month_end(date(2026, 12, 31), HOLIDAYS)
    assert v4.fill_session(date(2026, 12, 31), ist("2026-12-31T19:00:00"), HOLIDAYS) is None
    with pytest.raises(ValueError, match="Unknown official holiday year"):
        v4.fill_session(date(2027, 1, 4), ist("2027-01-04T19:00:00"), HOLIDAYS)
    state = fresh_state()
    state["freeze_date"] = "2026-12-30"
    state["pending"] = v4.make_pending(state, bundle("2026-12-31"), ist("2026-12-31T19:00:00"), HOLIDAYS,
                                       initial=True)
    assert state["pending"]["fill_date"] is None
    later = {**HOLIDAYS, date(2027, 1, 26): "Republic Day"}
    after, record = v4.advance(state, bundle("2027-01-01"), ist("2027-01-01T19:00:00"), later)
    assert after["start_date"] == "2027-01-01" and any("Deferred" in issue for issue in record["issues"])


def test_calendar_merges_verified_earlier_year_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(v4, "OUTPUT", tmp_path)

    def envelope(rows):
        payload = {"CM": [{"tradingDate": d, "description": "holiday"} for d in rows]}
        return {"payload": payload, "sha256": v4.hashlib.sha256(v4.base.canonical(payload)).hexdigest()}

    folder = tmp_path / "calendars"
    folder.mkdir()
    (folder / "2026-12-30.json").write_text(json.dumps(envelope(["25-Dec-2026"])))
    (folder / "2027-01-02.json").write_text(json.dumps(envelope(["26-Jan-2027"])))
    dates, _ = v4.official_calendar(ist("2027-01-02T10:00:00"))
    assert set(dates) == {date(2026, 12, 25), date(2027, 1, 26)}
    assert v4.latest_completed_session(ist("2027-01-02T10:00:00"), dates) == date(2027, 1, 1)
    broken = envelope(["25-Dec-2026"])
    broken["sha256"] = "0" * 64
    (folder / "2026-12-29.json").write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="checksum"):
        v4.official_calendar(ist("2027-01-02T10:00:00"))


def test_missing_provider_closes_on_decision_session_wait_instead_of_failing(monkeypatch):
    day = pd.Timestamp("2026-11-11")
    sessions = {day: {}}
    monkeypatch.setattr(v4.scan, "load_official", lambda *a, **k: ([], None, None, sessions, {}))
    monkeypatch.setattr(v4.base, "official_liquidity", lambda u, s: (day, pd.Series(1e9, index=STOCKS), STOCKS))
    good = bundle()["histories"]
    broken = {s: f.copy() for s, f in good.items()}
    for s in STOCKS[:10]:
        broken[s].loc[day, ["Close", "AdjustedClose"]] = np.nan
    calls = []

    def fetch(items, refresh=False):
        calls.append(refresh)
        return {i["symbol"]: broken[i["symbol"]] for i in items}, [], {}

    monkeypatch.setattr(v4.scan, "fetch_many", fetch)
    with pytest.raises(v4.DataNotReady, match="10/40"):
        v4.data_bundle(ist("2026-11-12T02:30:00"), day.date(), holidays=HOLIDAYS)
    assert calls == [False, True]
    for s in STOCKS[:6]:
        broken[s] = good[s]
    result = v4.data_bundle(ist("2026-11-12T02:30:00"), day.date(), holidays=HOLIDAYS)
    assert result["date"] == "2026-11-11" and len(result["data_issues"]["refreshed_stale_histories"]) == 4

def test_daily_command_freezes_once_and_waits_without_writing_when_data_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(v4, "OUTPUT", tmp_path)
    monkeypatch.setattr(v4, "official_calendar", lambda now: (HOLIDAYS, {}))
    ready = {"ok": False}

    def fake_bundle(now, session, required=(), holidays=None):
        if not ready["ok"]:
            raise v4.DataNotReady("Yahoo has no close")
        return bundle(str(session))

    monkeypatch.setattr(v4, "data_bundle", fake_bundle)
    waiting = v4.run(ist("2026-11-12T03:00:00"))
    assert waiting["status"] == "waiting_for_data" and waiting["action"] == "freeze"
    assert not (tmp_path / "active.json").exists() and not (tmp_path / "versions").exists()
    assert not (tmp_path / "freeze.lock").exists()
    ready["ok"] = True
    (tmp_path / "freeze.lock").touch()
    with pytest.raises(ValueError, match="Another freeze"):
        v4.run(ist("2026-11-12T04:00:00"))
    (tmp_path / "freeze.lock").unlink()
    frozen = v4.run(ist("2026-11-12T05:00:00"))
    assert frozen["status"] == "frozen" and frozen["decision_close"] == "2026-11-11"
    assert len(frozen["v0_control_names"]) == 30 and not (tmp_path / "freeze.lock").exists()
    assert v4.run(ist("2026-11-12T06:00:00"))["status"] == "skip"
    with pytest.raises(ValueError, match="already exists"):
        v4.freeze(ist("2026-11-12T06:00:00"))
    assert len(list((tmp_path / "versions").iterdir())) == 1

def bhav_row(frame, day, close=None, prev=None, opening=None):
    prior = frame.loc[frame.index < day].iloc[-1]
    return {"CLOSE_PRICE": str(close if close is not None else frame.at[day, "Close"]),
            "PREV_CLOSE": str(prev if prev is not None else prior["Close"]),
            "OPEN_PRICE": str(opening if opening is not None else frame.at[day, "Open"]), "TTL_TRD_QNTY": "1234"}


def official_sources(monkeypatch, histories, rows):
    day, prev = pd.Timestamp("2026-11-11"), pd.Timestamp("2026-11-10")
    sessions = {prev: {}, day: rows}
    monkeypatch.setattr(v4.scan, "load_official", lambda *a, **k: ([], None, None, sessions, {}))
    monkeypatch.setattr(v4.base, "official_liquidity", lambda u, s: (day, pd.Series(1e9, index=STOCKS), STOCKS))
    monkeypatch.setattr(v4.scan, "fetch_many",
                        lambda items, refresh=False: ({i["symbol"]: histories[i["symbol"]].copy() for i in items},
                                                      [], {}))
    return day


def test_official_close_fallback_fills_only_the_decision_bar_and_guards_corporate_actions():
    full = bundle()["histories"]["S01"]
    day, prev = pd.Timestamp("2026-11-11"), pd.Timestamp("2026-11-10")
    broken = full.copy()
    broken.loc[day, ["Close", "AdjustedClose", "AdjustedOpen"]] = np.nan
    patched, detail = v4.official_close_fallback(broken, day, prev, bhav_row(full, day))
    pd.testing.assert_frame_equal(patched.loc[:prev], full.loc[:prev])
    assert patched.at[day, "Close"] == pytest.approx(full.at[day, "Close"])
    assert patched.at[day, "AdjustedClose"] == pytest.approx(full.at[day, "AdjustedClose"])
    assert detail["open_source"] == "yahoo"
    absent = full.drop(index=day)
    patched, detail = v4.official_close_fallback(absent, day, prev, bhav_row(full, day, opening=99.5))
    assert patched.index[-1] == day and patched.at[day, "Open"] == 99.5 and detail["open_source"] == "nse"
    split = bhav_row(full, day, prev=full.at[prev, "Close"] / 2)
    assert v4.official_close_fallback(broken, day, prev, split)[0] is None
    gap = broken.drop(index=prev)
    assert "previous official session" in v4.official_close_fallback(gap, day, prev, bhav_row(full, day))[1]
    assert v4.official_close_fallback(broken, day, prev, None)[0] is None


def test_data_bundle_fills_from_bhavcopy_and_waits_when_an_etf_bar_is_unusable(monkeypatch):
    good = bundle()["histories"]
    day = pd.Timestamp("2026-11-11")
    broken = {s: f.copy() for s, f in good.items()}
    for s in [*STOCKS[:12], "NIFTYBEES", "LIQUIDBEES"]:
        broken[s].loc[day, ["Close", "AdjustedClose", "AdjustedOpen"]] = np.nan
    rows = {s: bhav_row(good[s], day) for s in [*STOCKS[:12], "NIFTYBEES", "LIQUIDBEES"]}
    official_sources(monkeypatch, broken, rows)
    result = v4.data_bundle(ist("2026-11-14T15:00:00"), day.date(), holidays=HOLIDAYS)
    used = {row["symbol"] for row in result["data_issues"]["official_close_fallbacks"]}
    assert used == {*STOCKS[:12], "NIFTYBEES", "LIQUIDBEES"}
    assert result["regime_close"].loc[day] == pytest.approx(good["NIFTYBEES"].at[day, "Close"])
    for key in ("momentum", "vol63", "complete", "jump"):
        pd.testing.assert_series_equal(result["features"][key].loc[day, STOCKS],
                                       model_features(good)[key].loc[day, STOCKS], check_names=False)
    rows["LIQUIDBEES"] = bhav_row(good["LIQUIDBEES"], day, prev=good["LIQUIDBEES"]["Close"].iloc[-2] * 1.02)
    official_sources(monkeypatch, broken, rows)
    with pytest.raises(v4.DataNotReady, match="LIQUIDBEES"):
        v4.data_bundle(ist("2026-11-14T15:00:00"), day.date(), holidays=HOLIDAYS)


def model_features(histories):
    frame = {k: pd.DataFrame({s: f[c] for s, f in histories.items()})
             for k, c in (("adj", "AdjustedClose"), ("raw", "Close"), ("vol", "Volume"))}
    return v4.model.features(frame["adj"], frame["raw"], frame["vol"])


def test_parity_on_complete_yahoo_bundle_fallback_never_changes_data_or_targets(monkeypatch):
    good = bundle()["histories"]
    day = pd.Timestamp("2026-11-11")
    official_sources(monkeypatch, good, {})
    plain = v4.data_bundle(ist("2026-11-14T15:00:00"), day.date(), holidays=HOLIDAYS)
    skewed = {s: bhav_row(f, day, close=f.at[day, "Close"] * 1.3) for s, f in good.items()}
    official_sources(monkeypatch, good, skewed)
    with_rows = v4.data_bundle(ist("2026-11-14T15:00:00"), day.date(), holidays=HOLIDAYS)
    assert with_rows["data_issues"]["official_close_fallbacks"] == []
    for symbol, frame in good.items():
        pd.testing.assert_frame_equal(with_rows["histories"][symbol], frame)
    for key, frame in plain["features"].items():
        pd.testing.assert_frame_equal(with_rows["features"][key], frame)
    now = ist("2026-11-14T15:00:00")
    a = v4.make_pending(fresh_state(seed_vol=.3), plain, now, HOLIDAYS, initial=True)
    b = v4.make_pending(fresh_state(seed_vol=.3), with_rows, now, HOLIDAYS, initial=True)
    assert a["weights"] == b["weights"] and a["v4_decision"] == b["v4_decision"]


def test_pinned_amendment_is_recorded_once_and_nothing_else_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(v4, "OUTPUT", tmp_path)
    monkeypatch.setattr(v4, "official_calendar", lambda now: (HOLIDAYS, {}))
    config = {**v4.DESIGNS, "decision_close": "2026-11-11"}
    digest, hashes = v4.base.fingerprint(config, v4.code_sources())
    old = {**hashes, "india_forward_v4_paper.py": "0" * 64}

    def setup(name, frozen_hashes):
        directory = tmp_path / "versions" / name
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(json.dumps(
            {"version": name, "sha256_config_and_code": "f" * 64, "config": config, "code_sha256": frozen_hashes}))
        (tmp_path / "active.json").write_text(json.dumps({"version": name}))
        state = fresh_state()
        with v4.connect(directory) as db:
            db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
        return directory

    entry = {"id": 1, "version": "v4-a", "changed_files": ["india_forward_v4_paper.py"],
             "from_code_sha256": {"india_forward_v4_paper.py": "0" * 64}, "reason": "test", "change": "test"}
    monkeypatch.setattr(v4, "AMENDMENTS", (entry,))
    directory = setup("v4-a", old)
    first = v4.run(ist("2026-11-12T08:00:00"))
    assert first["status"] == "skip" and first["amendment_recorded"] == 1
    manifest = json.loads((directory / "manifest.json").read_text())
    (record,) = manifest["amendments"]
    assert record["code_sha256"] == hashes and record["sha256_config_and_code"] == digest
    assert manifest["code_sha256"] == old and manifest["config"] == config
    assert (directory / "amendments" / "1" / "code" / "india_forward_v4_paper.py").exists()
    assert "amendment_recorded" not in v4.run(ist("2026-11-12T09:00:00"))
    assert len(json.loads((directory / "manifest.json").read_text())["amendments"]) == 1
    setup("v4-b", {**old, "india_momentum.py": "1" * 64})
    monkeypatch.setattr(v4, "AMENDMENTS", ({**entry, "version": "v4-b"},))
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        v4.run(ist("2026-11-12T08:00:00"))
    setup("v4-c", {**hashes, "india_forward_v4_paper.py": "2" * 64})
    monkeypatch.setattr(v4, "AMENDMENTS", ({**entry, "version": "v4-c"},))
    with pytest.raises(ValueError, match="Frozen code/config changed"):
        v4.run(ist("2026-11-12T08:00:00"))

def test_catch_up_over_month_end_records_every_session_and_saves_the_order_now(tmp_path, monkeypatch):
    monkeypatch.setattr(v4, "OUTPUT", tmp_path)
    monkeypatch.setattr(v4, "official_calendar", lambda now: (HOLIDAYS, {}))
    monkeypatch.setattr(v4.base, "seed_listing_snapshot", lambda day: str(day))
    calls, missing = [], {}

    def fake_bundle(now, session, required=(), holidays=None):
        calls.append(str(session))
        if str(session) in missing:
            raise v4.DataNotReady("provider gap")
        return bundle(str(session))

    monkeypatch.setattr(v4, "data_bundle", fake_bundle)
    config = {**v4.DESIGNS, "decision_close": "2026-11-11"}
    digest, hashes = v4.base.fingerprint(config, v4.code_sources())
    directory = tmp_path / "versions" / "v4-test"
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps(
        {"version": "v4-test", "sha256_config_and_code": digest, "config": config, "code_sha256": hashes}))
    (tmp_path / "active.json").write_text(json.dumps({"version": "v4-test"}))
    state = fresh_state()
    state["pending"] = v4.make_pending(state, bundle(), ist("2026-11-11T19:00:00"), HOLIDAYS, initial=True)
    with v4.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    assert v4.run(ist("2026-11-12T19:00:00"))["status"] == "updated"
    missing["2026-11-25"] = True
    waiting = v4.run(ist("2026-12-02T10:00:00"))
    assert waiting["sessions_recorded"][-1] == "2026-11-24" and waiting["waiting_for_data"]["date"] == "2026-11-25"
    missing.clear()
    outcome = v4.run(ist("2026-12-02T11:00:00"))
    assert outcome["sessions_recorded"] == ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01"]
    with v4.connect(directory) as db:
        days = [row[0] for row in db.execute("SELECT date FROM days ORDER BY date")]
        final = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
    expected = [str(d.date()) for d in pd.bdate_range("2026-11-12", "2026-12-01")]
    assert days == expected and set(expected) <= set(final["v0_forward_returns"])
    assert final["pending"]["signal_date"] == "2026-11-30" and final["pending"]["fill_date"] == "2026-12-03"
    assert final["pending"]["created_at_ist"].startswith("2026-12-02T11:00")
    assert final["decisions"][-1]["signal_date"] == "2026-11-30"
    assert v4.run(ist("2026-12-02T12:00:00"))["status"] == "already_recorded"
    assert calls.count("2026-11-26") == 1


def test_old_catch_up_signal_fills_at_the_first_future_open_and_amendment_2_is_pinned():
    assert v4.fill_session(date(2026, 11, 30), ist("2026-12-28T10:00:00"), HOLIDAYS) == date(2026, 12, 29)
    if not (v4.ROOT / "india-forward-v4" / "active.json").exists():
        pytest.skip("V4 ledger is not tracked in git; checked where the live ledger exists")
    active = json.loads((v4.ROOT / "india-forward-v4" / "active.json").read_text())
    manifest = json.loads((v4.ROOT / "india-forward-v4" / "versions" / active["version"] / "manifest.json")
                          .read_text())
    digest, hashes = v4.base.fingerprint(manifest["config"], v4.code_sources())
    accepted = (manifest.get("amendments") or [manifest])[-1]
    pin = v4.base.approved_pin(active["version"], 2)
    assert hashes == accepted["code_sha256"] or (pin["sha256_config_and_code"] == digest
                                                 and pin["code_sha256"] == hashes)
