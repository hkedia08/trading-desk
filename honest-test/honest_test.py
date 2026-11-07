"""Tune simple Nifty rules on old data, then test the winners on later data."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from ml_test import portfolio_return

ROOT = Path(__file__).resolve().parent
TRAIN_END = "2022-12-31"
TEST_START = "2023-01-01"


def load():
    raw = json.loads((ROOT / "nifty_yahoo_2010_2026.json").read_text(encoding="utf-8"))
    r = raw["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    dates = pd.to_datetime(r["timestamp"], unit="s").tz_localize("UTC").tz_convert("Asia/Kolkata").normalize()
    df = pd.DataFrame({"Open": q["open"], "Close": q["close"]}, index=dates.tz_localize(None))
    df = df[~df.index.duplicated(keep="last")].dropna()
    df = df[(df["Open"] > 0) & (df["Close"] > 0)]
    return df.loc[: "2026-11-05"]


def rules(close):
    out = {"Always invested": pd.Series(True, index=close.index)}
    for fast in (3, 5, 10, 20):
        for slow in (20, 50, 100, 200):
            if fast < slow:
                out[f"MA {fast}/{slow} crossover"] = close.rolling(fast).mean() > close.rolling(slow).mean()
    for n in (10, 20, 50, 100, 200):
        out[f"Price above {n}-day average"] = close > close.rolling(n).mean()
    for n in (5, 10, 20, 60, 120, 250):
        out[f"Momentum {n} days"] = close > close.shift(n)
    for n in (1, 2, 3, 5):
        out[f"Buy after {n}-day fall"] = close < close.shift(n)
    return out


def evaluate(df, signal, start, end):
    # Signal from day t close; trade at day t+1 open; hold to day t+2 open.
    nxt = df["Open"].shift(-2) / df["Open"].shift(-1) - 1
    outcome_date = pd.Series(df.index, index=df.index).shift(-2)
    frame = pd.DataFrame({"signal": signal, "ret": nxt, "outcome_date": outcome_date}).loc[start:end].dropna()
    frame = frame[frame["outcome_date"] <= pd.Timestamp(end)]
    if frame.empty:
        raise ValueError(f"No fully observed samples in {start} through {end}.")
    pos = frame["signal"].astype(int)
    trades = pos.diff().abs().fillna(pos.iloc[0])
    trades.iloc[-1] += pos.iloc[-1]
    up = frame["ret"] > 0
    correct = (frame["signal"] == up)
    years = len(frame) / 248
    total = portfolio_return(pos.to_numpy(), frame["ret"].to_numpy()) / 100
    hold = portfolio_return(np.ones(len(frame), dtype=int), frame["ret"].to_numpy()) / 100
    return {
        "days": len(frame),
        "direction_accuracy_percent": round(correct.mean() * 100, 2),
        "strategy_return_percent": total * 100,
        "strategy_cagr_percent": round(((1 + total) ** (1 / years) - 1) * 100, 2),
        "buy_hold_return_percent": hold * 100,
        "trades": int(trades.sum()),
    }


def main():
    df = load()
    gaps = df.index.to_series().diff().dt.days
    rows = []
    for name, signal in rules(df["Close"]).items():
        train = evaluate(df, signal, "2011-01-01", TRAIN_END)
        test = evaluate(df, signal, TEST_START, "2026-11-05")
        rows.append({"rule": name, **{f"train_{k}": v for k, v in train.items()},
                     **{f"test_{k}": v for k, v in test.items()}})
    table = pd.DataFrame(rows)
    table.round(4).to_csv(ROOT / "all_rules_train_vs_test.csv", index=False)

    best_acc = table.sort_values("train_direction_accuracy_percent", ascending=False).iloc[0]
    best_ret = table.sort_values("train_strategy_return_percent", ascending=False).iloc[0]
    always = table.loc[table["rule"] == "Always invested"].iloc[0]
    summary = {
        "data": f"Nifty 50 daily, {df.index[0].date()} to {df.index[-1].date()}, {len(df)} sessions (Yahoo; {int((gaps > 5).sum())} gaps >5 days)",
        "method": "Rules chosen on 2011-2022 only, then checked on later 2023-2026 data already inspected in prior experiments. Signal at close, trade next open, 0.05% fee per side.",
        "data_quality": "Yahoo session dates have discrepancies versus the official exchange calendar; prefer the official-data multi-index experiment.",
        "rules_tested": len(table),
        "picked_by_train_accuracy": best_acc.to_dict(),
        "picked_by_train_return": best_ret.to_dict(),
        "always_invested_baseline": always.to_dict(),
        "best_test_accuracy_any_rule_hindsight": float(table["test_direction_accuracy_percent"].max()),
        "rules_beating_buy_hold_on_test": int((table["test_strategy_return_percent"] > table["test_buy_hold_return_percent"]).sum()),
    }
    (ROOT / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    cols = ["rule", "train_direction_accuracy_percent", "test_direction_accuracy_percent",
            "train_strategy_cagr_percent", "test_strategy_cagr_percent", "test_strategy_return_percent", "test_buy_hold_return_percent"]
    print(table[cols].sort_values("test_direction_accuracy_percent", ascending=False).to_string(index=False))
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
