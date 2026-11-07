"""Apply one pre-2023 Nifty-trained direction model to 25 Indian indexes."""

import csv
import hashlib
import io
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
OUTPUT = ROOT / "all-index-ml"
sys.path.insert(0, str(PROJECT))

from compare_all_index_month import UNIVERSE
from collect_all_index_history import verify_report
from ml_test import fit_logistic, make_dataset, predict, score


TEST_START = pd.Timestamp("2023-01-01")
VALIDATION_START = pd.Timestamp("2021-01-01")
END = pd.Timestamp("2026-11-05")
ALPHA_CANDIDATES = (0.1, 1.0, 10.0, 100.0)
MIN_TRAIN_SAMPLES = 300


def canonical(name):
    return " ".join(name.casefold().split())


def clean_history(raw, dates):
    if raw.index.duplicated().any():
        raise ValueError("Duplicate index dates.")
    if not raw.index.isin(dates).all():
        raise ValueError("Unexpected index dates.")
    indexed = raw.reindex(dates[dates >= raw.index.min()])
    indexed = indexed[["Open", "High", "Low", "Close"]].apply(pd.to_numeric, errors="coerce")
    finite = pd.Series(np.isfinite(indexed.to_numpy(dtype=float)).all(axis=1), index=indexed.index)
    positive = (indexed > 0).all(axis=1)
    bounds = (indexed["High"] >= indexed[["Open", "Close"]].max(axis=1)) & (
        indexed["Low"] <= indexed[["Open", "Close"]].min(axis=1)
    )
    invalid = ~(finite & positive & bounds)
    bad_positions = np.flatnonzero(invalid.to_numpy())
    start = int(bad_positions[-1] + 1) if len(bad_positions) else 0
    clean = indexed.iloc[start:]
    if clean.empty:
        raise ValueError("No complete OHLC history after the last missing or invalid session.")
    return clean, {
        "unusable_sessions": int(invalid.sum()),
        "discarded_earlier_sessions": start,
        "last_unusable_date": str(indexed.index[bad_positions[-1]].date()) if len(bad_positions) else "",
    }


