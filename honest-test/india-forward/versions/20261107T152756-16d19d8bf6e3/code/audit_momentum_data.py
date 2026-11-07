"""Audit frozen Yahoo prices against split events; retain explicit unresolved jumps."""

import argparse
import csv
import gzip
import json
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from us_market_scan import CACHE_ROOT, EXCHANGE_TZ, SCAN_ROOT, _decode_bars, _load_cache


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "momentum-portfolio"
AUDIT_CACHE = CACHE_ROOT / "corporate-action-audit"


def adjust_verified_splits(frame, events):
    """Correct only a split-date jump matching an unadjusted split price ratio."""
    frame = frame.copy()
    corrections = []
    for event in sorted(events.values(), key=lambda item: item["date"]):
        date = pd.Timestamp(event["date"], unit="s", tz="UTC").tz_convert(EXCHANGE_TZ).normalize().tz_localize(None)
        if date not in frame.index:
            continue
        position = frame.index.get_loc(date)
        if position == 0:
            continue
        numerator, denominator = float(event["numerator"]), float(event["denominator"])
        expected = denominator / numerator
        observed = float(frame["Open"].iloc[position] / frame["Close"].iloc[position - 1])
        # A ratio near one is already adjusted. Avoid guessing at ordinary market gaps.
        if expected >= 2 and 0.7 <= observed / expected <= 1.3:
            frame.loc[frame.index < date, ["Open", "Close"]] *= expected
            frame.loc[frame.index < date, "Volume"] /= expected
            corrections.append({"date": str(date.date()), "price_factor": expected, "observed_open_ratio": observed})
        elif expected <= 0.5 and 0.7 <= observed / expected <= 1.3:
            frame.loc[frame.index < date, ["Open", "Close"]] *= expected
            frame.loc[frame.index < date, "Volume"] /= expected
            corrections.append({"date": str(date.date()), "price_factor": expected, "observed_open_ratio": observed})
    return frame, corrections


def audit_fetch(symbol):
    path = AUDIT_CACHE / f"{urllib.parse.quote(symbol, safe='')}.json.gz"
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file), None
    last_error = None
    for attempt in range(3):
        try:
            url = (
                "https://query1.finance.yahoo.com/v8/finance/chart/"
                f"{urllib.parse.quote(symbol.replace('.', '-'), safe='')}?range=5y&interval=1d&events=div%2Csplits"
            )
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.load(response)
            result = payload["chart"]["result"][0]
            AUDIT_CACHE.mkdir(parents=True, exist_ok=True)
            with gzip.open(path, "wt", encoding="utf-8") as file:
                json.dump(result, file)
            return result, None
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            last_error = str(error)
            time.sleep(2 ** attempt)
    return None, last_error


def provider_price_check(symbol, result, cached):
    quote = result["indicators"]["quote"][0]
    dates = (
        pd.to_datetime(result["timestamp"], unit="s", utc=True)
        .tz_convert(EXCHANGE_TZ).normalize().tz_localize(None)
    )
    current_close = pd.Series(quote["close"], index=dates)
    common = cached.index.intersection(current_close.index)
    revisions = (current_close.loc[common] / cached.loc[common, "Close"] - 1).abs()
    diagnostics = {
        "common_completed_bars": len(common),
        "max_relative_historical_close_revision": float(revisions.max()) if len(common) else None,
    }
    if symbol == "SPY":
        adjusted = result["indicators"].get("adjclose", [{}])[0].get("adjclose")
        if adjusted:
            prices = pd.DataFrame(
                {"open": quote["open"], "close": quote["close"], "adjusted_close": adjusted}, index=dates
            )
            start, end = pd.Timestamp("2022-12-01"), pd.Timestamp("2026-11-05")
            if start in prices.index and end in prices.index:
                entry, last = prices.loc[start], prices.loc[end]
                diagnostics["price_return_with_entry_fee_percent"] = (
                    last["close"] / (entry["open"] * 1.0005) - 1
                ) * 100
                diagnostics["dividend_adjusted_proxy_return_percent"] = (
                    last["adjusted_close"]
                    / (entry["open"] * entry["adjusted_close"] / entry["close"] * 1.0005) - 1
                ) * 100
                diagnostics["proxy_note"] = "Yahoo adjusted-close ratio applied to entry open; sensitivity only, not audited total-return cash accounting."
    return diagnostics


