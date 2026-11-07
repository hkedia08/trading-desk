"""Scan U.S.-listed common stocks for paper-only 200-session trend breadth."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sys
import threading
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from paper_signals import completed_session_prices


ROOT = Path(__file__).resolve().parent
SCAN_ROOT = ROOT / "us-market-scan"
CACHE_ROOT = ROOT / ".us-market-scan-cache"
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt"
USER_AGENT = "paper-trading-research/1.0 (daily common-stock breadth scan)"
EXCHANGE_TZ = "America/New_York"
US_CLOSE = time(16, 0)
MIN_PRICE = 5.0
MIN_AVG_DOLLAR_VOLUME = 1_000_000.0
FEE_RATE = 0.0005
HISTORY_RANGE = "5y"
DEFAULT_WORKERS = 4
BATCH_SIZE = 100
REQUEST_TIMEOUT = 20
MAX_ATTEMPTS = 5

EXCLUDED_SECURITY_NAME = re.compile(
    r"\b(?:warrants?|rights?|units?|preferred|preference|notes?|debentures?|"
    r"bonds?|ETNs?|ETCs?|Pfd|Perp|funds?|trusts?|subscription receipts?|"
    r"when[- ]issued|depositary receipts?)\b",
    re.IGNORECASE,
)
EXCLUDED_TICKER = re.compile(r"[$]")

RANKED_FIELDS = [
    "rank",
    "symbol",
    "name",
    "exchange",
    "sector",
    "session_date",
    "close",
    "sma_50",
    "sma_200",
    "distance_from_sma200_percent",
    "average_dollar_volume_20d",
    "price_pass",
    "liquidity_pass",
    "signal",
    "risk_note",
]
FAILURE_FIELDS = ["symbol", "name", "exchange", "error"]

_PRINT_LOCK = threading.Lock()


def _download_text(url, timeout=30):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/plain, */*",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8-sig")


def _read_pipe_table(text):
    rows = []
    for row in csv.DictReader(io.StringIO(text), delimiter="|"):
        if not row:
            continue
        if any((value or "").startswith("File Creation Time:") for value in row.values()):
            continue
        rows.append({key: (value or "").strip() for key, value in row.items()})
    return rows


def build_universe(nasdaq_text, other_text):
    """Return unique Nasdaq, NYSE, and NYSE American common-share candidates."""
    nasdaq_rows = _read_pipe_table(nasdaq_text)
    other_rows = _read_pipe_table(other_text)

    exchange_rows = {"Nasdaq": 0, "NYSE": 0, "NYSE American": 0}
    exchange_candidates = []
    for row in nasdaq_rows:
        symbol = row.get("Symbol", "")
        if not symbol:
            continue
        exchange_rows["Nasdaq"] += 1
        exchange_candidates.append(
            {
                "symbol": symbol,
                "name": row.get("Security Name", ""),
                "exchange": "Nasdaq",
                "test_issue": row.get("Test Issue", ""),
                "etf": row.get("ETF", ""),
                "nextshares": row.get("NextShares", ""),
            }
        )

    for row in other_rows:
        symbol = row.get("ACT Symbol", "")
        exchange_code = row.get("Exchange", "")
        exchange = {"N": "NYSE", "A": "NYSE American"}.get(exchange_code)
        if not symbol or not exchange:
            continue
        exchange_rows[exchange] += 1
        exchange_candidates.append(
            {
                "symbol": symbol,
                "name": row.get("Security Name", ""),
                "exchange": exchange,
                "test_issue": row.get("Test Issue", ""),
                "etf": row.get("ETF", ""),
                "nextshares": "",
            }
        )

    screened = []
    excluded_test = excluded_fund = excluded_type = excluded_ticker = 0
    for item in exchange_candidates:
        if item["test_issue"] != "N":
            excluded_test += 1
            continue
        if item["etf"] != "N" or item["nextshares"] not in ("", "N"):
            excluded_fund += 1
            continue
        if EXCLUDED_TICKER.search(item["symbol"]):
            excluded_ticker += 1
            continue
        if EXCLUDED_SECURITY_NAME.search(item["name"]):
            excluded_type += 1
            continue
        screened.append(item)

    unique = {}
    duplicates = 0
    for item in screened:
        key = item["symbol"].upper()
        if key in unique:
            duplicates += 1
            continue
        unique[key] = item

    counts = {
        "nasdaq_listed_rows": exchange_rows["Nasdaq"],
        "nyse_listed_rows": exchange_rows["NYSE"],
        "nyse_american_listed_rows": exchange_rows["NYSE American"],
        "exchange_listed_rows": len(exchange_candidates),
        "test_issues_excluded": excluded_test,
        "etfs_and_nextshares_excluded": excluded_fund,
        "non_common_symbol_formats_excluded": excluded_ticker,
        "non_common_security_names_excluded": excluded_type,
        "duplicate_symbols_excluded": duplicates,
        "common_stock_candidates": len(unique),
    }
    return list(unique.values()), counts


def _yahoo_symbol(symbol):
    return symbol.replace(".", "-")


def _cache_path(symbol):
    digest = hashlib.sha256(symbol.upper().encode("utf-8")).hexdigest()
    return CACHE_ROOT / f"{digest}.json.gz"


def _decode_bars(cache):
    frame = pd.DataFrame(
        cache["bars"], columns=["timestamp", "Open", "Close", "Volume"]
    )
    frame = frame.dropna(subset=["timestamp", "Open", "Close", "Volume"])
    dates = (
        pd.to_datetime(frame["timestamp"].astype("int64"), unit="s", utc=True)
        .dt.tz_convert(ZoneInfo(EXCHANGE_TZ))
        .dt.date
    )
    frame.index = pd.DatetimeIndex(dates, name="Date")
    frame = frame.drop(columns=["timestamp"]).sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    for column in ("Open", "Close", "Volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.dropna(subset=["Open", "Close", "Volume"])


def _cache_usable(cache, now, refresh):
    if refresh:
        return False
    try:
        fetched_at = datetime.fromisoformat(cache["fetched_at_utc"])
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        fetched_local = fetched_at.astimezone(ZoneInfo(EXCHANGE_TZ))
        local_now = now.astimezone(ZoneInfo(EXCHANGE_TZ))
        cache_age = local_now - fetched_local
        max_age = pd.Timedelta(hours=72 if local_now.weekday() >= 5 else 36)
        if cache_age < pd.Timedelta(0) or cache_age > max_age:
            return False
        bars = _decode_bars(cache)
        if bars.empty or len(bars) < 1_000:
            return False
    except (ValueError, KeyError, TypeError, OverflowError):
        return False

    # Before today's close, yesterday's completed bars are enough. After the
    # close, refresh until this symbol has a same-day, post-close cached fetch.
    if local_now.weekday() < 5 and local_now.time() >= US_CLOSE:
        return (
            fetched_local.date() == local_now.date()
            and fetched_local.time() >= US_CLOSE
            and bars.index[-1].date() == local_now.date()
        )
    return bars.index[-1].date() <= local_now.date()


def _load_cache(symbol):
    path = _cache_path(symbol)
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, EOFError, json.JSONDecodeError):
        return None


def _save_cache(symbol, cache):
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    path = _cache_path(symbol)
    temp_path = path.with_suffix(f".{threading.get_ident()}.tmp")
    try:
        with gzip.open(temp_path, "wt", encoding="utf-8") as file:
            json.dump(cache, file, separators=(",", ":"), allow_nan=False)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _fetch_yahoo(symbol):
    query_symbol = urllib.parse.quote(_yahoo_symbol(symbol), safe="")
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{query_symbol}?range={HISTORY_RANGE}&interval=1d"
    )
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        payload = json.load(response)

    chart = payload.get("chart", {})
    if chart.get("error"):
        raise ValueError(f"Yahoo Finance error: {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise ValueError("Yahoo Finance returned no chart data.")
    result = results[0]
    timestamps = result.get("timestamp") or []
    quote_rows = result.get("indicators", {}).get("quote") or []
    if not timestamps or not quote_rows:
        raise ValueError("Yahoo Finance returned no daily OHLCV bars.")
    quote = quote_rows[0]
    open_values = quote.get("open") or []
    close_values = quote.get("close") or []
    volume_values = quote.get("volume") or []
    if not (
        len(timestamps) == len(open_values) == len(close_values) == len(volume_values)
    ):
        raise ValueError("Yahoo Finance returned mismatched OHLCV series.")

    bars = []
    for stamp, open_price, close_price, volume in zip(
        timestamps, open_values, close_values, volume_values
    ):
        if None in (open_price, close_price, volume):
            continue
        if open_price <= 0 or close_price <= 0 or volume < 0:
            continue
        bars.append([int(stamp), float(open_price), float(close_price), float(volume)])
    if not bars:
        raise ValueError("Yahoo Finance returned no valid OHLCV bars.")
    return {
        "symbol": symbol,
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "bars": bars,
    }


def _fetch_with_retries(symbol):
    last_error = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            return _fetch_yahoo(symbol), None
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code not in (408, 425, 429, 500, 502, 503, 504):
                break
            retry_after = error.headers.get("Retry-After")
            try:
                delay = min(float(retry_after), 60) if retry_after else min(2**attempt, 30)
            except (TypeError, ValueError):
                delay = min(2**attempt, 30)
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as error:
            last_error = error
            delay = min(2**attempt, 30)
        if attempt + 1 < MAX_ATTEMPTS:
            time_module.sleep(delay)
    return None, f"{type(last_error).__name__}: {last_error}"


def _prepare_symbol(item, now, refresh):
    cached = _load_cache(item["symbol"])
    if cached and _cache_usable(cached, now, refresh):
        prices = _decode_bars(cached)
        prices = completed_session_prices(prices, EXCHANGE_TZ, US_CLOSE, now)
        if not prices.empty:
            return item, prices, None, "cache"
    cache, error = _fetch_with_retries(item["symbol"])
    if error:
        return item, None, error, "network"
    try:
        _save_cache(item["symbol"], cache)
        prices = _decode_bars(cache)
        prices = completed_session_prices(prices, EXCHANGE_TZ, US_CLOSE, now)
        if prices.empty:
            return item, None, "No completed session bars after close-time filtering.", "network"
        return item, prices, None, "network"
    except (OSError, ValueError, KeyError, TypeError) as error:
        return item, None, f"{type(error).__name__}: {error}", "network"


def _scan_symbol(item, prices):
    if prices.empty:
        raise ValueError("No completed session prices.")
    close = prices["Close"].astype(float)
    volume = prices["Volume"].astype(float)
    price = float(close.iloc[-1])
    price_pass = price >= MIN_PRICE
    avg_dollar_volume = (
        float((close * volume).tail(20).mean()) if len(prices) >= 20 else ""
    )
    liquidity_pass = (
        avg_dollar_volume != ""
        and avg_dollar_volume >= MIN_AVG_DOLLAR_VOLUME
    )
    signal_table = build_scan_signal_table(prices)
    sma_50 = signal_table["sma_50"].iloc[-1]
    sma_200 = signal_table["sma_200"].iloc[-1]
    if pd.isna(sma_200):
        return {
            "rank": "",
            "symbol": item["symbol"],
            "name": item["name"],
            "exchange": item["exchange"],
            "sector": "",
            "session_date": prices.index[-1].strftime("%Y-%m-%d"),
            "close": price,
            "sma_50": float(sma_50) if not pd.isna(sma_50) else "",
            "sma_200": "",
            "distance_from_sma200_percent": "",
            "average_dollar_volume_20d": avg_dollar_volume,
            "price_pass": price_pass,
            "liquidity_pass": bool(liquidity_pass),
            "signal": "INSUFFICIENT_HISTORY",
            "risk_note": "Fewer than 200 completed closes; no signal.",
        }

    signal = "BUY" if bool(signal_table["target"].iloc[-1]) else "CASH"
    distance = (price / sma_200 - 1) * 100
    return {
        "rank": "",
        "symbol": item["symbol"],
        "name": item["name"],
        "exchange": item["exchange"],
        "sector": "",
        "session_date": prices.index[-1].strftime("%Y-%m-%d"),
        "close": price,
        "sma_50": float(sma_50),
        "sma_200": float(sma_200),
        "distance_from_sma200_percent": float(distance),
        "average_dollar_volume_20d": float(avg_dollar_volume),
        "price_pass": bool(price_pass),
        "liquidity_pass": bool(liquidity_pass),
        "signal": signal,
        "risk_note": "Rule has no proven edge; scan ranking is not a buy recommendation.",
    }


def build_scan_signal_table(prices):
    """Build close-only scan signals; same-row opens/volumes cannot affect them."""
    if prices.empty or not prices.index.is_monotonic_increasing:
        raise ValueError("Prices must be nonempty and sorted by session date.")
    if prices.index.has_duplicates:
        raise ValueError("Prices must have unique session dates.")
    close = prices["Close"].astype(float)
    table = pd.DataFrame(index=prices.index)
    table["sma_50"] = close.rolling(50, min_periods=50).mean()
    table["sma_200"] = close.rolling(200, min_periods=200).mean()
    table["target"] = (close > table["sma_200"]).where(table["sma_200"].notna())
    return table


def _write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        with temp_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _fmt(value):
    return "" if value == "" else f"{value:.6f}"


def _rank_rows(rows):
    ordered = sorted(
        rows,
        key=lambda row: (
            row["distance_from_sma200_percent"] == "",
            -row["distance_from_sma200_percent"]
            if row["distance_from_sma200_percent"] != ""
            else 0,
            row["symbol"],
        ),
    )
    output = []
    for rank, row in enumerate(ordered, start=1):
        formatted = dict(row)
        formatted["rank"] = rank
        for field in (
            "close",
            "sma_50",
            "sma_200",
            "distance_from_sma200_percent",
            "average_dollar_volume_20d",
        ):
            formatted[field] = _fmt(formatted[field])
        output.append(formatted)
    return output


def _write_summary(path, summary):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(".json.tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as file:
            json.dump(summary, file, indent=2, sort_keys=True)
            file.write("\n")
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def scan_universe(universe, now=None, workers=DEFAULT_WORKERS, refresh=False, limit=None):
    """Fetch/cache history, rank every returned candidate, and report failures."""
    if workers < 1:
        raise ValueError("workers must be at least one.")
    started = time_module.monotonic()
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(ZoneInfo(EXCHANGE_TZ))
    items = universe[:limit] if limit is not None else universe
    rows = []
    failures = []
    cache_hits = requests = 0

    SCAN_ROOT.mkdir(parents=True, exist_ok=True)
    print(
        f"Scanning {len(items):,} common-stock candidates with {workers} workers; "
        "completed daily bars only."
    )
    for start in range(0, len(items), BATCH_SIZE):
        batch = items[start : start + BATCH_SIZE]
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_prepare_symbol, item, now, refresh): item
                for item in batch
            }
            results = []
            for future in as_completed(futures):
                try:
                    item, prices, error, source = future.result()
                except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
                    item = futures[future]
                    failures.append(
                        {
                            "symbol": item["symbol"],
                            "name": item["name"],
                            "exchange": item["exchange"],
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )
                    continue
                if source == "cache":
                    cache_hits += 1
                else:
                    requests += 1
                if error:
                    failures.append(
                        {
                            "symbol": item["symbol"],
                            "name": item["name"],
                            "exchange": item["exchange"],
                            "error": error,
                        }
                    )
                    continue
                try:
                    row = _scan_symbol(item, prices)
                    row["_history_source"] = source
                    results.append(row)
                except (ValueError, KeyError, TypeError, IndexError) as error:
                    failures.append(
                        {
                            "symbol": item["symbol"],
                            "name": item["name"],
                            "exchange": item["exchange"],
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )
        rows.extend(results)
        with _PRINT_LOCK:
            print(
                f"Progress: {min(start + len(batch), len(items)):,}/{len(items):,} "
                f"symbols; {len(rows):,} scanned, {len(failures):,} failures."
            )
        # A small pause between batches avoids an unbroken request stream.
        if start + BATCH_SIZE < len(items):
            time_module.sleep(0.5)

    ranked = _rank_rows(rows)
    successful = [row for row in rows if row["signal"] != "INSUFFICIENT_HISTORY"]
    eligible = [
        row
        for row in successful
        if row["price_pass"] and row["liquidity_pass"]
    ]
    above = sum(row["signal"] == "BUY" for row in eligible)
    cash = sum(row["signal"] == "CASH" for row in eligible)
    last_dates = sorted({row["session_date"] for row in successful})
    breadth = {
        "eligible_stocks": len(eligible),
        "above_200_day_sma_count": above,
        "above_200_day_sma_percent": round(100 * above / len(eligible), 2)
        if eligible
        else None,
        "buy_count": above,
        "cash_count": cash,
        "sector_breakdown": None,
        "sector_breakdown_note": (
            "Not provided: the official symbol-directory files contain no sector "
            "field, and no separate freely available sector mapping is used."
        ),
    }
    counts = {
        "common_stock_candidates": len(items),
        "history_scanned": len(rows),
        "history_failures": len(failures),
        "with_at_least_20_sessions_for_liquidity": sum(
            row["average_dollar_volume_20d"] != "" for row in rows
        ),
        "insufficient_200_session_history": sum(
            row["signal"] == "INSUFFICIENT_HISTORY" for row in rows
        ),
        "price_at_least_5_dollars": sum(
            row["price_pass"] for row in rows
        ),
        "twenty_day_average_dollar_volume_at_least_1m": sum(
            row["price_pass"] and row["liquidity_pass"] for row in rows
        ),
        "eligible_for_breadth_with_200_day_sma": len(eligible),
    }
    as_of_date = local_now.date().isoformat()
    suffix = "test" if limit is not None else as_of_date
    ranked_path = SCAN_ROOT / f"ranked_stocks_{suffix}.csv"
    failed_path = SCAN_ROOT / f"failed_symbols_{suffix}.csv"
    summary_path = SCAN_ROOT / f"breadth_summary_{suffix}.json"
    _write_csv(ranked_path, ranked, RANKED_FIELDS)
    _write_csv(failed_path, failures, FAILURE_FIELDS)

    summary = {
        "scan_date_new_york": as_of_date,
        "generated_at_utc": now.astimezone(timezone.utc).isoformat(),
        "latest_completed_session_dates": last_dates,
        "data_source": "Nasdaq Trader symbol directory; Yahoo Finance daily chart data.",
        "universe_counts": counts,
        "filter_thresholds": {
            "minimum_close_usd": MIN_PRICE,
            "minimum_20_session_average_dollar_volume_usd": MIN_AVG_DOLLAR_VOLUME,
            "dollar_volume_formula": "mean(close * reported daily volume over latest 20 completed sessions)",
        },
        "breadth": breadth,
        "failed_symbols_file": str(failed_path),
        "ranked_stocks_file": str(ranked_path),
        "cache_hits": cache_hits,
        "network_requests": requests,
        "workers": workers,
        "runtime_seconds": round(time_module.monotonic() - started, 2),
        "ranking_note": "Sorted by distance from SMA200 descending; not a buy recommendation.",
        "strategy_note": (
            "Close-based fixed 200-session SMA regime; hypothetical next-open fills; "
            "0.05% fee per side. No reliable edge over buy-and-hold has been established. "
            "No per-stock positions or ledger are maintained."
        ),
    }
    _write_summary(summary_path, summary)
    return summary, ranked, failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--limit", type=int, help="Limit symbols for a small test run.")
    parser.add_argument(
        "--refresh", action="store_true", help="Ignore cached history and fetch again."
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive.")
    try:
        nasdaq_text = _download_text(NASDAQ_LISTED_URL)
        other_text = _download_text(OTHER_LISTED_URL)
    except (OSError, urllib.error.URLError, TimeoutError) as error:
        print(f"Unable to download official Nasdaq Trader symbol lists: {error}", file=sys.stderr)
        return 2
    universe, counts = build_universe(nasdaq_text, other_text)
    print(f"Official Nasdaq Trader exchange-list counts: {counts}")
    if not universe:
        print("Official symbol lists produced no common-stock candidates.", file=sys.stderr)
        return 2
    started = time_module.monotonic()
    try:
        summary, ranked, failures = scan_universe(
            universe,
            workers=args.workers,
            refresh=args.refresh,
            limit=args.limit,
        )
    except (OSError, ValueError) as error:
        print(f"Scan failed: {error}", file=sys.stderr)
        return 1
    summary["listing_filter_counts"] = counts
    summary["runtime_seconds"] = round(time_module.monotonic() - started, 2)
    summary_path = Path(summary["failed_symbols_file"]).parent / (
        f"breadth_summary_{summary['scan_date_new_york'] if args.limit is None else 'test'}.json"
    )
    _write_summary(summary_path, summary)

    breadth = summary["breadth"]
    print("\nU.S. COMMON-STOCK BREADTH")
    print(
        f"Eligible (close >= ${MIN_PRICE:.2f} and 20-session average "
        f"dollar volume >= ${MIN_AVG_DOLLAR_VOLUME:,.0f}): "
        f"{breadth['eligible_stocks']:,}"
    )
    print(
        f"Above SMA200: {breadth['above_200_day_sma_count']:,} "
        f"({breadth['above_200_day_sma_percent']}%); "
        f"BUY target {breadth['buy_count']:,}; CASH target {breadth['cash_count']:,}"
    )
    print(
        f"Successful histories: {summary['universe_counts']['history_scanned']:,}; "
        f"failed/missing: {len(failures):,}; insufficient history: "
        f"{summary['universe_counts']['insufficient_200_session_history']:,}"
    )
    print(f"Ranking (not a buy recommendation): {summary['ranked_stocks_file']}")
    print(f"Failed symbols: {summary['failed_symbols_file']}")
    print(f"Summary: {summary_path}")
    print(f"Runtime: {summary['runtime_seconds']:.2f} seconds")
    print("No reliable edge over buy-and-hold has been established.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
