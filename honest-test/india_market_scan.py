"""Official NSE main-board common-equity breadth; paper-only, no orders."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import re
import threading
import time as clock
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from audit_momentum_data import adjust_verified_splits
from paper_signals import completed_session_prices


ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".india-market-cache"
OUTPUT = ROOT / "india-market-scan"
NSE = "https://nsearchives.nseindia.com"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "*/*", "Referer": "https://www.nseindia.com/"}
IST = ZoneInfo("Asia/Kolkata")
CLOSE = time(15, 30)
NON_SESSIONS = {
    "2026-01-15": "https://nsearchives.nseindia.com/content/circulars/CMTR72260.pdf",
}
MIN_PRICE = 50.
MIN_VALUE = 50_000_000.
EXCLUDED_NAME = re.compile(
    r"\b(?:ETF|REIT|INVIT|investment trust|infrastructure trust|mutual fund|"
    r"debenture|bond|preference|preferred|rights|warrant)\b", re.I
)
BLOCKED = threading.Event()


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def official_text(url, name, snapshot):
    """Public archives only; stop, rather than bypass, an access/rate-limit denial."""
    path = CACHE / "official" / snapshot / name
    if path.exists():
        return path.read_text(encoding="utf-8-sig")
    if BLOCKED.is_set():
        raise RuntimeError("NSE archive requests stopped after HTTP 403/429.")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=20) as response:
                text = response.read().decode("utf-8-sig")
            if "<html" in text[:200].lower() or not text.strip():
                raise ValueError(f"Non-CSV response from {url}")
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(path)
            clock.sleep(.25)
            return text
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                BLOCKED.set()
                raise RuntimeError(f"NSE returned HTTP {exc.code}; no bypass attempted.") from exc
            if exc.code == 404 or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        clock.sleep(2 ** attempt)


def table(text):
    return [{key.strip(): (value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(io.StringIO(text))]


def build_universe(equity_text, etf_text, industry_text=""):
    equities, etfs = table(equity_text), table(etf_text)
    if not equities or not {"SYMBOL", "SERIES", "ISIN NUMBER"} <= equities[0].keys():
        raise ValueError("Invalid official NSE equity-list schema.")
    if not etfs or not {"Symbol", "ISINNumber"} <= etfs[0].keys():
        raise ValueError("Invalid official NSE ETF-list schema; refusing an unfiltered universe.")
    etf_symbols = {row["Symbol"] for row in etfs}
    etf_isins = {row["ISINNumber"] for row in etfs}
    industry = {row["Symbol"]: row["Industry"] for row in table(industry_text)}
    counts = {"official_equity_rows": len(equities), "series_excluded": 0,
              "non_common_or_etf_excluded": 0, "duplicate_symbols": 0}
    unique = {}
    for row in equities:
        symbol, isin, series = row["SYMBOL"], row["ISIN NUMBER"], row["SERIES"]
        if series not in ("EQ", "BE"):
            counts["series_excluded"] += 1
            continue
        if (not isin.startswith("INE") or symbol in etf_symbols or isin in etf_isins
                or EXCLUDED_NAME.search(row["NAME OF COMPANY"])):
            counts["non_common_or_etf_excluded"] += 1
            continue
        if symbol in unique:
            counts["duplicate_symbols"] += 1
            continue
        unique[symbol] = {"symbol": symbol, "name": row["NAME OF COMPANY"], "series": series,
                          "isin": isin, "industry": industry.get(symbol, "Unavailable")}
    counts["common_equity_candidates"] = len(unique)
    counts["official_industry_covered"] = sum(row["industry"] != "Unavailable" for row in unique.values())
    return list(unique.values()), counts, etfs


def load_official(now=None, include_current_weekend=False, session_count=20):
    if session_count < 20:
        raise ValueError("At least 20 official sessions are required for the market scan.")
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(IST)
    snapshot = local.date().isoformat()
    sources = {}
    texts = {}
    for key, filename in (("equity", "EQUITY_L.csv"), ("etf", "eq_etfseclist.csv")):
        url = f"{NSE}/content/equities/{filename}"
        texts[key] = official_text(url, filename, snapshot)
        sources[key] = {"url": url, "sha256": hashlib.sha256(texts[key].encode()).hexdigest()}
    industry_error = None
    url = f"{NSE}/content/indices/ind_nifty500list.csv"
    try:
        texts["industry"] = official_text(url, "ind_nifty500list.csv", snapshot)
        sources["industry"] = {"url": url, "sha256": hashlib.sha256(texts["industry"].encode()).hexdigest()}
    except (OSError, RuntimeError, ValueError) as exc:
        texts["industry"], industry_error = "", str(exc)
    universe, counts, etfs = build_universe(texts["equity"], texts["etf"], texts["industry"])
    end = pd.Timestamp(local.date())
    if local.time() < CLOSE or (local.weekday() >= 5 and not include_current_weekend):
        end -= pd.Timedelta(days=1)
    sessions, absence, mismatches = {}, [], []
    for date in reversed(pd.date_range(end - pd.Timedelta(days=session_count * 2 + 5), end)):
        url = f"{NSE}/products/content/sec_bhavdata_full_{date:%d%m%Y}.csv"
        try:
            text = official_text(url, f"bhav_{date.date()}.csv", "bhavcopy")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                absence.append(str(date.date()))
                continue
            raise
        rows = table(text)
        if not rows or not {"SYMBOL", "SERIES", "DATE1", "CLOSE_PRICE", "TURNOVER_LACS"} <= rows[0].keys():
            raise ValueError(f"Invalid bhavcopy schema for {date.date()}.")
        embedded = {str(pd.to_datetime(row["DATE1"], format="%d-%b-%Y").date()) for row in rows}
        if embedded != {str(date.date())}:
            mismatches.append({"requested": str(date.date()), "embedded_dates": sorted(embedded), "url": url})
            continue
        eligible = [row for row in rows if row["SERIES"] in ("EQ", "BE")]
        if len({row["SYMBOL"] for row in eligible}) != len(eligible):
            raise ValueError(f"Duplicate EQ/BE symbols in bhavcopy for {date.date()}.")
        sessions[date] = {row["SYMBOL"]: row for row in eligible}
        sources[str(date.date())] = {"url": url, "sha256": hashlib.sha256(text.encode()).hexdigest()}
        if len(sessions) == session_count:
            break
    if len(sessions) != session_count:
        raise ValueError(f"Only {len(sessions)} official bhavcopies; a {session_count}-session liquidity screen "
                         "cannot be claimed.")
    return universe, counts, etfs, sessions, {
        "snapshot_ist": local.isoformat(), "sources": sources,
        "archive_dates_not_found": absence, "rejected_wrong_date_reports": mismatches,
        "industry_error": industry_error,
    }


def decode_history(envelope, end=None):
    result = envelope["result"]
    if result.get("meta", {}).get("dataGranularity") != "1d":
        raise ValueError(f"Non-daily Yahoo history for {envelope['symbol']}.")
    quote = result["indicators"]["quote"][0]
    adj = result["indicators"].get("adjclose", [{}])[0].get("adjclose")
    if not adj:
        raise ValueError("Adjusted closes missing; cannot fabricate total returns.")
    dates = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(IST).normalize().tz_localize(None)
    if len(dates) > 2 and pd.Series(dates).diff().dt.days.median() > 4:
        raise ValueError("Provider downsampled the requested daily history.")
    frame = pd.DataFrame({"Open": quote["open"], "Close": quote["close"],
                          "Volume": quote["volume"], "AdjustedClose": adj}, index=dates).sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    frame = completed_session_prices(frame, "Asia/Kolkata", CLOSE,
                                     datetime.fromisoformat(envelope["fetched_at_utc"]))
    rejected_dates = [str(date.date()) for date in frame.index if str(date.date()) in NON_SESSIONS]
    frame = frame.loc[~frame.index.isin(pd.to_datetime(list(NON_SESSIONS)))]
    if end is not None:
        frame = frame.loc[:end]
    invalid = frame[["Open", "Close", "AdjustedClose"]].le(0)
    invalid_rows = [
        {"date": str(frame.index[row].date()), "field": invalid.columns[column],
         "source_value": float(frame.iloc[row][invalid.columns[column]])}
        for row, column in zip(*np.where(invalid.to_numpy()))
    ]
    frame[invalid.columns] = frame[invalid.columns].mask(invalid)
    if frame.empty or frame["Close"].dropna().empty:
        raise ValueError("No valid completed closes.")
    corrected, corrections = adjust_verified_splits(
        frame[["Open", "Close", "Volume"]], result.get("events", {}).get("splits", {})
    )
    adjusted = frame["AdjustedClose"].copy()
    for correction in corrections:
        date = pd.Timestamp(correction["date"])
        position = frame.index.get_loc(date)
        factor = correction["price_factor"]
        if .7 <= (adjusted.iloc[position] / adjusted.iloc[position - 1]) / factor <= 1.3:
            adjusted.loc[adjusted.index < date] *= factor
    corrected["AdjustedClose"] = adjusted
    corrected["AdjustedOpen"] = corrected["Open"] * adjusted / corrected["Close"]
    corrected.attrs["invalid_source_prices"] = invalid_rows
    corrected.attrs["rejected_non_session_dates"] = rejected_dates
    return corrected, corrections


def history_path(symbol, range_name):
    digest = hashlib.sha256(symbol.encode()).hexdigest()[:20]
    return CACHE / "yahoo" / f"{digest}_{range_name}.json.gz"


def fetch_history(symbol, range_name="5y", refresh=False):
    path = history_path(symbol, range_name)
    now = datetime.now(timezone.utc)
    if path.exists() and not refresh:
        with gzip.open(path, "rt", encoding="utf-8") as file:
            envelope = json.load(file)
        age = now - datetime.fromisoformat(envelope["fetched_at_utc"])
        if pd.Timedelta(0) <= age < pd.Timedelta(hours=18):
            decode_history(envelope)
            return envelope
    query = f"range={range_name}"
    if range_name.startswith("segment_"):
        _, start, end = range_name.split("_")
        query = (f"period1={int(pd.Timestamp(start, tz='UTC').timestamp())}"
                 f"&period2={int(pd.Timestamp(end, tz='UTC').timestamp())}")
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}"
           f"?{query}&interval=1d&events=div%2Csplits")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=20) as response:
                payload = json.load(response)
            if payload["chart"].get("error") or not payload["chart"].get("result"):
                raise ValueError(f"Yahoo chart error: {payload['chart'].get('error')}")
            envelope = {"symbol": symbol, "source_url": url, "fetched_at_utc": now.isoformat(),
                        "result": payload["chart"]["result"][0]}
            decode_history(envelope)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            with gzip.open(temporary, "wt", encoding="utf-8") as file:
                json.dump(envelope, file)
            temporary.replace(path)
            clock.sleep(.1)
            return envelope
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 403) or attempt == 2:
                raise
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            if attempt == 2:
                raise
        clock.sleep(2 ** attempt)


def fetch_many(universe, refresh=False, workers=4):
    histories, failures, sources = {}, [], {}

    def one(item):
        try:
            envelope = fetch_history(item["symbol"] + ".NS", refresh=refresh)
            frame, corrections = decode_history(envelope)
            return item, frame, envelope, corrections, None
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            return item, None, None, None, f"{type(exc).__name__}: {exc}"

    for offset in range(0, len(universe), 100):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for item, frame, envelope, corrections, error in pool.map(one, universe[offset:offset + 100]):
                symbol = item["symbol"]
                if error:
                    failures.append({**item, "error": error})
                else:
                    histories[symbol] = frame
                    sources[symbol] = {
                        "url": envelope["source_url"], "fetched_at_utc": envelope["fetched_at_utc"],
                        "first_date": str(frame.index[0].date()), "last_date": str(frame.index[-1].date()),
                        "bars": len(frame), "split_corrections": corrections,
                        "invalid_source_prices": frame.attrs["invalid_source_prices"],
                        "rejected_non_session_dates": frame.attrs["rejected_non_session_dates"],
                        "sha256": hashlib.sha256(frame.to_csv().encode()).hexdigest(),
                    }
        print(f"NSE histories {min(offset + 100, len(universe))}/{len(universe)}; failures {len(failures)}", flush=True)
        clock.sleep(.3)
    return histories, failures, sources


def scan_row(item, frame, sessions):
    date = max(sessions)
    symbol = item["symbol"]
    official = sessions[date].get(symbol)
    if official is None:
        raise ValueError("No latest EQ/BE bhavcopy row; stale or not traded.")
    prices = frame.loc[:date, "Close"].dropna().copy()
    official_close = float(official["CLOSE_PRICE"])
    disagreement = (float(prices.loc[date]) / official_close - 1) * 100 if date in prices.index else None
    # The latest completed official close wins; do not append Yahoo's unfinished bar.
    prices.loc[date] = official_close
    prices = prices.sort_index()
    values = [float(rows[symbol]["TURNOVER_LACS"]) * 100_000 if symbol in rows else np.nan
              for _, rows in sorted(sessions.items())]
    median = float(np.median(values)) if np.isfinite(values).all() else None
    sma50 = float(prices.iloc[-50:].mean()) if len(prices) >= 50 else None
    sma200 = float(prices.iloc[-200:].mean()) if len(prices) >= 200 else None
    price_pass, liquidity_pass = official_close >= MIN_PRICE, median is not None and median >= MIN_VALUE
    quality_pass = disagreement is None or abs(disagreement) <= 1
    target = "BUY" if sma200 is not None and official_close > sma200 else "CASH"
    signal = target if price_pass and liquidity_pass and quality_pass and sma200 is not None else "EXCLUDED"
    return {**item, "session_date": str(date.date()), "close": official_close, "sma50": sma50,
            "sma200": sma200, "distance_sma200_percent": (official_close / sma200 - 1) * 100 if sma200 else None,
            "median_traded_value_20d_inr": median, "price_pass": price_pass, "liquidity_pass": liquidity_pass,
            "history200_pass": sma200 is not None, "official_yahoo_close_difference_percent": disagreement,
            "source_quality_pass": quality_pass, "signal": signal,
            "risk_note": "Research trend screen, not a recommendation; no proven edge. Close signal, next-open paper fill."}


def run(refresh=False, limit=None, workers=4, now=None, include_current_weekend=False):
    start = clock.monotonic()
    universe, counts, _, sessions, provenance = load_official(now, include_current_weekend)
    if limit is not None:
        universe = universe[:limit]
    histories, failures, sources = fetch_many(universe, refresh, workers)
    rows = []
    for item in universe:
        if item["symbol"] not in histories:
            continue
        try:
            rows.append(scan_row(item, histories[item["symbol"]], sessions))
        except ValueError as exc:
            failures.append({**item, "error": str(exc)})
    rows.sort(key=lambda row: (row["signal"] == "EXCLUDED",
                              -(row["distance_sma200_percent"] if row["distance_sma200_percent"] is not None else -np.inf),
                              row["symbol"]))
    rows = [{"rank": index, **row} for index, row in enumerate(rows, 1)]
    eligible = [row for row in rows if row["signal"] != "EXCLUDED"]
    above = sum(row["signal"] == "BUY" for row in eligible)
    industries = []
    for industry in sorted({row["industry"] for row in eligible}):
        group = [row for row in eligible if row["industry"] == industry]
        buys = sum(row["signal"] == "BUY" for row in group)
        industries.append({"industry": industry, "eligible": len(group), "buy": buys,
                           "cash": len(group) - buys, "above_sma200_percent": buys / len(group) * 100})
    date = str(max(sessions).date())
    summary = {
        "generated_at_ist": datetime.now(IST).isoformat(), "session_date": date,
        "universe_counts": counts, "requested_symbols": len(universe), "histories_loaded": len(histories),
        "ranked_symbols": len(rows), "failed_or_missing_symbols": len(failures),
        "filter_stages": {
            "price_50": sum(row["price_pass"] for row in rows),
            "price_and_median_5crore": sum(row["price_pass"] and row["liquidity_pass"] for row in rows),
            "eligible_with_sma200_and_quality": len(eligible),
        },
        "buy": above, "cash": len(eligible) - above,
        "above_sma200_percent": above / len(eligible) * 100 if eligible else None,
        "failed_symbols": failures,
        "by_official_industry": industries, "official_sources": provenance, "yahoo_sources": sources,
        "liquidity": "Price >= INR50; median of actual NSE TURNOVER_LACS*100000 on all 20 latest archive sessions >= INR5 crore.",
        "limitations": [
            "Current main-board EQ/BE listings; SME SM/ST and non-common ISIN/security types excluded.",
            "Nifty500 current official industry coverage only; other industries explicitly unavailable.",
            "SMA uses split-adjusted Yahoo prior closes and latest official bhavcopy close, not a total-return signal.",
            "Official/Yahoo overlapping latest-close differences >1% excluded and disclosed; remaining data not independently certified.",
            "Archive 404 dates are disclosed, not assumed independently certified exchange holidays.",
            "No established trend-rule edge, broker, orders, credentials or additions to the existing paper ledger.",
        ], "runtime_seconds": round(clock.monotonic() - start, 2),
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    write_csv(OUTPUT / f"ranked_{date}.csv", rows, list(rows[0]) if rows else ["rank", "symbol", "signal"])
    write_csv(OUTPUT / f"failures_{date}.csv", failures, ["symbol", "name", "series", "isin", "industry", "error"])
    (OUTPUT / f"summary_{date}.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"{date}: {len(eligible)} eligible, BUY {above}, CASH {len(eligible)-above}, "
          f"above SMA200 {summary['above_sma200_percent']}%; {len(failures)} failures. {summary['runtime_seconds']}s")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    run(args.refresh, args.limit, args.workers)
