"""Tests for Trading Desk v3 Interactive Backtest Lab, cost drag, Monte Carlo, OG cards, and TradeGate export."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from trading_system.core.models import Side
from trading_system.ui import backtest_lab as lab
from trading_system.ui.backtest_lab import (
    LabCostCalculator,
    LabParams,
    LabValidationError,
    MarketDataCache,
    run_backtest,
    validate_symbol,
)


def _snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    out: dict[str, tuple[int, int, str]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = (
                p.stat().st_size,
                p.stat().st_mtime_ns,
                hashlib.sha256(p.read_bytes()).hexdigest(),
            )
    return out


# --------------------------------------------------------------------------- Cost Engine (India 2026 SEBI vs U.S.)


def test_india_delivery_vs_intraday_vs_us_zero_cost_drag() -> None:
    # Stock delivery: STT 0.1% both sides, stamp 0.015% buy, NSE txn, SEBI, DP ₹13 sell, 18% GST
    calc_del = LabCostCalculator("india_delivery", "RELIANCE.NS", "IN", slippage_bps=15.0)
    buy_px, buy_items = calc_del.trade_cost(Side.BUY, 100, 2500.0)
    sell_px, sell_items = calc_del.trade_cost(Side.SELL, 100, 2500.0)
    assert buy_px > 2500.0 and sell_px < 2500.0
    assert buy_items["stt"] >= 249.0 and sell_items["stt"] >= 249.0
    assert buy_items["stamp_duty"] > 0 and sell_items["stamp_duty"] == 0
    assert buy_items["dp_charge"] == 0 and sell_items["dp_charge"] == 13.0
    assert sell_items["gst"] > 0 and buy_items["slippage"] > 0

    # Equity ETF delivery: NIFTYBEES has 0 STT on buy and 0.001% STT on sell
    calc_etf = LabCostCalculator("india_delivery", "NIFTYBEES.NS", "IN", slippage_bps=10.0)
    _, etf_buy = calc_etf.trade_cost(Side.BUY, 1000, 270.0)
    _, etf_sell = calc_etf.trade_cost(Side.SELL, 1000, 270.0)
    assert etf_buy["stt"] == 0.0
    assert etf_sell["stt"] <= 5.0

    # India intraday (MIS): brokerage capped at ₹20, 0.025% sell-only STT, ₹0 DP charge
    calc_mis = LabCostCalculator("india_intraday", "RELIANCE.NS", "IN", slippage_bps=10.0)
    _, mis_buy = calc_mis.trade_cost(Side.BUY, 100, 2500.0)
    _, mis_sell = calc_mis.trade_cost(Side.SELL, 100, 2500.0)
    assert mis_buy["brokerage"] == 20.0 and mis_sell["brokerage"] == 20.0
    assert mis_buy["stt"] == 0.0 and mis_sell["stt"] > 0
    assert mis_sell["dp_charge"] == 0.0
    assert mis_buy["stamp_duty"] > 0 and mis_sell["stamp_duty"] == 0.0

    # U.S. zero commission: $0 commission, SEC/FINRA only on sell
    calc_us = LabCostCalculator("us_zero", "NVDA", "US", slippage_bps=5.0)
    _, us_buy = calc_us.trade_cost(Side.BUY, 100, 130.0)
    _, us_sell = calc_us.trade_cost(Side.SELL, 100, 130.0)
    assert us_buy["commission"] == 0.0 and us_buy["sec_fee"] == 0.0 and us_buy["finra_taf"] == 0.0
    assert us_sell["sec_fee"] > 0 and us_sell["finra_taf"] > 0

    # Full backtest comparison: India delivery drag > zero-friction drag
    res_in = run_backtest(
        LabParams(
            symbol="RELIANCE.NS", strategy="dual_ema", cost_mode="india_delivery", slippage_bps=15.0, offline=True
        ),
        counters=None,
    )
    res_none = run_backtest(
        LabParams(symbol="RELIANCE.NS", strategy="dual_ema", cost_mode="none", slippage_bps=0.0, offline=True),
        counters=None,
    )
    assert res_none["metrics"]["cost_drag_amount"] == 0.0
    assert res_none["metrics"]["gross_return_pct"] == res_none["metrics"]["net_return_pct"]
    assert res_in["metrics"]["gross_return_pct"] >= res_in["metrics"]["net_return_pct"]
    if res_in["metrics"]["trade_count"] > 0:
        assert res_in["metrics"]["cost_drag_amount"] > 0.0
        assert any(row["key"] == "stt" for row in res_in["cost_model"]["breakdown"])


# --------------------------------------------------------------------------- Strategies & Multi-Timeframe


@pytest.mark.parametrize(
    "strategy_id",
    ["mtf_regime_momentum", "dual_ema", "rsi_reversion", "bollinger_breakout", "vol_target_trend"],
)
def test_all_five_strategies_execute_cleanly(strategy_id: str) -> None:
    res = run_backtest(
        LabParams(
            symbol="RELIANCE.NS",
            strategy=strategy_id,
            range_key="2y",
            cost_mode="india_delivery",
            slippage_bps=15.0,
            offline=True,
        ),
        counters=None,
    )
    assert res["ok"] is True and res["stateless"] is True and res["read_only"] is True
    assert res["sessions"] == 504
    assert res["strategy"]["id"] == strategy_id
    if strategy_id == "mtf_regime_momentum":
        assert len(res["strategy"]["timeframes"]) == 3
        assert "Weekly (W-FRI)" in res["strategy"]["timeframes"]
    for key in ("cagr_pct", "sharpe", "sortino", "calmar", "max_drawdown_pct", "win_rate_pct", "exposure_pct"):
        assert key in res["metrics"]
    assert len(res["charts"]["lab-equity"]["series"]) >= 2
    assert len(res["charts"]["lab-drawdown"]["series"]) >= 1
    m = res["metrics"]
    assert m["cost_drag_amount"] == pytest.approx(m["final_equity_gross"] - m["final_equity_net"], abs=0.01)
    assert m["direct_costs_total"] == pytest.approx(m["statutory_fees_total"] + m["slippage_total"], abs=0.01)
    assert m["cost_drag_amount"] == pytest.approx(m["direct_costs_total"] + m["path_effect_amount"], abs=0.01)


@pytest.mark.parametrize("gross_end", [1_020_462.0, 980_000.0])
def test_cost_effect_is_signed_and_reconciles_separate_paths(gross_end: float) -> None:
    import numpy as np

    metrics = lab._compute_metrics(
        np.array([1_000_000.0, 1_000_000.0]), np.array([1_000_000.0, gross_end]),
        None, [], {"stt": 9915.0, "slippage": 13256.0}, 0, 1_000_000.0, {"p95_drawdown_pct": 0.0},
    )
    assert metrics["direct_costs_total"] == 23_171.0
    assert metrics["cost_drag_amount"] == gross_end - 1_000_000.0
    assert metrics["path_effect_amount"] == gross_end - 1_000_000.0 - 23_171.0


def test_displayed_cost_totals_reconcile_after_cent_rounding() -> None:
    import numpy as np

    # Unrounded drag 20_461.998 rounds to 20_462.00, but the displayed equities differ by 20_461.99.
    metrics = lab._compute_metrics(
        np.array([1_000_000.0, 1_000_000.006]), np.array([1_000_000.0, 1_020_462.004]),
        None, [], {"stt": 100.004, "slippage": 50.004}, 0, 1_000_000.0, {"p95_drawdown_pct": 0.0},
    )
    assert metrics["final_equity_gross"] - metrics["final_equity_net"] == pytest.approx(20_461.99, abs=1e-6)
    assert metrics["cost_drag_amount"] == pytest.approx(20_461.99, abs=1e-6)
    assert metrics["direct_costs_total"] == pytest.approx(
        metrics["statutory_fees_total"] + metrics["slippage_total"], abs=1e-6,
    )
    assert metrics["cost_drag_amount"] == pytest.approx(
        metrics["direct_costs_total"] + metrics["path_effect_amount"], abs=1e-6,
    )


def test_rejected_unaffordable_buy_does_not_accrue_costs() -> None:
    import numpy as np
    import pandas as pd

    frame = pd.DataFrame(
        {key: [100.0] * 3 for key in ("open", "high", "low", "close")},
        index=pd.date_range("2026-01-01", periods=3),
    )
    params = LabParams(symbol="AAPL", market="US", capital=1000.0, position_size_pct=100)
    calc = LabCostCalculator("us_zero", "AAPL", "US", slippage_bps=200)
    equity, trades, fees, exposed, entries = lab._simulate_single(
        frame, np.ones(3), params, calc, apply_costs=True,
    )
    assert list(equity) == [1000.0] * 3
    assert not trades and not fees and exposed == 0
    assert entries == {"attempted": 2, "filled": 0, "unaffordable": 2, "rounded_to_zero": 0}


@pytest.mark.parametrize("endpoint", ["/api/lab/run", "/api/lab/tradegate-policy"])
@pytest.mark.parametrize("value", ["inf", "-inf", "1e309", "NaN", "50.9"])
def test_invalid_integer_parameters_fail_before_fetch(
    client: Any, monkeypatch: pytest.MonkeyPatch, endpoint: str, value: str,
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Invalid parameters must not fetch market data")

    monkeypatch.setattr(lab, "fetch_daily_bars", forbidden)
    response = client.get(endpoint, params={"mc_paths": value})
    assert response.status_code == 400
    assert "must be an integer" in response.json()["error"]


@pytest.mark.parametrize("direction, expected", [(1, 100.0), (-1, 0.0), (0, 50.0)])
def test_wilder_rsi_one_sided_and_flat_prices(direction: int, expected: float) -> None:
    import pandas as pd

    close = pd.Series([100.0 + direction * i for i in range(40)])
    rsi = lab._wilder_rsi(close, 14)
    assert list(rsi.iloc[:14]) == [50.0] * 14
    assert list(rsi.iloc[14:]) == [expected] * 26


def _bars(opens: list[float], closes: list[float], highs: list[float] | None = None,
          lows: list[float] | None = None) -> Any:
    import pandas as pd

    return pd.DataFrame(
        {
            "open": opens,
            "high": highs or [max(o, c) for o, c in zip(opens, closes, strict=True)],
            "low": lows or [min(o, c) for o, c in zip(opens, closes, strict=True)],
            "close": closes,
            "volume": [1_000.0] * len(closes),
        },
        index=pd.date_range("2026-01-05", periods=len(closes), freq="B"),
    )


def test_vol_target_reduction_rebalances_next_open() -> None:
    import numpy as np

    calc = LabCostCalculator("none", "AAPL", "US", slippage_bps=0)
    params = LabParams(symbol="AAPL", market="US", capital=1000.0, position_size_pct=100,
                       stop_loss_pct=0, take_profit_pct=0)
    frame = _bars([100.0, 100.0, 101.0, 200.0], [100.0, 101.0, 200.0, 180.0])
    equity, trades, _, _, entries = lab._simulate_single(
        frame, np.array([1.0, 1.0, 0.15, 0.15]), params, calc, apply_costs=True,
    )
    assert equity[-1] == pytest.approx(1970.0)
    assert entries["filled"] == 1 and not trades

    closes = [100.0] * 10 + [101.0, 150.0] + [165.0] * 18
    opens = closes.copy()
    opens[11], opens[12] = 100.0, 150.0
    frame = _bars(opens, closes)
    params = LabParams(symbol="AAPL", market="US", strategy="vol_target_trend", fast_window=3, slow_window=10,
                       capital=10_000.0, position_size_pct=100, stop_loss_pct=0, take_profit_pct=0)
    weights, _ = lab.compute_target_weights(frame, params)
    assert weights[10] == 1.0 and weights[11] == pytest.approx(0.15)
    equity, _, _, _, _ = lab._simulate_single(frame, weights, params, calc, apply_costs=True)
    assert equity[12] == pytest.approx(15_225.0)
    assert (equity[-1] / 10_000.0 - 1) * 100 == pytest.approx(52.25)


def test_opening_take_profit_gap_beats_intrabar_stop() -> None:
    closes = [100.0] * 27 + [101.0, 101.0, 100.0]
    opens = closes.copy()
    opens[28], opens[29] = 100.0, 120.0
    highs = [max(o, c) for o, c in zip(opens, closes, strict=True)]
    lows = [min(o, c) for o, c in zip(opens, closes, strict=True)]
    highs[29], lows[29] = 120.0, 80.0
    frame = _bars(opens, closes, highs, lows)
    params = LabParams(symbol="AAPL", market="US", strategy="dual_ema", fast_window=3, slow_window=10,
                       capital=10_000.0, position_size_pct=100, stop_loss_pct=10, take_profit_pct=10)
    weights, _ = lab.compute_target_weights(frame, params)
    calc = LabCostCalculator("none", "AAPL", "US", slippage_bps=0)
    _, trades, _, _, _ = lab._simulate_single(frame, weights, params, calc, apply_costs=True)
    assert trades[-1]["reason"] == "take_profit" and trades[-1]["exit_price"] == 120.0


def test_fractional_entry_floors_to_affordable_qty() -> None:
    closes = [100.0] * 28 + [101.0, 111.10]
    opens = closes.copy()
    opens[29] = 101.0
    frame = _bars(opens, closes)
    params = LabParams(symbol="AAPL", market="US", strategy="dual_ema", fast_window=3, slow_window=10,
                       capital=1000.0, position_size_pct=100, stop_loss_pct=0, take_profit_pct=0)
    weights, _ = lab.compute_target_weights(frame, params)
    calc = LabCostCalculator("us_zero", "AAPL", "US", slippage_bps=0)
    gross, _, _, _, entries = lab._simulate_single(frame, weights, params, calc, apply_costs=False)
    assert entries["filled"] == 1 and entries["unaffordable"] == 0
    assert gross[-1] == pytest.approx(1000.0 + 9.9009 * 10.1, abs=1e-6)
    net, _, _, _, _ = lab._simulate_single(frame, weights, params, calc, apply_costs=True)
    assert gross[-1] >= net[-1] > 1000.0

    frictionless = LabCostCalculator("none", "AAPL", "US", slippage_bps=0)
    a, *_ = lab._simulate_single(frame, weights, params, frictionless, apply_costs=True)
    b, *_ = lab._simulate_single(frame, weights, params, frictionless, apply_costs=False)
    assert list(a) == list(b)


def test_mtf_weights_are_causal_on_append() -> None:
    import numpy as np

    full = lab.generate_offline_series("SPY", "2y")
    params = LabParams(symbol="SPY", market="US", strategy="mtf_regime_momentum")
    full_weights, _ = lab.compute_target_weights(full, params)
    for k in (180, 300):
        prefix_weights, _ = lab.compute_target_weights(full.iloc[:k], params)
        np.testing.assert_array_equal(prefix_weights, full_weights[:k])


def test_wilder_rsi_seeds_with_simple_average() -> None:
    import pandas as pd

    close = pd.Series([100.0, 101.0, 100.0, 99.0, 98.0, 97.0, 97.5])
    assert lab._wilder_rsi(close, 5).iloc[5] == pytest.approx(20.0)
    params = LabParams(symbol="AAPL", market="US", strategy="rsi_reversion", rsi_period=5,
                       rsi_oversold=32, position_size_pct=100)
    weights, _ = lab.compute_target_weights(_bars(list(close), list(close)), params)
    assert weights[5] == 1.0


def test_reliance_offline_504_session_scenario_is_reproducible() -> None:
    """Pins the public 2y RELIANCE.NS synthetic run that diverged between lab-v3.2 (Azure) and lab-v3.5."""
    yaml = pytest.importorskip("yaml")

    params = lab.parse_lab_params({"symbol": "RELIANCE.NS", "offline": "1", "strategy": "rsi_reversion",
                                   "benchmark": "NONE"})
    result = run_backtest(params, counters=None, end_day=date(2026, 12, 25))
    assert (result["sessions"], result["start_date"], result["end_date"]) == (504, "2025-01-21", "2026-12-25")
    assert result["data_fingerprint"].startswith("97c10c860d8eb4e4")
    assert result["data_source"] == "offline_fallback" and result["engine_version"] == lab.ENGINE_VERSION == "lab-v3.5"

    # Warm-up edge: the first RSI(14) value uses the simple-average Wilder seed (34.07 on 2025-02-10), which is
    # above the 32 oversold threshold, so there is no 2025-02-11 entry (the legacy seed gave 25.48 and bought).
    frame = lab.generate_offline_series("RELIANCE.NS", "2y", end_day=date(2026, 12, 25))
    rsi = lab._wilder_rsi(frame["close"], 14)
    assert (rsi.iloc[:14] == 50.0).all() and str(frame.index[14].date()) == "2025-02-10"  # neutral until seeded
    assert rsi.iloc[14] == pytest.approx(34.07, abs=0.005) and rsi.iloc[14] > params.rsi_oversold
    first = result["trades"][-1]
    assert (first["entry_date"], first["qty"], first["entry_price"]) == ("2025-05-29", 834, 1132.8)
    assert result["entries"] == {"attempted": 10, "filled": 10, "unaffordable": 0, "rounded_to_zero": 0}

    m, costs = result["metrics"], result["cost_model"]
    assert (m["trade_count"], m["net_return_pct"], m["gross_return_pct"]) == (10, -29.24, -26.68)
    assert costs["id"] == "india_delivery" and costs["rates_as_of"] == "2026-11-07"
    amounts = {row["key"]: row["amount"] for row in costs["breakdown"]}
    assert amounts["dp_charge"] == 130.0  # ₹13 DP charge per completed sell, 10 sells
    assert sum(amounts.values()) == pytest.approx(m["direct_costs_total"], abs=0.011) == 37808.39
    assert m["direct_costs_total"] == pytest.approx(m["statutory_fees_total"] + m["slippage_total"], abs=0.011)
    assert m["cost_drag_amount"] == pytest.approx(m["direct_costs_total"] + m["path_effect_amount"], abs=0.011)

    policy = result["tradegate_policy"]
    assert ("# Basis: engine lab-v3.5; offline_fallback prices 2025-01-21..2026-12-25 (504 sessions), "
            "sha256 97c10c860d8eb4e4; costs india_delivery (India NSE Delivery (CNC · 2026 SEBI)), "
            "15.0 bps slippage, cost rates as of 2026-11-07; starting capital 1000000.00 INR; "
            "release ") in policy["yaml"]
    assert policy["basis"] in policy["yaml"] and "Basis" not in str(yaml.safe_load(policy["yaml"]))



def test_saved_offline_run_replays_its_end_date_through_the_api(
    client: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saved lab-v3.2 synthetic run is recalculated on its own window, not rolled forward to today."""
    import json

    saved = json.loads((Path(__file__).parent / "fixtures" / "lab_v3_2_reliance_offline_saved_run.json")
                       .read_text(encoding="utf-8"))["result"]
    query = {key: str(value) for key, value in saved["params"].items()}
    query |= {"offline": "1", "end_date": saved["end_date"]}
    response = client.get("/api/lab/run", params=query)
    assert response.status_code == 200, response.text
    result = response.json()
    for key in ("sessions", "start_date", "end_date", "data_fingerprint", "data_source", "params"):
        assert result[key] == saved[key], key
    assert result["replay_end_date"] == "2026-12-25" and result["data_fingerprint"].startswith("97c10c860d8eb4e4")
    assert (result["engine_version"], saved["engine_version"]) == (lab.ENGINE_VERSION, "lab-v3.2")
    assert (result["metrics"]["net_return_pct"], saved["metrics"]["net_return_pct"]) == (-29.24, -8.81)

    policy = client.get("/api/lab/tradegate-policy", params=query)
    assert policy.status_code == 200 and "2025-01-21..2026-12-25 (504 sessions)" in policy.text

    unpinned = client.get("/api/lab/run", params=query | {"end_date": ""}).json()
    assert unpinned["replay_end_date"] is None

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A rejected replay date must not fetch data")

    monkeypatch.setattr(lab, "fetch_daily_bars", forbidden)
    rejected = client.get("/api/lab/run", params=query | {"offline": ""})
    assert rejected.status_code == 400 and "only for synthetic offline runs" in rejected.json()["error"]


