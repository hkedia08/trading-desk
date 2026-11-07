"""Out-of-sample Nifty direction test using regularized logistic regression."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
FEE = 0.0005


def load():
    raw = json.loads((ROOT / "nifty_yahoo_2010_2026.json").read_text(encoding="utf-8"))
    result = raw["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    dates = (
        pd.to_datetime(result["timestamp"], unit="s")
        .tz_localize("UTC")
        .tz_convert("Asia/Kolkata")
        .normalize()
        .tz_localize(None)
    )
    data = pd.DataFrame(
        {"Open": quote["open"], "High": quote["high"], "Low": quote["low"], "Close": quote["close"]},
        index=dates,
    )
    return data.loc[~data.index.duplicated(keep="last")].dropna()


def make_dataset(data):
    close, open_ = data["Close"], data["Open"]
    log_return = np.log(close / close.shift(1))
    features = {}
    for lag in (1, 2, 3, 5, 10, 20):
        features[f"return_{lag}"] = np.log(close / close.shift(lag))
    for window in (5, 10, 20, 50, 100, 200):
        avg = close.rolling(window).mean()
        features[f"ma_gap_{window}"] = close / avg - 1
    for window in (5, 10, 20, 60):
        features[f"volatility_{window}"] = log_return.rolling(window).std()
    features["intraday_return"] = np.log(close / open_)
    features["overnight_gap"] = np.log(open_ / close.shift(1))
    features["range"] = np.log(data["High"] / data["Low"])
    x = pd.DataFrame(features, index=data.index).replace([np.inf, -np.inf], np.nan)

    # Predict next-session open-to-open direction from information known at today's close.
    future_return = open_.shift(-2) / open_.shift(-1) - 1
    y = (future_return > 0).astype(float).where(future_return.notna())
    return x, y, future_return


def fit_logistic(x, y, alpha=1.0, iterations=4000):
    mean = x.mean(axis=0)
    scale = x.std(axis=0).replace(0, 1)
    z = ((x - mean) / scale).to_numpy(dtype=float)
    target = y.to_numpy(dtype=float)
    design = np.column_stack((np.ones(len(z)), z))
    weights = np.zeros(design.shape[1])
    penalty = np.eye(len(weights))
    penalty[0, 0] = 0
    # Fixed conservative gradient descent; regularization penalizes feature weights.
    rate = 0.1
    for _ in range(iterations):
        logits = np.clip(design @ weights, -30, 30)
        probs = 1 / (1 + np.exp(-logits))
        gradient = design.T @ (probs - target) / len(target) + alpha * (penalty @ weights) / len(target)
        weights -= rate * gradient
    return mean, scale, weights


def predict(model, x):
    mean, scale, weights = model
    z = ((x - mean) / scale).to_numpy(dtype=float)
    logits = np.clip(np.column_stack((np.ones(len(z)), z)) @ weights, -30, 30)
    return 1 / (1 + np.exp(-logits))


def portfolio_return(position, returns):
    if len(position) != len(returns) or not len(position):
        raise ValueError("Position and return arrays must have the same nonzero length.")
    if not np.isin(position, (0, 1)).all() or not np.isfinite(returns).all() or (returns <= -1).any():
        raise ValueError("Invalid position or return values.")
    equity, previous = 1.0, 0
    for current, daily_return in zip(position, returns):
        if current and not previous:
            equity /= 1 + FEE
        elif previous and not current:
            equity *= 1 - FEE
        if current:
            equity *= 1 + daily_return
        previous = current
    if previous:
        equity *= 1 - FEE
    return (equity - 1) * 100


def score(y, future_return, probability, threshold=0.5):
    valid = y.notna() & future_return.notna()
    usable_probability = probability[valid]
    selected = usable_probability.notna()
    truth_all = y[valid].astype(int)
    truth = truth_all[selected].to_numpy()
    prob = usable_probability[selected].to_numpy()
    returns = future_return[valid].to_numpy()
    pred = prob >= threshold
    position = (selected & (usable_probability >= threshold)).to_numpy(dtype=int)
    model_return = portfolio_return(position, returns)
    hold_return = portfolio_return(np.ones(len(returns), dtype=int), returns)
    always_up_accuracy = (truth_all == 1).mean()
    return {
        "sessions": int(valid.sum()),
        "predicted_sessions": int(selected.sum()),
        "accuracy_percent": round(float(np.mean(pred == truth) * 100), 2) if len(truth) else None,
        "always_up_baseline_percent": round(float(always_up_accuracy * 100), 2),
        "prediction_coverage_percent": round(float(selected.sum() / valid.sum() * 100), 2),
        "long_or_cash_return_percent": round(model_return, 1),
        "buy_hold_return_percent": round(hold_return, 1),
        "long_or_cash_return_percent_unrounded": model_return,
        "buy_hold_return_percent_unrounded": hold_return,
        "confusion": {
            "true_up": int(np.sum(pred & (truth == 1))),
            "false_up": int(np.sum(pred & (truth == 0))),
            "missed_up": int(np.sum(~pred & (truth == 1))),
            "correct_down": int(np.sum(~pred & (truth == 0))),
        },
    }


def main():
    data = load()
    x, y, future = make_dataset(data)
    outcome_date = pd.Series(data.index, index=data.index).shift(-2).rename("outcome_date")
    rows = pd.concat([x, y.rename("up"), future.rename("future_return"), outcome_date], axis=1).dropna()
    test_start = pd.Timestamp("2023-01-01")
    validation_start = pd.Timestamp("2018-01-01")
    train = rows[(rows.index < test_start) & (rows["outcome_date"] < test_start)]
    test = rows[(rows.index >= test_start) & (rows["outcome_date"] <= pd.Timestamp("2026-11-05"))]

    # Tune regularization only within the historical training period, using a later validation block.
    fit = train[(train.index < validation_start) & (train["outcome_date"] < validation_start)]
    valid = train[train.index >= validation_start]
    candidates = []
    for alpha in (0.1, 1.0, 10.0, 100.0):
        model = fit_logistic(fit[x.columns], fit["up"], alpha=alpha)
        p = pd.Series(predict(model, valid[x.columns]), index=valid.index)
        result = score(valid["up"], valid["future_return"], p)
        candidates.append((result["accuracy_percent"], alpha))
    chosen_alpha = max(candidates)[1]

    # Refit on all pre-2023 data; no 2023+ labels are seen during model selection or fitting.
    model = fit_logistic(train[x.columns], train["up"], alpha=chosen_alpha)
    p = pd.Series(predict(model, test[x.columns]), index=test.index)
    final = score(test["up"], test["future_return"], p)
    high_conf = score(test["up"], test["future_return"], p.where((p >= 0.60) | (p <= 0.40)))
    summary = {
        "target": "Next-session open-to-open direction, predicted using data available at prior close.",
        "data": f"Nifty 50, {data.index.min().date()} through {data.index.max().date()}",
        "training_period": f"{train.index.min().date()} through {train.index.max().date()}",
        "training_last_label_date": str(train["outcome_date"].max().date()),
        "validation_period": f"{valid.index.min().date()} through {valid.index.max().date()}",
        "test_period": f"{test.index.min().date()} through {test.index.max().date()}",
        "regularization_selected_on_validation": chosen_alpha,
        "test": final,
        "high_confidence_only_probability_60_40": high_conf,
        "important": (
            "Historical simulation only; Yahoo history has session-calendar discrepancies. "
            "The 2023-2026 period has previously been inspected; see the official-data multi-index test."
        ),
    }
    (ROOT / "ml_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
