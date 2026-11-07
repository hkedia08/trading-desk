"""Professional-style test: preset multi-horizon trend + volatility targeting.

Based on published industry practice (AQR / Man AHL time-series momentum).
No parameters are fitted to this data. Judged on risk (drawdown, Sharpe),
not on daily direction accuracy. Long-only, no leverage, paper simulation.
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd

from compare_all_index_ml import load_official_history

LOOKBACKS = (21, 63, 252)   # ~1, 3, 12 months, standard in the literature
TARGET_VOL = 0.12           # annual volatility target
VOL_SPAN = 60               # EWMA span for realised volatility
BUFFER = 0.10               # skip trades smaller than 10% of capital
FEE = 0.0005                # 0.05% per unit traded
START = pd.Timestamp("2023-01-01")
OUT = Path(__file__).parent / "pro-style"


def simulate(prices):
    close, open_ = prices["Close"].astype(float), prices["Open"].astype(float)
    trend = sum((close / close.shift(n) - 1 > 0).astype(float) for n in LOOKBACKS) / len(LOOKBACKS)
    vol = np.log(close).diff().ewm(span=VOL_SPAN).std() * np.sqrt(252)
    target = (trend * (TARGET_VOL / vol)).clip(upper=1.0)
    target[close.shift(max(LOOKBACKS)).isna()] = np.nan

    # Decide at close t, trade at open t+1, earn open(t+1) -> open(t+2).
    ret = open_.shift(-2) / open_.shift(-1) - 1
    df = pd.DataFrame({"target": target, "ret": ret}).dropna()
    df = df[df.index >= START]
    weight, weights, costs = 0.0, [], []
    for t in df["target"]:
        new = t if abs(t - weight) >= BUFFER else weight
        costs.append(abs(new - weight) * FEE)
        weight = new
        weights.append(weight)
    df["w"], df["cost"] = weights, costs
    df["strat"] = df["w"] * df["ret"] - df["cost"]
    return df


def stats(r):
    eq = (1 + r).cumprod()
    years = len(r) / 252
    return {
        "total_return_%": (eq.iloc[-1] - 1) * 100,
        "cagr_%": (eq.iloc[-1] ** (1 / years) - 1) * 100,
        "vol_%": r.std() * np.sqrt(252) * 100,
        "sharpe": r.mean() / r.std() * np.sqrt(252),
        "max_drawdown_%": (eq / eq.cummax() - 1).min() * 100,
    }


def main():
    valid, _, _, _ = load_official_history()
    rows = []
    for label, prices in valid.items():
        df = simulate(prices)
        s, b = stats(df["strat"]), stats(df["ret"])
        rows.append({
            "index": label, "from": str(df.index[0].date()), "to": str(df.index[-1].date()),
            "avg_invested_%": df["w"].mean() * 100,
            **{f"strategy_{k}": v for k, v in s.items()},
            **{f"buyhold_{k}": v for k, v in b.items()},
        })
    res = pd.DataFrame(rows).round(2)
    OUT.mkdir(exist_ok=True)
    res.to_csv(OUT / "results.csv", index=False)
    summary = {
        "indexes": len(res),
        "median_strategy_sharpe": res["strategy_sharpe"].median(),
        "median_buyhold_sharpe": res["buyhold_sharpe"].median(),
        "better_sharpe_count": int((res["strategy_sharpe"] > res["buyhold_sharpe"]).sum()),
        "median_strategy_maxdd_%": res["strategy_max_drawdown_%"].median(),
        "median_buyhold_maxdd_%": res["buyhold_max_drawdown_%"].median(),
        "smaller_drawdown_count": int((res["strategy_max_drawdown_%"] > res["buyhold_max_drawdown_%"]).sum()),
        "median_strategy_cagr_%": res["strategy_cagr_%"].median(),
        "median_buyhold_cagr_%": res["buyhold_cagr_%"].median(),
        "higher_return_count": int((res["strategy_cagr_%"] > res["buyhold_cagr_%"]).sum()),
        "median_avg_invested_%": res["avg_invested_%"].median(),
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2, default=float))
    print(res[["index", "strategy_cagr_%", "buyhold_cagr_%", "strategy_sharpe", "buyhold_sharpe",
               "strategy_max_drawdown_%", "buyhold_max_drawdown_%"]].to_string(index=False))
    print(json.dumps(summary, indent=2, default=float))


if __name__ == "__main__":
    main()