@pytest.mark.parametrize(("raw", "message"), [
    ("2026/12/25", "YYYY-MM-DD"),
    ("25-12-2026", "YYYY-MM-DD"),
    ("2026-12-25T00:00", "YYYY-MM-DD"),
    ("2026-02-30", "not a real calendar date"),
    ("2026-13-01", "not a real calendar date"),
    ("2026-12-26", "weekday"),
    ("2026-12-29", "future"),
    ("1999-12-31", "on or after 2000-01-03"),
])
def test_replay_end_date_rejects_malformed_impossible_and_future_dates(raw: str, message: str) -> None:
    with pytest.raises(LabValidationError, match=message):
        lab.parse_replay_end_date(raw, offline=True, today=date(2026, 12, 28))


def test_replay_end_date_is_offline_only_and_optional() -> None:
    assert lab.parse_replay_end_date(None, offline=False) is None
    assert lab.parse_replay_end_date("  ", offline=True) is None
    assert lab.parse_replay_end_date(" 2026-12-28 ", offline=True, today=date(2026, 12, 28)) == "2026-12-28"
    with pytest.raises(LabValidationError, match="only for synthetic offline runs"):
        lab.parse_replay_end_date("2026-12-25", offline=False)
    params = lab.parse_lab_params({"symbol": "AAPL", "offline": "1", "end_date": "2026-12-25"})
    assert params.end_date == "2026-12-25"
    with pytest.raises(LabValidationError, match="only for synthetic offline runs"):
        run_backtest(LabParams(symbol="AAPL", end_date="2026-12-25"), counters=None)
    assert lab.parse_lab_params({"symbol": "AAPL"}).end_date is None


