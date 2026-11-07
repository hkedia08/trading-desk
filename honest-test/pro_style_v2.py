"""Corrected professional-style test (v2).

Fixes vs pro_style_test.py:
- equity starts at 1.0, so a first-day fall counts in drawdown
- holdings drift with prices; costs are charged only on actual trades
- fair benchmarks: buy & hold, a cash/index mix with the same average
  exposure, and volatility targeting without the trend filter

Timing: signal at close t, trade at open t+1, hold open(t+1) -> open(t+2).
Long-only, no leverage, index-level paper simulation.
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd

from compare_all_index_ml import load_official_history

LOOKBACKS = (21, 63, 252)
TARGET_VOL = 0.12
VOL_SPAN = 60
BUFFER = 0.10
FEE = 0.0005
START = pd.Timestamp("2023-01-01")
OUT = Path(__file__).parent / "pro-style-v2"


def signals(close, use_trend=True):
    vol = np.log(close).diff().ewm(span=VOL_SPAN).std() * np.sqrt(252)
    scale = TARGET_VOL / vol
    if use_trend:
        trend = sum((close / close.shift(n) - 1 > 0).astype(float) for n in LOOKBACKS) / len(LOOKBACKS)
        scale = trend * scale
    target = scale.clip(upper=1.0)
    target[close.shift(max(LOOKBACKS)).isna()] = np.nan
    return target


def backtest(target, ret, buffer=BUFFER, fee=FEE):
    """target: desired weight decided at close t. ret: open(t+1)->open(t+2).

    Returns daily net strategy return, weight held, turnover and cost.
    """
    weight = 0.0
    out = []
    for t, r in zip(target.to_numpy(), ret.to_numpy()):
        new = t if abs(t - weight) >= buffer else weight
        traded = abs(new - weight)
        cost = traded * fee
        gross = new * r
        net = gross - cost
        out.append((net, new, traded, cost))
        # drift: index slice grows by (1+r), cash stays; portfolio grows by (1+gross)
        weight = new * (1 + r) / (1 + net) if (1 + net) > 0 else 0.0
    return pd.DataFrame(out, index=target.index, columns=["net", "w", "turnover", "cost"])


def stats(r):
    eq = pd.concat([pd.Series([1.0]), (1 + r.reset_index(drop=True)).cumprod()])
    years = len(r) / 252
    sd = r.std()
    return {
        "cagr_%": (eq.iloc[-1] ** (1 / years) - 1) * 100,
        "vol_%": sd * np.sqrt(252) * 100,
        "sharpe": r.mean() / sd * np.sqrt(252) if sd > 0 else 0.0,
        "max_drawdown_%": (eq / eq.cummax() - 1).min() * 100,
    }


def run_index(prices):
    close, open_ = prices["Close"].astype(float), prices["Open"].astype(float)
    ret = open_.shift(-2) / open_.shift(-1) - 1
    trend_t, vol_t = signals(close, True), signals(close, False)
    df = pd.DataFrame({"trend": trend_t, "volt": vol_t, "ret": ret}).dropna()
    df = df[df.index >= START]
    s = backtest(df["trend"], df["ret"])
    v = backtest(df["volt"], df["ret"])
    avg_w = s["w"].mean()
    mix = backtest(pd.Series(avg_w, index=df.index), df["ret"], buffer=0.05)
    years = len(df) / 252
    row = {"from": str(df.index[0].date()), "to": str(df.index[-1].date()),
           "avg_invested_%": avg_w * 100,
           "annual_turnover_x": s["turnover"].sum() / years,
           "total_cost_%": s["cost"].sum() * 100}
    for name, r in (("trend", s["net"]), ("buyhold", df["ret"]), ("mix", mix["net"]), ("voltarget", v["net"])):
        row.update({f"{name}_{k}": x for k, x in stats(r).items()})
    return row


def main():
    valid, _, _, _ = load_official_history()
    rows = [{"index": k, **run_index(p)} for k, p in valid.items()]
    res = pd.DataFrame(rows).round(2)
    OUT.mkdir(exist_ok=True)
    res.to_csv(OUT / "results.csv", index=False)
    med = lambda c: float(res[c].median())
    summary = {"indexes": len(res)}
    for name in ("trend", "buyhold", "mix", "voltarget"):
        for k in ("cagr_%", "sharpe", "max_drawdown_%"):
            summary[f"median_{name}_{k}"] = med(f"{name}_{k}")
    summary.update({
        "median_avg_invested_%": med("avg_invested_%"),
        "median_annual_turnover_x": med("annual_turnover_x"),
        "trend_beats_mix_sharpe": int((res["trend_sharpe"] > res["mix_sharpe"]).sum()),
        "trend_beats_mix_cagr": int((res["trend_cagr_%"] > res["mix_cagr_%"]).sum()),
        "trend_smaller_dd_than_mix": int((res["trend_max_drawdown_%"] > res["mix_max_drawdown_%"]).sum()),
        "trend_beats_buyhold_sharpe": int((res["trend_sharpe"] > res["buyhold_sharpe"]).sum()),
        "trend_beats_voltarget_sharpe": int((res["trend_sharpe"] > res["voltarget_sharpe"]).sum()),
    })
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