def run_audit():
    start = time.monotonic()
    scan = max(SCAN_ROOT.glob("ranked_stocks_*.csv"), key=lambda path: path.stat().st_mtime)
    with scan.open(newline="", encoding="utf-8") as file:
        symbols = [row["symbol"] for row in csv.DictReader(file)]
    suspects = set(["SPY", "NVDA", "WMT", "GE", "AAPL", "AMTD"])
    jumps = []
    for symbol in symbols:
        cache = _load_cache(symbol)
        if cache is None:
            continue
        frame = _decode_bars(cache)
        # Preserve the original frozen evaluation endpoint. Intraday cached bars are not closes.
        frame = frame.loc[frame.index <= pd.Timestamp("2026-11-05")]
        returns = frame.Close.pct_change(fill_method=None)
        flags = returns.gt(0.5) | returns.lt(-0.6)
        if flags.any():
            suspects.add(symbol)
            for date, value in returns.loc[flags].items():
                jumps.append({"symbol": symbol, "date": str(date.date()), "close_return": float(value)})
    print(f"Auditing {len(suspects):,} flagged/control symbols with four workers.", flush=True)
    corrections, failures, unresolved = {}, [], []
    controls = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i, (symbol, (result, error)) in enumerate(
            zip(sorted(suspects), pool.map(audit_fetch, sorted(suspects))), start=1
        ):
            if error:
                failures.append({"symbol": symbol, "error": error})
                continue
            cache = _load_cache(symbol)
            if cache is None:
                continue
            frame = _decode_bars(cache).loc[:pd.Timestamp("2026-11-05")]
            adjusted, changes = adjust_verified_splits(frame, result.get("events", {}).get("splits", {}))
            if changes:
                corrections[symbol] = changes
            residual = adjusted.Close.pct_change(fill_method=None)
            flags = residual.gt(0.5) | residual.lt(-0.6)
            for date, value in residual.loc[flags].items():
                unresolved.append({"symbol": symbol, "date": str(date.date()), "close_return": float(value)})
            if symbol in ("SPY", "NVDA", "WMT", "GE", "AMTD", "AAPL"):
                controls[symbol] = {
                    "splits": result.get("events", {}).get("splits", {}),
                    "corrections": changes,
                    "residual_jump_count": int(flags.sum()),
                    **provider_price_check(symbol, result, frame),
                }
            if i % 100 == 0:
                print(f"Audit progress {i:,}/{len(suspects):,}", flush=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for name, rows, fields in (
        ("raw_price_jumps.csv", jumps, ["symbol", "date", "close_return"]),
        ("unresolved_price_jumps.csv", unresolved, ["symbol", "date", "close_return"]),
        ("audit_fetch_failures.csv", failures, ["symbol", "error"]),
    ):
        with (OUTPUT / name).open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "frozen_evaluation_end": "2026-11-05",
        "symbols_checked": len(symbols),
        "symbols_fetched_for_events": len(suspects),
        "raw_jump_count": len(jumps),
        "raw_jump_symbols": len({row["symbol"] for row in jumps}),
        "split_corrections": corrections,
        "corrected_symbol_count": len(corrections),
        "unresolved_jump_count": len(unresolved),
        "unresolved_jump_symbols": len({row["symbol"] for row in unresolved}),
        "fetch_failure_count": len(failures),
        "controls": controls,
        "policy": (
            "Only a dated provider split event and matching cached open/previous-close ratio "
            "authorize correction. Apply the split ratio to earlier Open/Close and inverse "
            "ratio to Volume, preserving dollar volume. Do not apply adjclose dividend factors "
            "or a second adjustment to already split-adjusted prices. Unresolved jumps are "
            "reported, not guessed, removed, or claimed to be legitimate. Original cache preserved."
        ),
        "limitations": (
            "Same-provider checks are not independent exchange verification. This audit detects "
            "large discontinuities, not every bad candle; residual jumps invalidate strong "
            "performance claims. Historical absolute-price eligibility is on today's adjusted "
            "share basis, not reconstructed point-in-time share prices. Dividends/spinoffs are "
            "not a verified total-return series; survivor bias remains."
        ),
        "runtime_seconds": round(time.monotonic() - start, 2),
    }
    (OUTPUT / "data_audit.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key not in ("split_corrections", "controls")}, indent=2))
    return report


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    run_audit()