def load_official_history():
    manifest = json.loads((OUTPUT / "source_manifest.json").read_text(encoding="utf-8"))
    if manifest["failures"] or manifest["requested_sessions"] != manifest["completed_sessions"]:
        raise ValueError("The official history is incomplete; fix collection failures before analysis.")
    sources = manifest["sources"]
    dates = pd.DatetimeIndex(pd.to_datetime([entry["date"] for entry in sources]))
    if not dates.is_unique or not dates.is_monotonic_increasing or dates.max() != END:
        raise ValueError("NSE source dates are duplicated, unsorted, or missing the end date.")

    labels = {canonical(name): label for label, name in UNIVERSE if name != "SENSEX"}
    records = {label: [] for label, _ in UNIVERSE}
    for entry in sources:
        content = (PROJECT / entry["path"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError(f"NSE source checksum changed: {entry['path']}")
        verify_report(content, entry["date"])
        for row in csv.DictReader(io.StringIO(content.decode("utf-8-sig"))):
            label = labels.get(canonical(row["Index Name"]))
            if label is not None:
                records[label].append(
                    {
                        "Date": entry["date"],
                        "Open": row["Open Index Value"],
                        "High": row["High Index Value"],
                        "Low": row["Low Index Value"],
                        "Close": row["Closing Index Value"],
                    }
                )

    sensex_path = PROJECT / manifest["sensex_path"]
    content = sensex_path.read_bytes()
    if hashlib.sha256(content).hexdigest() != manifest["sensex_sha256"]:
        raise ValueError("Sensex history checksum changed.")
    sensex = pd.read_csv(io.BytesIO(content))
    sensex["Date"] = pd.to_datetime(sensex["Date"], format="%d-%B-%Y")
    records["SENSEX"] = sensex.to_dict("records")

    valid, excluded, coverage = {}, {}, []
    for label, _ in UNIVERSE:
        raw = pd.DataFrame(records[label])
        reason = None
        details = {"unusable_sessions": 0, "discarded_earlier_sessions": 0, "last_unusable_date": ""}
        first_raw_date = ""
        if raw.empty:
            reason = "No official index history found."
        else:
            raw["Date"] = pd.to_datetime(raw["Date"])
            raw = raw.set_index("Date").sort_index()
            first_raw_date = str(raw.index.min().date())
            try:
                raw, details = clean_history(raw, dates)
            except ValueError as error:
                reason = str(error)
        coverage.append(
            {
                "index": label,
                "status": "excluded" if reason else "available",
                "reason": reason or "",
                "first_raw_date": first_raw_date,
                "rows": len(raw),
                "first_date": "" if raw.empty else str(raw.index.min().date()) if isinstance(raw.index, pd.DatetimeIndex) else "",
                "last_date": "" if raw.empty else str(raw.index.max().date()) if isinstance(raw.index, pd.DatetimeIndex) else "",
                **details,
            }
        )
        if reason:
            excluded[label] = reason
        else:
            valid[label] = raw
    return valid, excluded, coverage, manifest


def samples(prices):
    features, up, future_return = make_dataset(prices)
    outcome_date = pd.Series(prices.index, index=prices.index).shift(-2)
    entry_date = pd.Series(prices.index, index=prices.index).shift(-1)
    rows = pd.concat(
        [
            features,
            up.rename("up"),
            future_return.rename("future_return"),
            entry_date.rename("entry_date"),
            outcome_date.rename("outcome_date"),
        ],
        axis=1,
    ).dropna()
    return features.columns, rows


def temporal_splits(rows):
    training = rows[(rows.index < TEST_START) & (rows["outcome_date"] < TEST_START)]
    fit = training[(training.index < VALIDATION_START) & (training["outcome_date"] < VALIDATION_START)]
    validation = training[training.index >= VALIDATION_START]
    return training, fit, validation


def fit_on_pre_test_nifty(prices):
    columns, rows = samples(prices)
    # A training label is allowed only if its full future interval ended before the test period.
    training, fit, validation = temporal_splits(rows)
    if len(training) < MIN_TRAIN_SAMPLES:
        raise ValueError(f"Only {len(training)} fully observed pre-test training samples.")
    if len(fit) < 200 or len(validation) < 200:
        raise ValueError("Insufficient independent fitting or validation data.")
    candidates = []
    for alpha in ALPHA_CANDIDATES:
        candidate = fit_logistic(fit[columns], fit["up"], alpha=alpha)
        direction = predict(candidate, validation[columns]) >= 0.5
        accuracy = float((direction == validation["up"].to_numpy()).mean())
        candidates.append((accuracy, alpha))
    chosen_accuracy, chosen_alpha = max(candidates)
    model = fit_logistic(training[columns], training["up"], alpha=chosen_alpha)
    selection = {
        "alpha": chosen_alpha,
        "validation_accuracy_percent": chosen_accuracy * 100,
        "fit_last_label_date": str(fit["outcome_date"].max().date()),
        "validation_first_signal": str(validation.index.min().date()),
        "validation_last_label_date": str(validation["outcome_date"].max().date()),
        "validation_candidates": [{"alpha": alpha, "accuracy_percent": acc * 100} for acc, alpha in candidates],
    }
    return model, columns, training, selection


def evaluate_index(label, prices, model, columns):
    actual_columns, rows = samples(prices)
    if not actual_columns.equals(columns):
        raise ValueError(f"{label}: model feature columns differ.")
    test = rows[(rows.index >= TEST_START) & (rows["outcome_date"] <= END)].copy()
    if test.empty:
        raise ValueError(f"{label}: no test sessions after feature warmup.")
    probability = pd.Series(predict(model, test[columns]), index=test.index, name="probability_up")
    result = score(test["up"], test["future_return"], probability)
    selective = score(
        test["up"], test["future_return"], probability.where((probability >= 0.60) | (probability <= 0.40))
    )
    direction = (probability >= 0.5).astype(int)
    true_up = test["up"].astype(int)
    table = pd.DataFrame(
        {
            "index": label,
            "signal_date": test.index.strftime("%Y-%m-%d"),
            "entry_date": test["entry_date"].dt.strftime("%Y-%m-%d").to_numpy(),
            "outcome_date": test["outcome_date"].dt.strftime("%Y-%m-%d").to_numpy(),
            "probability_up": probability.to_numpy(),
            "predicted_up": direction.to_numpy(),
            "actual_up": true_up.to_numpy(),
            "forward_open_to_open_return": test["future_return"].to_numpy(),
        }
    )
    row = {
        "index": label,
        "test_first_signal": str(test.index.min().date()),
        "test_last_signal": str(test.index.max().date()),
        "test_samples": len(test),
        "accuracy_percent": float((direction == true_up).mean() * 100),
        "always_up_accuracy_percent": float(true_up.mean() * 100),
        "accuracy_excess_points": float(((direction == true_up).mean() - true_up.mean()) * 100),
        "model_return_percent": result["long_or_cash_return_percent_unrounded"],
        "buy_hold_return_percent": result["buy_hold_return_percent_unrounded"],
        "predicted_up_percent": float(direction.mean() * 100),
        "confident_predictions": selective["predicted_sessions"],
        "confident_accuracy_percent": selective["accuracy_percent"],
    }
    return row, table


def main():
    histories, excluded, coverage, manifest = load_official_history()
    if "NIFTY 50" not in histories:
        raise ValueError(f"Nifty 50 training data unavailable: {excluded.get('NIFTY 50')}")
    model, columns, training, selection = fit_on_pre_test_nifty(histories["NIFTY 50"])
    results, predictions = [], []
    for label, _ in UNIVERSE:
        if label not in histories:
            continue
        try:
            result, output = evaluate_index(label, histories[label], model, columns)
        except ValueError as error:
            excluded[label] = str(error)
            for record in coverage:
                if record["index"] == label:
                    record["status"] = "excluded"
                    record["reason"] = str(error)
            print(f"EXCLUDED {label}: {error}", flush=True)
            continue
        results.append(result)
        predictions.append(output)
        print(
            f"{label}: {result['accuracy_percent']:.2f}% accuracy vs "
            f"{result['always_up_accuracy_percent']:.2f}% always-up; n={result['test_samples']}",
            flush=True,
        )

    if not results:
        raise ValueError("No index had an evaluable test period.")
    result_table = pd.DataFrame(results)
    result_table.round(4).to_csv(OUTPUT / "index_results.csv", index=False)
    pd.DataFrame(coverage).to_csv(OUTPUT / "coverage.csv", index=False)
    pd.concat(predictions, ignore_index=True).to_csv(OUTPUT / "daily_predictions.csv", index=False)
    summary = {
        "scope": "The 25 previously explored Indian indexes, not all NSE/BSE indexes.",
        "target": "From signal-day close, predict whether the next-session-open to following-session-open return is positive.",
        "source": "Official NSE daily price-index OHLC and official BSE Sensex OHLC.",
        "session_calendar": "BSE Sensex dates, each checked against an NSE daily report.",
        "nse_reports": manifest["completed_sessions"],
        "model": "One regularized logistic model trained only on Nifty 50, then applied without retraining to each index.",
        "model_selection": selection,
        "training_first_signal": str(training.index.min().date()),
        "training_last_signal": str(training.index.max().date()),
        "training_last_label_date": str(training["outcome_date"].max().date()),
        "training_samples": len(training),
        "test_signal_start": str(TEST_START.date()),
        "test_last_label_date": str(END.date()),
        "requested": len(UNIVERSE),
        "tested": len(result_table),
        "excluded": excluded,
        "median_model_accuracy_percent": float(result_table["accuracy_percent"].median()),
        "median_always_up_accuracy_percent": float(result_table["always_up_accuracy_percent"].median()),
        "beat_always_up_count": int((result_table["accuracy_excess_points"] > 1e-10).sum()),
        "tied_always_up_count": int((result_table["accuracy_excess_points"].abs() <= 1e-10).sum()),
        "below_always_up_count": int((result_table["accuracy_excess_points"] < -1e-10).sum()),
        "beat_buy_hold_count": int((result_table["model_return_percent"] > result_table["buy_hold_return_percent"]).sum()),
        "limitations": [
            "These indexes overlap and are not independent samples.",
            "The 2023-2026 window was already inspected for Nifty 50 in earlier experiments; this is not a fresh research holdout.",
            "Indexes are not directly tradable. Returns are illustrative and omit taxes, slippage, dividends and tracking differences.",
            "Missing or invalid early OHLC sessions are discarded; each index uses only its final contiguous, complete history.",
            "Probabilities are not calibrated and no accuracy or future profit is guaranteed.",
        ],
    }
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\n" + json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
