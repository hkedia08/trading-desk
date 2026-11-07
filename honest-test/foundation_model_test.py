"""Pretrained small time-series model (Chronos-Bolt-small, Amazon, Apache-2.0).

Zero-shot: no training on our data. At each close t the model sees only the
previous CONTEXT closes and forecasts close t+1. Signal: invested if the
median forecast is above close t. Trade at open t+1, earn open(t+1)->open(t+2).

Caveat: the model's pre-training corpus may include market-like series, so
results can be optimistic; it is not guaranteed to be a fresh hold-out.
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from chronos import BaseChronosPipeline

from compare_all_index_ml import load_official_history
from pro_style_v2 import START, backtest, stats

CONTEXT = 256
BATCH = 256
OUT = Path(__file__).parent / "foundation-model"


def forecast(pipe, close, dates):
    vals = close.to_numpy(dtype=np.float32)
    pos = [close.index.get_loc(d) for d in dates]
    preds = []
    for i in range(0, len(pos), BATCH):
        ctx = torch.tensor(np.stack([vals[p - CONTEXT + 1:p + 1] for p in pos[i:i + BATCH]]))
        q, _ = pipe.predict_quantiles(ctx, prediction_length=1, quantile_levels=[0.5])
        preds.append(q[:, 0, 0].numpy())
    return pd.Series(np.concatenate(preds), index=dates)


def main():
    torch.manual_seed(0)
    pipe = BaseChronosPipeline.from_pretrained("amazon/chronos-bolt-small", device_map="cpu", torch_dtype=torch.float32)
    valid, _, _, _ = load_official_history()
    rows = []
    for label, p in valid.items():
        close, open_ = p["Close"].astype(float), p["Open"].astype(float)
        ret = open_.shift(-2) / open_.shift(-1) - 1
        nxt_up = (close.shift(-1) > close)
        dates = close.index[(close.index >= START) & ret.notna() & close.shift(-1).notna()]
        dates = dates[[close.index.get_loc(d) >= CONTEXT - 1 for d in dates]]
        med = forecast(pipe, close, dates)
        up_pred = med > close.loc[dates]
        actual = nxt_up.loc[dates]
        sig = up_pred.astype(float)
        s = backtest(sig, ret.loc[dates], buffer=0.5)
        bh = ret.loc[dates]
        st, b = stats(s["net"]), stats(bh)
        rows.append({
            "index": label, "days": len(dates),
            "accuracy_%": (up_pred == actual).mean() * 100,
            "always_up_accuracy_%": actual.mean() * 100,
            "pred_up_share_%": up_pred.mean() * 100,
            "annual_turnover_x": s["turnover"].sum() / (len(dates) / 252),
            **{f"model_{k}": v for k, v in st.items()},
            **{f"buyhold_{k}": v for k, v in b.items()},
        })
        print(label, round(rows[-1]["accuracy_%"], 2), round(rows[-1]["always_up_accuracy_%"], 2), flush=True)
    res = pd.DataFrame(rows).round(2)
    OUT.mkdir(exist_ok=True)
    res.to_csv(OUT / "chronos_results.csv", index=False)
    summary = {
        "model": "amazon/chronos-bolt-small (zero-shot)",
        "indexes": len(res),
        "median_accuracy_%": float(res["accuracy_%"].median()),
        "median_always_up_accuracy_%": float(res["always_up_accuracy_%"].median()),
        "beats_always_up_count": int((res["accuracy_%"] > res["always_up_accuracy_%"]).sum()),
        "median_pred_up_share_%": float(res["pred_up_share_%"].median()),
        "median_model_cagr_%": float(res["model_cagr_%"].median()),
        "median_buyhold_cagr_%": float(res["buyhold_cagr_%"].median()),
        "median_model_sharpe": float(res["model_sharpe"].median()),
        "median_buyhold_sharpe": float(res["buyhold_sharpe"].median()),
        "median_model_maxdd_%": float(res["model_max_drawdown_%"].median()),
        "median_annual_turnover_x": float(res["annual_turnover_x"].median()),
        "beats_buyhold_sharpe_count": int((res["model_sharpe"] > res["buyhold_sharpe"]).sum()),
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