def test_replay_end_date_never_relabels_a_different_pinned_window(monkeypatch: pytest.MonkeyPatch) -> None:
    params = LabParams(symbol="RELIANCE.NS", offline=True, end_date="2026-12-25")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A conflicting replay window must not fetch data")

    with monkeypatch.context() as patched:
        patched.setattr(lab, "fetch_daily_bars", forbidden)
        with pytest.raises(LabValidationError, match="conflicts with the pinned window ending 2026-12-24"):
            run_backtest(params, counters=None, end_day=date(2026, 12, 24))
    same = run_backtest(params, counters=None, end_day=date(2026, 12, 25))
    assert (same["replay_end_date"], same["end_date"]) == ("2026-12-25", "2026-12-25")
    plain = run_backtest(LabParams(symbol="RELIANCE.NS", offline=True), counters=None, end_day=date(2026, 12, 25))
    assert plain["replay_end_date"] is None and plain["end_date"] == "2026-12-25"


def test_release_identity_prefers_build_sha_and_ignores_malformed_values() -> None:
    from trading_system.ui.release import release_info

    sha = "b44513b542fb507df59936cdd791f7013ce651e3"
    assert release_info({})["commit"] is None and release_info({})["source"] == "unknown"
    assert release_info({"VERCEL_GIT_COMMIT_SHA": sha.upper()}) == {
        "engine_version": lab.ENGINE_VERSION, "commit": sha, "short": sha[:12], "source": "vercel",
        "url": f"https://github.com/hkedia08/trading-desk/commit/{sha}",
    }
    assert release_info({"TS_RELEASE_SHA": "a" * 40, "VERCEL_GIT_COMMIT_SHA": sha})["source"] == "build"
    assert release_info({"TS_RELEASE_SHA": "main; rm -rf", "RENDER_GIT_COMMIT": sha})["source"] == "render"
    assert release_info({"TS_RELEASE_SHA": "<script>"})["commit"] is None


