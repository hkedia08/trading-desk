"""Unit tests for the intraday research helpers (no network, no data cache)."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

import intraday_data as data
import intraday_research as ir


def make_session(n, rng=None, day=date(2024, 3, 5), base=100.0):
    rng = rng or np.random.default_rng(0)
    closes = base * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    opens = np.concatenate([[base], closes[:-1]]) * (1 + rng.normal(0, 0.0005, n))
    highs = np.maximum(opens, closes) * (1 + np.abs(rng.normal(0, 0.001, n)))
    lows = np.minimum(opens, closes) * (1 - np.abs(rng.normal(0, 0.001, n)))
    vols = rng.integers(1_000, 10_000, n).astype(float)
    return ir.Session(day, opens, highs, lows, closes, vols)


def flat_session(n, price=100.0):
    a = np.full(n, price)
    return ir.Session(date(2024, 3, 5), a.copy(), a + 0.5, a - 0.5, a.copy(), np.full(n, 1000.0))


CTX = ir.Context(prev_close=100.0, sigma_oc=0.004, sigma_gap=0.002)


def test_india_order_cost_matches_hand_calculation():
    v = 83_333.33
    brokerage = 20.0                      # 0.03% = 25 > INR 20 cap
    exch, sebi = 0.0000297 * v, 0.000001 * v
    gst = 0.18 * (brokerage + exch + sebi)
    buy = brokerage + exch + sebi + gst + 0.00003 * v + 0.0003 * v
    sell = brokerage + exch + sebi + gst + 0.00025 * v + 0.0003 * v
    assert ir.india_order_cost(v, is_sell=False) == pytest.approx(buy)
    assert ir.india_order_cost(v, is_sell=True) == pytest.approx(sell)
    assert ir.india_order_cost(10_000, is_sell=False) == pytest.approx(
        3 + 0.297 + 0.01 + 0.18 * 3.307 + 0.3 + 3)  # 0.03% brokerage below the cap


def test_us_order_cost_fees_only_on_sells_and_taf_cap():
    assert ir.us_order_cost(10_000, False, 100.0, etf=True) == pytest.approx(1.0)
    assert ir.us_order_cost(10_000, True, 100.0, etf=False) == pytest.approx(2.0 + 0.278 + 0.0166)
    assert ir.us_order_cost(10_000, True, 0.01, etf=True) == pytest.approx(1.0 + 0.278 + 8.30)


def test_round_trip_short_pays_india_stt_on_entry_sell():
    trade = ir.Trade(side=-1, entry_idx=2, entry_px=100.0, exit_idx=6, exit_px=99.0)
    cost, traded = ir.round_trip_cost("IN", "ITC", trade, 50_000.0)
    expected = ir.india_order_cost(50_000.0, True) + ir.india_order_cost(49_500.0, False)
    assert cost == pytest.approx(expected)
    assert traded == pytest.approx(99_500.0)


def test_orb_long_breakout_fills_next_open_and_exits_at_us_close():
    s = flat_session(78)
    s.c[10] = 101.0
    s.o[11] = 101.2
    s.c[11:] = 101.5
    s.c[77] = 102.0
    trade = ir.s1_orb(s, CTX, ir.US_SPEC)
    assert (trade.side, trade.entry_idx, trade.entry_px) == (1, 11, 101.2)
    assert (trade.exit_idx, trade.exit_px) == (77, 102.0)


def test_orb_stop_and_entry_cutoff():
    s = flat_session(78)
    s.c[10] = 99.0                     # close below ORL -> short
    s.c[20] = 101.0                    # close above ORH -> stop, fill next open
    s.o[21] = 100.9
    trade = ir.s1_orb(s, CTX, ir.US_SPEC)
    assert (trade.side, trade.entry_idx, trade.exit_idx, trade.exit_px) == (-1, 11, 21, 100.9)
    late = flat_session(78)
    late.c[66] = 101.0                 # fill would be bar 67 (15:05) - after the 15:00 cutoff
    assert ir.s1_orb(late, CTX, ir.US_SPEC) is None
    late.c[65] = 101.0                 # fill at bar 66 (15:00) - allowed
    assert ir.s1_orb(late, CTX, ir.US_SPEC).entry_idx == 66


def test_india_exit_point_is_open_of_last_bar_and_s2_timing():
    s = flat_session(7)
    s.c[0] = 101.0                     # first-hour return vs previous close 100 -> long
    s.o[5], s.o[6], s.c[6] = 102.0, 103.0, 110.0
    trade = ir.s2_intraday_momentum(s, CTX, ir.IN_SPEC)
    assert (trade.side, trade.entry_idx, trade.entry_px, trade.exit_px) == (1, 5, 102.0, 103.0)
    us = flat_session(78)
    us.c[5] = 99.0
    t = ir.s2_intraday_momentum(us, CTX, ir.US_SPEC)
    assert (t.side, t.entry_idx, t.exit_idx) == (-1, 72, 77)   # 15:30 open -> 16:00 close
    assert ir.s2_intraday_momentum(s, ir.Context(100.0, 0.01, 0.01, prev_close_ok=False), ir.IN_SPEC) is None


def test_gap_fade_enters_at_second_bar_and_exits_on_fill():
    s = flat_session(78, price=101.0)
    s.o[0] = 101.0                     # +1% gap > sigma_gap -> short
    s.c[30] = 99.9                     # closes through previous close -> exit next open
    trade = ir.s4_gap_fade(s, CTX, ir.US_SPEC)
    assert (trade.side, trade.entry_idx, trade.exit_idx) == (-1, 1, 31)
    small = flat_session(78, price=100.1)
    assert ir.s4_gap_fade(small, CTX, ir.US_SPEC) is None


@pytest.mark.parametrize("strategy", ir.STRATEGIES)
@pytest.mark.parametrize("spec,n", [(ir.US_SPEC, 78), (ir.US_SPEC, 42), (ir.IN_SPEC, 7)])
def test_decisions_do_not_depend_on_later_bars(strategy, spec, n):
    func = ir.STRATEGY_FUNCS[strategy]
    rng = np.random.default_rng(7)
    checked = 0
    for seed in range(150):
        s = make_session(n, np.random.default_rng(seed))
        ctx = ir.Context(prev_close=float(s.o[0] * (1 + rng.normal(0, 0.004))), sigma_oc=0.002, sigma_gap=0.001)
        trade = func(s, ctx, spec)
        if trade is None:
            continue
        checked += 1
        for cut, field in ((trade.entry_idx, "entry"), (trade.exit_idx, "exit")):
            if field == "exit" and trade.exit_idx == n - 1:
                continue
            noisy = make_session(n, np.random.default_rng(seed + 10_000))
            arrays = {}
            for name in ("o", "h", "lo", "c", "v"):
                a = getattr(s, name).copy()
                a[cut:] = getattr(noisy, name)[cut:]
                arrays[name] = a
            other = func(ir.Session(s.day, **arrays), ctx, spec)
            assert other is not None and other.side == trade.side and other.entry_idx == trade.entry_idx
            if field == "exit":
                assert other.exit_idx == trade.exit_idx
    assert checked > 0


def _sessions(days, n=78):
    return {d: make_session(n, np.random.default_rng(i), day=d) for i, d in enumerate(days)}


def test_contexts_use_only_earlier_sessions():
    days = list(pd.bdate_range("2024-01-01", periods=40).date)
    sessions = _sessions(days)
    base = ir.contexts("US", "SPY", sessions)
    changed = dict(sessions)
    changed[days[30]] = make_session(78, np.random.default_rng(999), day=days[30], base=150.0)
    after = ir.contexts("US", "SPY", changed)
    for d in days[:31]:
        assert after[d] == base[d]
    assert base[days[19]].sigma_oc is None and base[days[20]].sigma_oc is not None


def test_india_corporate_action_sessions_are_excluded_from_prev_close_rules():
    days = list(pd.bdate_range("2024-01-01", periods=25).date)
    sessions = _sessions(days, n=7)
    ctx = ir.contexts("IN", "ITC", sessions, ca_days={days[5]})
    assert ctx[days[5]].prev_close_ok is False and ctx[days[6]].prev_close_ok is True
    sessions[days[8]] = ir.Session(days[8], *(getattr(sessions[days[8]], k) * (0.5 if k != "v" else 1)
                                              for k in ("o", "h", "lo", "c", "v")))
    assert ir.contexts("IN", "RELIANCE", sessions)[days[8]].prev_close_ok is False   # > 8% gap


def test_expected_bars_and_fail_closed():
    us, nse = data.calendar_for("US"), data.calendar_for("IN")
    assert len(data.expected_bar_starts("US", date(2024, 3, 5), us)) == 78
    assert len(data.expected_bar_starts("US", date(2024, 11, 29), us)) == 42   # day after Thanksgiving
    starts = data.expected_bar_starts("IN", date(2024, 3, 5), nse)
    assert len(starts) == 7 and starts[0].strftime("%H:%M") == "09:15" and starts[-1].strftime("%H:%M") == "15:15"
    assert data.expected_bar_starts("IN", date(2024, 11, 1), nse) is None       # Muhurat special session
    idx = pd.DatetimeIndex(starts)
    bars = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0}, index=idx)
    out = ir.build_sessions("IN", bars, nse, date(2024, 3, 5), date(2024, 3, 5))
    assert out[date(2024, 3, 5)] is not None
    out = ir.build_sessions("IN", bars.drop(idx[3]), nse, date(2024, 3, 5), date(2024, 3, 5))
    assert out[date(2024, 3, 5)] is None


def test_account_compounds_and_zero_multiple_is_gross():
    days = [date(2024, 3, 4), date(2024, 3, 5)]
    t = ir.Trade(1, 7, 100.0, 77, 101.0)
    trades = [ir.TradeRow(days[0], "SPY", t), ir.TradeRow(days[1], "SPY", t)]
    gross = ir.run_account("US", trades, days, n_sleeves=2, multiple=0.0)
    assert np.allclose(gross.net, [0.005, 0.005])
    net = ir.run_account("US", trades, days, n_sleeves=2, multiple=1.0)
    assert (net.net < gross.net).all() and np.allclose(net.gross, gross.gross)


def test_metrics():
    r = np.array([0.01, -0.02, 0.01])
    assert ir.max_drawdown(r) == pytest.approx(-0.02)
    assert ir.cagr(np.zeros(10)) == 0.0


def test_benchmark_buys_at_first_open_and_india_nan_adjclose_uses_last_factor():
    idx = pd.DatetimeIndex(["2024-03-04", "2024-03-05", "2024-03-06"])
    daily = pd.DataFrame({"open": [99.0, 101.0, 102.0], "close": [100.0, 102.0, 104.0],
                          "adjclose": [50.0, 51.0, np.nan]}, index=idx)
    px = ir.benchmark_prices(daily, "IN")
    assert px["close"].tolist() == pytest.approx([50.0, 51.0, 52.0])
    md = ir.MarketData("IN", list(idx.date), {"NIFTYBEES": {}}, {}, px)
    out = ir.benchmark_returns(md, date(2024, 3, 5), date(2024, 3, 6))
    assert out == pytest.approx([102 / 101 - 1, 52 / 51 - 1])