def test_too_short_single_run_is_rejected(client: Any) -> None:
    with pytest.raises(LabValidationError, match="302 sessions"):
        run_backtest(LabParams(symbol="AAPL", strategy="dual_ema", range_key="1y", slow_window=300, offline=True),
                     counters=None)
    response = client.get("/api/lab/run", params={
        "symbol": "AAPL", "strategy": "dual_ema", "range": "1y", "slow_window": "300", "offline": "1",
    })
    assert response.status_code == 400
    assert "302 sessions" in response.json()["error"]


def test_incomplete_benchmark_never_backfills(monkeypatch: pytest.MonkeyPatch) -> None:
    data = lab.generate_offline_series("AAPL", "1y")
    data.attrs["instrument"] = {"symbol": "AAPL", "currency": "USD", "exchange": "NMS"}
    bench = data.iloc[1:].copy()
    bench.attrs["instrument"] = {"symbol": "SPY", "currency": "USD", "exchange": "PCX"}

    def fetch(symbol: str, *_args: Any, **_kwargs: Any) -> lab.SeriesResult:
        return lab.SeriesResult(symbol, data if symbol == "AAPL" else bench, "live_yahoo", "Live Market Data")

    monkeypatch.setattr(lab, "fetch_daily_bars", fetch)
    res = run_backtest(LabParams(symbol="AAPL", strategy="dual_ema", benchmark="SPY", range_key="1y"), counters=None)
    assert res["benchmark_missing_dates"] == [data.index[0].strftime("%Y-%m-%d")]
    assert res["benchmark_covers_sessions"] is False
    assert res["metrics"]["benchmark_return_pct"] is None and res["metrics"]["excess_return_pct"] is None
    assert not any("SPY" in s["name"] for s in res["charts"]["lab-equity"]["series"])


def test_research_holdout_chart_ends_at_holdout(tmp_path: Path) -> None:
    import csv
    import gzip

    from trading_system.ui import readonly
    from trading_system.ui.research import Research

    folder = tmp_path / "us-strategy-research"
    folder.mkdir()
    fields = ["window", "variant", "description", "family", "cagr", "total_return", "volatility", "sharpe",
              "max_drawdown", "information_ratio", "dsr", "start", "end"]
    with (folder / "results.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerow({"window": "holdout", "variant": "SPY", "description": "buy & hold", "family": "benchmark",
                         "cagr": "0.1", "total_return": "0.1", "start": "2026-01-02", "end": "2026-01-05"})
    with gzip.open(folder / "daily_equity.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        fh.write("date,SPY\n2026-01-01,90\n2026-01-02,100\n2026-01-05,110\n2026-01-06,55\n")
    study = Research(tmp_path)._us_research(folder, readonly.Issues())
    assert study["curves"]["SPY buy & hold (benchmark)"] == [("2026-01-02", 100.0), ("2026-01-05", 110.0)]


def test_whole_share_reduction_to_zero_closes_position() -> None:
    import numpy as np

    calc = LabCostCalculator("none", "RELIANCE.NS", "IN", slippage_bps=0)
    params = LabParams(symbol="RELIANCE.NS", market="IN", capital=1000.0, position_size_pct=100,
                       stop_loss_pct=0, take_profit_pct=0)
    frame = _bars([1000.0, 1000.0, 1000.0], [1000.0, 1000.0, 500.0])
    equity, trades, _, exposed, _ = lab._simulate_single(
        frame, np.array([1.0, 0.15, 0.15]), params, calc, apply_costs=True,
    )
    assert equity[-1] == 1000.0 and exposed == 1
    assert len(trades) == 1 and trades[0]["qty"] == 1 and trades[0]["exit_price"] == 1000.0


def test_resized_round_trip_record_reconciles() -> None:
    import numpy as np

    calc = LabCostCalculator("none", "AAPL", "US", slippage_bps=0)
    params = LabParams(symbol="AAPL", market="US", capital=1000.0, position_size_pct=100,
                       stop_loss_pct=0, take_profit_pct=0)
    frame = _bars([100.0, 100.0, 101.0, 200.0, 100.0], [100.0, 101.0, 200.0, 180.0, 100.0])
    equity, trades, _, _, entries = lab._simulate_single(
        frame, np.array([1.0, 1.0, 0.15, 0.0, 0.0]), params, calc, apply_costs=True,
    )
    assert equity[-1] == pytest.approx(1850.0) and entries["filled"] == 1 and len(trades) == 1
    trade = trades[0]
    assert trade["qty"] == 10 and trade["entry_price"] == 100.0 and trade["exit_price"] == 185.0
    assert trade["gross_pnl"] == 850.0 and trade["net_pnl"] == 850.0 and trade["fees"] == 0.0
    assert trade["return_pct"] == 85.0


def test_small_target_change_resizes_low_cap_position() -> None:
    import numpy as np

    calc = LabCostCalculator("none", "AAPL", "US", slippage_bps=0)
    params = LabParams(symbol="AAPL", market="US", capital=10_000.0, position_size_pct=10,
                       stop_loss_pct=0, take_profit_pct=0)
    frame = _bars([100.0] * 4, [100.0, 100.0, 100.0, 200.0])
    equity, _, _, _, _ = lab._simulate_single(
        frame, np.array([0.10, 0.10, 0.05, 0.05]), params, calc, apply_costs=True,
    )
    # 10 shares trimmed to 5 at the day-3 open, so the close doubling adds 500 rather than 1000.
    assert equity[-1] == pytest.approx(10_500.0)


def test_cost_mode_must_match_ticker_market(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A mismatched cost model must be rejected before data or simulation")

    for symbol, cost_mode in (("AAPL", "india_delivery"), ("AAPL", "india_intraday"), ("RELIANCE.NS", "us_zero")):
        with pytest.raises(LabValidationError, match="matching market"):
            lab.parse_lab_params({"symbol": symbol, "cost_mode": cost_mode, "offline": "1"})
        with monkeypatch.context() as patch:
            patch.setattr(lab, "fetch_daily_bars", forbidden)
            patch.setattr(lab, "compute_target_weights", forbidden)
            with pytest.raises(LabValidationError, match="matching market"):
                run_backtest(LabParams(symbol=symbol, cost_mode=cost_mode, offline=True), counters=None)
            for endpoint in ("/api/lab/run", "/api/lab/tradegate-policy"):
                response = client.get(endpoint, params={"symbol": symbol, "cost_mode": cost_mode, "offline": "1"})
                assert response.status_code == 400 and "matching market" in response.json()["error"]
            response = client.get("/api/lab/tradegate-policy", params={
                "symbol": symbol, "cost_mode": cost_mode, "mc_p95_drawdown_pct": "-10", "annual_vol_pct": "20",
                "position_size_pct": "50",
            })
            assert response.status_code == 400 and "matching market" in response.json()["error"]

    assert lab.parse_lab_params({"symbol": "AAPL", "cost_mode": "us_zero", "offline": "1"}).cost_mode == "us_zero"
    assert lab.parse_lab_params({"symbol": "AAPL", "offline": "1"}).cost_mode == "us_zero"
    assert lab.parse_lab_params({"symbol": "AAPL", "cost_mode": "none"}).cost_mode == "none"
    assert lab.parse_lab_params({"symbol": "RELIANCE.NS", "cost_mode": "india_delivery"}).cost_mode == "india_delivery"
    res = run_backtest(LabParams(symbol="AAPL", cost_mode="us_zero", offline=True), counters=None)
    assert res["currency"] == "USD" and res["cost_model"]["id"] == "us_zero"


@pytest.mark.parametrize(("symbol", "market"), [
    ("AAPL", "IN"), ("RELIANCE", "IN"), ("^GSPC", "IN"), ("RELIANCE.NS", "US"), ("TCS.BO", "US"), ("^NSEI", "US"),
    ("NIFTY50", "us"),
])
def test_explicit_market_must_match_ticker(client: Any, monkeypatch: pytest.MonkeyPatch, symbol: str,
                                           market: str) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A contradicting market must be rejected before data or simulation")

    monkeypatch.setattr(lab, "fetch_daily_bars", forbidden)
    with pytest.raises(LabValidationError, match="does not match ticker"):
        lab.parse_lab_params({"symbol": symbol, "market": market, "offline": "1"})
    with pytest.raises(LabValidationError, match="does not match ticker"):
        run_backtest(LabParams(symbol=symbol, market=market, offline=True), counters=None)
    with pytest.raises(LabValidationError, match="does not match ticker"):
        lab.build_tradegate_policy(symbol=symbol, market=market, strategy="dual_ema", capital=100_000.0,
                                   position_size_pct=50, stop_loss_pct=8, annual_vol_pct=20, max_drawdown_pct=-10,
                                   mc_p95_drawdown_pct=-12)
    risk = {"mc_p95_drawdown_pct": "-12", "annual_vol_pct": "20", "position_size_pct": "50"}
    for endpoint, extra in (("/api/lab/run", {"offline": "1"}), ("/api/lab/tradegate-policy", risk)):
        response = client.get(endpoint, params={"symbol": symbol, "market": market, **extra})
        assert response.status_code == 400 and "does not match ticker" in response.json()["error"]


def test_matching_explicit_market_is_accepted() -> None:
    for symbol, market, currency in (("AAPL", "US", "USD"), ("RELIANCE.NS", "in", "INR"), ("^NSEI", "IN", "INR"),
                                     ("SPY", "AUTO", "USD"), ("TCS.BO", "", "INR")):
        params = lab.parse_lab_params({"symbol": symbol, "market": market, "offline": "1"})
        policy = lab.build_tradegate_policy(symbol=symbol, market=market, strategy="dual_ema", capital=100_000.0,
                                            position_size_pct=50, stop_loss_pct=8, annual_vol_pct=20,
                                            max_drawdown_pct=-10, mc_p95_drawdown_pct=-12)
        assert params.market == policy["market"] and policy["currency"] == currency
        assert f'allowed: ["{policy["market"]}:{symbol}"]' in policy["yaml"]


@pytest.mark.parametrize("basis", [None, "lab-v3.5; offline synthetic prices; rates 2026-04-04"])
def test_policy_export_keeps_paper_only_header_and_basis(basis: str | None) -> None:
    policy = lab.build_tradegate_policy(symbol="AAPL", market="AUTO", strategy="dual_ema", capital=100_000.0,
                                        position_size_pct=50, stop_loss_pct=8, annual_vol_pct=20,
                                        max_drawdown_pct=-10, mc_p95_drawdown_pct=-12, basis=basis)
    lines = policy["yaml"].splitlines()
    assert lines[0] == "# TradeGate v1 research policy (no live mode)"
    expected = basis or "supplied risk metrics only; not tied to a verified Lab run"
    assert f"# Basis: {expected}" in lines
    assert "allowed_modes: [BACKTEST, PAPER, SANDBOX]" in lines and "LIVE" not in policy["yaml"].split("\n", 1)[1]

def test_india_dp_charged_once_per_sell_day() -> None:
    import numpy as np

    calc = LabCostCalculator("india_delivery", "RELIANCE.NS", "IN", slippage_bps=0)
    # Day 3: the 100% -> 50% trim fills at the open, then the low breaks the 5% stop in the same session.
    params = LabParams(symbol="RELIANCE.NS", market="IN", cost_mode="india_delivery", capital=100_000.0,
                       position_size_pct=100, stop_loss_pct=5, take_profit_pct=0)
    frame = _bars([100.0] * 3, [100.0, 100.0, 96.0], lows=[100.0, 100.0, 90.0])
    _, trades, fees, _, _ = lab._simulate_single(frame, np.array([1.0, 0.5, 0.5]), params, calc, apply_costs=True)
    assert len(trades) == 1 and trades[0]["exit_date"] == str(frame.index[2].date())
    assert fees["dp_charge"] == pytest.approx(13.0)

    # Trim on day 3 and exit on day 4: separate sessions, so DP is charged on each.
    params = LabParams(symbol="RELIANCE.NS", market="IN", cost_mode="india_delivery", capital=100_000.0,
                       position_size_pct=100, stop_loss_pct=0, take_profit_pct=0)
    frame = _bars([100.0] * 4, [100.0] * 4)
    _, trades, fees, _, _ = lab._simulate_single(
        frame, np.array([1.0, 0.5, 0.0, 0.0]), params, calc, apply_costs=True,
    )
    assert len(trades) == 1
    assert fees["dp_charge"] == pytest.approx(26.0)


def test_pnl_attribution_separates_open_position_from_closed_trades() -> None:
    """Open vs flat at the end of the pinned synthetic runs; totals come from cash flows, not rounded rows."""
    aapl = run_backtest(lab.parse_lab_params({"symbol": "AAPL", "offline": "1", "strategy": "dual_ema",
                                              "cost_mode": "us_zero", "benchmark": "NONE"}),
                        counters=None, end_day=date(2026, 12, 25))
    assert (aapl["sessions"], aapl["data_fingerprint"][:16]) == (504, "a0e5b434ba7c9a89")
    assert aapl["entries"]["filled"] == aapl["metrics"]["trade_count"] + 1 == 14
    a = aapl["pnl_attribution"]
    assert a["open_position"] == {
        "entry_date": "2026-12-23", "qty": 406.5345, "avg_entry_price": 224.22, "resized": False,
        "fees_paid": 0.0, "mark_date": "2026-12-25", "mark_price": 239.59, "market_value": 97400.58,
        "round_trip_net_pnl": 6247.52,
    }
    assert (a["closed_trades"], a["trades_listed"]) == (13, 13)
    assert (a["closed_net_pnl"], a["total_net_pnl"]) == (-3518.45, 2729.07)
    assert a["total_net_pnl"] == round(aapl["metrics"]["final_equity_net"] - aapl["metrics"]["initial_capital"], 2)
    # The rounded rows differ from the precise closed total, so subtraction would misstate the open position.
    assert round(sum(t["net_pnl"] for t in aapl["trades"]), 2) == -3518.43

    reliance = run_backtest(lab.parse_lab_params({"symbol": "RELIANCE.NS", "offline": "1", "strategy": "rsi_reversion",
                                                  "benchmark": "NONE"}), counters=None, end_day=date(2026, 12, 25))
    r = reliance["pnl_attribution"]
    assert r["open_position"] is None and reliance["entries"]["filled"] == reliance["metrics"]["trade_count"] == 10
    assert r["closed_net_pnl"] == r["total_net_pnl"] == -292391.9
    assert round(sum(t["net_pnl"] for t in reliance["trades"]), 2) == -292391.88


def test_open_round_trip_with_partial_sell_reconciles_with_ending_equity() -> None:
    import numpy as np

    calc = LabCostCalculator("us_zero", "AAPL", "US", slippage_bps=5)
    params = LabParams(symbol="AAPL", market="US", cost_mode="us_zero", capital=100_000.0,
                       position_size_pct=100, stop_loss_pct=0, take_profit_pct=0)
    frame = _bars([100.0, 100.0, 110.0, 105.0], [100.0, 108.0, 104.0, 107.0])
    attribution: dict[str, Any] = {}
    equity, trades, _, _, _ = lab._simulate_single(
        frame, np.array([1.0, 0.5, 0.5, 0.5]), params, calc, apply_costs=True, attribution=attribution,
    )
    assert trades == [] and attribution["closed_net"] == 0.0
    held = attribution["open"]
    assert held["sold_value"] > 0 and held["qty"] < held["bought_qty"]
    assert held["net"] == pytest.approx(float(equity[-1]) - 100_000.0, abs=1e-6)
    summary = lab._pnl_attribution(attribution, trades, float(equity[-1]) - 100_000.0, "USD")
    assert summary["open_position"]["resized"] is True and "unrealized_net_pnl" not in summary["open_position"]
    assert summary["open_position"]["round_trip_net_pnl"] == summary["total_net_pnl"]


def test_pnl_attribution_counts_trades_beyond_the_listed_log() -> None:
    trades = [{"net_pnl": 1.0}] * (lab.TRADE_LOG_LIMIT + 50)
    summary = lab._pnl_attribution({"closed_net": 150.0, "open": None}, trades, 150.0, "USD")
    assert (summary["closed_trades"], summary["trades_listed"]) == (150, lab.TRADE_LOG_LIMIT)


@pytest.mark.parametrize("ticker", ["\u017fPY", "\u00df", "\u0131BM"])
def test_benchmark_symbols_are_validated_before_uppercasing(ticker: str) -> None:
    with pytest.raises(LabValidationError, match="Invalid ticker"):
        lab.parse_lab_params({"benchmark": ticker})
    with pytest.raises(LabValidationError, match="Invalid ticker"):
        run_backtest(LabParams(symbol="AAPL", benchmark=ticker, offline=True), counters=None)


@pytest.mark.parametrize(
    "field, value",
    [("open", float("inf")), ("close", float("inf")), ("high", -1.0),
     ("low", 101.0), ("volume", -1.0), ("timestamp", 1e100)],
)
def test_malformed_market_bars_return_actionable_outage(
    client: Any, monkeypatch: pytest.MonkeyPatch, field: str, value: float,
) -> None:
    prices = [100.0] * 60
    quotes = {key: prices.copy() for key in ("open", "high", "low", "close", "volume")}
    timestamps = [1_700_000_000 + i * 86400 for i in range(60)]
    if field == "timestamp":
        timestamps[-1] = value
    else:
        quotes[field][-1] = value
    payload = {"chart": {"result": [{"timestamp": timestamps, "indicators": {"quote": [quotes]}}]}}

    class Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return payload

    monkeypatch.setattr(lab, "LAB_CACHE", MarketDataCache(ttl_s=0))
    monkeypatch.setattr(lab.requests, "get", lambda *args, **kwargs: Response())
    with pytest.raises(lab.LabDataUnavailable):
        lab.fetch_daily_bars("BADBARS", "2y", cache=MarketDataCache(ttl_s=0))
    before = client.get("/api/lab/stats").json()["lab_backtests_run"]
    response = client.get("/api/lab/run", params={"symbol": "BADBARS"})
    assert response.status_code == 503
    assert response.json()["code"] == "market_data_unavailable"
    assert client.get("/api/lab/stats").json()["lab_backtests_run"] == before


# --------------------------------------------------------------------------- Monte Carlo deterministic seeding


def test_monte_carlo_is_deterministic_and_well_ordered() -> None:
    r1 = run_backtest(
        LabParams(symbol="NVDA", strategy="dual_ema", range_key="2y", mc_paths=200, seed=42, offline=True),
        counters=None,
    )
    r2 = run_backtest(
        LabParams(symbol="NVDA", strategy="dual_ema", range_key="2y", mc_paths=200, seed=42, offline=True),
        counters=None,
    )
    r3 = run_backtest(
        LabParams(symbol="NVDA", strategy="dual_ema", range_key="2y", mc_paths=200, seed=99, offline=True),
        counters=None,
    )
    assert r1["monte_carlo"] == r2["monte_carlo"]
    mc = r1["monte_carlo"]
    assert mc["paths"] == 200 and mc["seed"] == 42
    assert mc["p5_return_pct"] <= mc["p50_return_pct"] <= mc["p95_return_pct"]
    assert mc["p99_drawdown_pct"] <= mc["p95_drawdown_pct"] <= mc["p50_drawdown_pct"] <= 0.0
    assert len(mc["bands"]["dates"]) == len(mc["bands"]["p5"]) == len(mc["bands"]["p95"]) > 10
    assert r1["monte_carlo"]["bands"]["p50"] != r3["monte_carlo"]["bands"]["p50"] or r1["metrics"]["trade_count"] == 0


# --------------------------------------------------------------------------- Ticker validation & SSRF protection


@pytest.mark.parametrize(
    "bad_symbol",
    [
        "",
        "   ",
        "http://169.254.169.254/latest/meta-data/",
        "../etc/passwd",
        "RELIANCE.NS?interval=1m",
        "AAPL#frag",
        "user@evil.com",
        "TCS.NS/../../x",
        "A" * 21,
        ".HIDDEN",
        "-FLAG",
        "BAD TICKER",
        "\u017fPY",
        "\u00df",
        "\u0131BM",
    ],
)
def test_ssrf_and_invalid_symbols_are_rejected(client: Any, bad_symbol: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Outbound HTTP must never fire for invalid ticker")

    monkeypatch.setattr(lab.requests, "get", _boom)

    with pytest.raises(LabValidationError):
        validate_symbol(bad_symbol)

    if bad_symbol.strip():
        r = client.get("/api/lab/run", params={"symbol": bad_symbol})
        assert r.status_code == 400
        assert r.json()["ok"] is False


def test_yahoo_fetch_cache_and_explicit_offline_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = MarketDataCache(ttl_s=900.0, max_entries=8)
    calls: list[str] = []

    # Build a synthetic valid Yahoo chart JSON response (60 daily bars)
    base_ts = 1_700_000_000
    n = 60
    ts = [base_ts + i * 86400 for i in range(n)]
    prices = [100.0 + i * 0.5 for i in range(n)]
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"symbol": "AAPL", "currency": "USD", "exchangeName": "NMS"},
                    "timestamp": ts,
                    "indicators": {
                        "quote": [
                            {
                                "open": prices,
                                "high": [p * 1.01 for p in prices],
                                "low": [p * 0.99 for p in prices],
                                "close": prices,
                                "volume": [100000] * n,
                            }
                        ],
                        "adjclose": [{"adjclose": prices}],
                    },
                }
            ],
            "error": None,
        }
    }

    class FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return payload

    def fake_get(url: str, **kwargs: Any) -> FakeResp:
        calls.append(url)
        assert url.startswith("https://query1.finance.yahoo.com/v8/finance/chart/")
        assert kwargs.get("allow_redirects") is False
        return FakeResp()

    monkeypatch.setattr(lab.requests, "get", fake_get)

    first = lab.fetch_daily_bars("AAPL", "1y", cache=cache)
    assert first.source == "live_yahoo" and first.badge == "Live Market Data"
    assert len(calls) == 1

    second = lab.fetch_daily_bars("AAPL", "1y", cache=cache)
    assert second.source == "cached_yahoo" and "15m Cache" in second.badge
    assert second.frame.attrs["instrument"] == {"symbol": "AAPL", "currency": "USD", "exchange": "NMS"}
    assert len(calls) == 1  # served from cache!

    # Network failure must not silently replace historical prices with generated data.
    def fail_get(*args: Any, **kwargs: Any) -> Any:
        raise lab.requests.ConnectionError("offline")

    monkeypatch.setattr(lab.requests, "get", fail_get)
    with pytest.raises(lab.LabDataUnavailable, match=r"TCS\.NS"):
        lab.fetch_daily_bars("TCS.NS", "1y", cache=cache)
    fb = lab.fetch_daily_bars("TCS.NS", "1y", cache=cache, offline=True)
    assert fb.source == "offline_fallback" and fb.badge == "Offline Synthetic Preview"
    assert len(fb.frame) == 252


def test_market_data_failure_returns_actionable_error_not_sample(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_get(*args: Any, **kwargs: Any) -> Any:
        raise lab.requests.ConnectionError("feed down")

    monkeypatch.setattr(lab.requests, "get", fail_get)
    stats = client.get("/api/lab/stats").json()
    for path in ("/api/lab/run", "/api/lab/tradegate-policy"):
        response = client.get(path, params={"symbol": "OUTAGE"})
        assert response.status_code == 503
        assert response.json()["code"] == "market_data_unavailable"
        assert "Retry" in response.json()["error"]
        assert "metrics" not in response.json()
    assert client.get("/api/lab/stats").json() == stats
    preview = client.get("/api/lab/run", params={"symbol": "OUTAGE", "offline": "1"}).json()
    assert preview["ok"] and preview["data_source"] == "offline_fallback"


def test_benchmark_outage_does_not_mix_market_and_generated_data(monkeypatch: pytest.MonkeyPatch) -> None:
    def fetch(symbol: str, *args: Any, **kwargs: Any) -> lab.SeriesResult:
        if symbol == "QQQ":
            raise lab.LabDataUnavailable(symbol)
        return lab.SeriesResult(symbol, lab.generate_offline_series(symbol, "2y"), "live_yahoo", "Live Market Data")

    monkeypatch.setattr(lab, "fetch_daily_bars", fetch)
    with pytest.raises(lab.LabDataUnavailable, match="QQQ"):
        run_backtest(LabParams(symbol="SPY", benchmark="QQQ"), counters=None)


def test_demo_home_distinguishes_example_portfolio(env: dict[str, Any]) -> None:
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from trading_system.ui.app import create_app

    with TestClient(create_app(replace(env["cfg"], environment="demo")), base_url="http://127.0.0.1") as demo:
        html = demo.get("/paper").text
    assert "Example portfolio below" in html
    assert "not your account" in html
    assert 'id="desk-start-backtest"' in html


# --------------------------------------------------------------------------- HTTP routes, OG tags, TradeGate YAML


def test_lab_endpoints_og_tags_tradegate_yaml_and_stateless_guarantee(env: dict[str, Any], client: Any) -> None:
    before = _snapshot(env["root"])

    # 1. Overview has Hero CTA to /lab + OpenGraph tags
    ov = client.get("/")
    assert ov.status_code == 200
    assert 'href="/lab"' in ov.text
    assert 'property="og:title"' in ov.text
    assert 'property="og:description"' in ov.text
    assert 'property="og:image"' in ov.text and "/og-image.svg" in ov.text
    assert 'name="twitter:card" content="summary_large_image"' in ov.text

    # 2. /static/og-image.svg serves crisp SVG
    og_svg = client.get("/static/og-image.svg")
    assert og_svg.status_code == 200
    assert "image/svg+xml" in og_svg.headers["content-type"]
    assert "<svg" in og_svg.text and "TRADING" in og_svg.text

    # 3. /lab page renders quick picks, strategy selector, Monte Carlo & TradeGate panels
    lab_html = client.get("/lab")
    assert lab_html.status_code == 200
    for needle in ("RELIANCE.NS", "^NSEI", "NVDA", "SPY", "Monte Carlo", "Protect with TradeGate", "/static/lab.js"):
        assert needle in lab_html.text, needle

    # 4. /api/lab/run runs stateless backtest and increments cookieless counter
    stats_before = client.get("/api/lab/stats").json()
    run_resp = client.get(
        "/api/lab/run",
        params={
            "symbol": "RELIANCE.NS",
            "strategy": "mtf_regime_momentum",
            "range": "2y",
            "cost_mode": "india_delivery",
            "offline": "1",
        },
    )
    assert run_resp.status_code == 200
    body = run_resp.json()
    assert body["ok"] is True and body["symbol"] == "RELIANCE.NS" and body["currency"] == "INR"
    assert body["tradegate_policy"]["profile"] == "india-research"
    assert 'allowed: ["IN:RELIANCE.NS"]' in body["tradegate_policy"]["yaml"]

    # 5. /api/lab/tradegate-policy exports YAML & JSON and increments policy_exports counter
    yaml_resp = client.get("/api/lab/tradegate-policy", params={"symbol": "INFY.NS", "offline": "1"})
    assert yaml_resp.status_code == 200
    assert "text/yaml" in yaml_resp.headers["content-type"]
    assert 'allowed: ["IN:INFY.NS"]' in yaml_resp.text
    assert "allowed_modes: [BACKTEST, PAPER, SANDBOX]" in yaml_resp.text
    assert "kill_switch: true" in yaml_resp.text
    assert "# Review in TradeGate: https://hkedia08-tradegate.hf.space\n" in yaml_resp.text
    assert "whitebeach" not in yaml_resp.text
    for path in ("/lab", "/paper"):
        page = client.get(path).text
        assert "https://hkedia08-tradegate.hf.space" in page and "tradegate.whitebeach" not in page

    us_pol = client.get("/api/lab/tradegate-policy", params={"symbol": "NVDA", "offline": "1", "format": "json"})
    assert us_pol.status_code == 200
    us_data = us_pol.json()
    assert us_data["profile"] == "us-research" and us_data["currency"] == "USD"
    assert 'allowed: ["US:NVDA"]' in us_data["yaml"]

    stats_after = client.get("/api/lab/stats").json()
    assert stats_after["lab_backtests_run"] == stats_before["lab_backtests_run"] + 1
    assert stats_after["policy_exports"] == stats_before["policy_exports"] + 2

    # 6. /healthz remains fast, exact JSON contract, and exposes cookieless counters in headers
    hz = client.get("/healthz")
    assert hz.status_code == 200
    assert hz.json()["ok"] is True and hz.json()["read_only"] is True
    assert hz.json()["release"]["engine_version"] == lab.ENGINE_VERSION == body["engine_version"]
    assert "# Basis: engine " + lab.ENGINE_VERSION in body["tradegate_policy"]["yaml"]
    assert 'class="release-id"' in lab_html.text and lab.ENGINE_VERSION in lab_html.text
    assert int(hz.headers["x-lab-backtests-run"]) == stats_after["lab_backtests_run"]
    assert int(hz.headers["x-policy-exports"]) == stats_after["policy_exports"]

    # 7. Mutating methods remain strictly rejected (405)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert client.request(method, "/api/lab/run").status_code == 405
        assert client.request(method, "/api/lab/tradegate-policy").status_code == 405

    # 8. Paper SQLite ledger & all state files are 100% untouched
    assert _snapshot(env["root"]) == before


def test_lab_number_inputs_valid_html5_steps_and_echarts_load_order(client: Any) -> None:
    import re
    from decimal import Decimal

    html = client.get("/lab").text

    # echarts.min.js MUST load before lab.js so all 4 canvases render on initial page load
    echarts_idx = html.find("/static/vendor/echarts.min.js")
    labjs_idx = html.find("/static/lab.js")
    assert 0 <= echarts_idx < labjs_idx, "echarts.min.js must appear before lab.js"

    # Every <input type="number"> must satisfy HTML5 min/max/step rules for its default value
    inputs = re.findall(r'<input\b[^>]*type="number"[^>]*>', html)
    assert len(inputs) == 9
    for tag in inputs:
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', tag))
        val = Decimal(attrs["value"])
        lo = Decimal(attrs["min"])
        hi = Decimal(attrs["max"])
        step_raw = attrs.get("step", "1")
        assert lo <= val <= hi, tag
        if step_raw != "any":
            step = Decimal(step_raw)
            assert (val - lo) % step == 0, f"HTML5 step mismatch on {tag}"
        if attrs.get("name") == "capital":
            assert step_raw == "any" or all(
                (Decimal(v) - lo) % Decimal(step_raw) == 0 for v in (50000, 100000, 1000000)
            )


def test_lab_above_the_fold_layout_and_refined_paper_pill(client: Any) -> None:
    html = client.get("/lab").text
    # Collapsible advanced parameters keep left composer rail compact above the fold
    assert '<details class="lab-adv"' in html
    # Key Metrics Strip (Net Return, Cost Drag, Sharpe, Max DD) + Equity/Drawdown appear before secondary metrics
    hero_idx = html.find('class="lab-hero-strip"')
    eq_idx = html.find('id="chart-lab-equity"')
    dd_idx = html.find('id="chart-lab-drawdown"')
    sec_idx = html.find('id="lab-metrics-grid"')
    assert 0 < hero_idx < eq_idx < dd_idx < sec_idx

    # Refined amber-tinted paper pill replaces yellow/black hazard stripes while keeping text/ARIA intact
    assert "SIMULATED · NO REAL MONEY" in html
    assert 'class="paper-flag"' in html
    css = client.get("/static/app.css").text
    assert "repeating-linear-gradient" not in css
    assert "@media (max-width: 1079px)" in css
