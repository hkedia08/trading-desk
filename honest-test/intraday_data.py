"""Download and audit free intraday bars for the intraday research round (research only, read-only APIs).

* U.S.: Alpaca market-data API ``GET /v2/stocks/{symbol}/bars`` (paper keys, data endpoint only - it cannot
  place orders), ``timeframe=5Min``, ``feed=sip``, ``adjustment=all`` (splits, dividends, spin-offs), from
  2016-01-01. Daily ``1Day`` ``adjustment=all`` bars for the SPY buy-and-hold benchmark.
* India: Yahoo chart API, ``interval=60m``, ``range=730d`` (the longest free NSE intraday history), plus daily
  bars with ``events=div,split`` (corporate-action flags and the NIFTYBEES buy-and-hold benchmark).

Raw bars go to ``honest-test/.intraday-data-cache/`` (gitignored); ``input_manifest.json`` records every file's
SHA-256, row count and range. ``--audit`` checks bar completeness against the exchange calendars without
computing any strategy or benchmark return.

    python -B honest-test/intraday_data.py --download
    python -B honest-test/intraday_data.py --audit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trading_system.data.calendars import ET, IST, NSECalendar, USCalendar  # noqa: E402

CACHE = HERE / ".intraday-data-cache"
OUT = HERE / "intraday-research"

US_START = date(2016, 1, 1)
US_END = date(2026, 11, 12)          # last completed U.S. session when the data were frozen
# Point-in-time: SPY/QQQ plus the ten largest S&P 500 companies by market cap on 2015-12-31.
US_ETFS = ["SPY", "QQQ"]
US_STOCKS = ["AAPL", "GOOGL", "MSFT", "BRK.B", "XOM", "AMZN", "META", "GE", "JNJ", "WFC"]
US_SYMBOLS = US_ETFS + US_STOCKS
# NIFTYBEES/BANKBEES plus the ten largest Nifty 50 weights at the start of the free 60m history (Nov 2023).
IN_ETFS = ["NIFTYBEES", "BANKBEES"]
IN_STOCKS = ["HDFCBANK", "RELIANCE", "ICICIBANK", "INFY", "ITC", "LT", "TCS", "AXISBANK", "KOTAKBANK",
             "BHARTIARTL"]
IN_SYMBOLS = IN_ETFS + IN_STOCKS

US_BAR = timedelta(minutes=5)
IN_BAR = timedelta(minutes=60)

ALPACA_BARS = "https://data.alpaca.markets/v2/stocks/{symbol}/bars"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------------------------- download

def _http(name: str, min_interval: float) -> Any:
    from trading_system.data.http import REFUSED_STATUSES, TRANSIENT_STATUSES, HttpClient, RetryPolicy
    return HttpClient(name=name, min_interval=min_interval, timeout=60.0,
                      user_agent="Mozilla/5.0 (research; intraday_data.py)",
                      retry=RetryPolicy(max_attempts=4, retry_statuses=TRANSIENT_STATUSES,
                                        deny_statuses=REFUSED_STATUSES))


def download_alpaca(symbol: str, timeframe: str, start: date, end: date, http: Any,
                    headers: dict[str, str]) -> pd.DataFrame:
    params: dict[str, Any] = {
        "timeframe": timeframe, "adjustment": "all", "feed": "sip", "limit": 10000,
        "start": datetime.combine(start, time(0), UTC).isoformat().replace("+00:00", "Z"),
        # 21:05 UTC = 16:05 ET in winter; the free plan refuses (403) SIP bars newer than 15 minutes.
        "end": datetime.combine(end, time(21, 5), UTC).isoformat().replace("+00:00", "Z")}
    rows: list[dict[str, Any]] = []
    for _ in range(5000):
        payload = http.get(ALPACA_BARS.format(symbol=symbol), params=params, headers=headers).json()
        if not isinstance(payload, dict) or "bars" not in payload:
            raise RuntimeError(f"Alpaca {symbol}: unexpected payload {str(payload)[:200]}")
        rows.extend(payload["bars"] or [])
        token = payload.get("next_page_token")
        if not token:
            break
        params = {**params, "page_token": token}
    else:
        raise RuntimeError(f"Alpaca {symbol}: too many pages")
    if not rows:
        raise RuntimeError(f"Alpaca {symbol}: no bars")
    frame = pd.DataFrame(rows).rename(columns={"t": "ts", "o": "open", "h": "high", "l": "low", "c": "close",
                                               "v": "volume", "n": "trades", "vw": "vwap"})
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
    return frame.drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)


def download_yahoo(symbol: str, interval: str, rng: str, http: Any, events: bool = False) -> tuple[pd.DataFrame,
                                                                                                 dict[str, Any]]:
    params = {"interval": interval, "range": rng, "includePrePost": "false"}
    if events:
        params["events"] = "div,split"
    payload = http.get(YAHOO_CHART.format(symbol=symbol), params=params).json()
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        raise RuntimeError(f"Yahoo {symbol} {interval}: {payload.get('chart', {}).get('error')}")
    r = result[0]
    quote = r["indicators"]["quote"][0]
    frame = pd.DataFrame({"ts": pd.to_datetime(r["timestamp"], unit="s", utc=True),
                          "open": quote["open"], "high": quote["high"], "low": quote["low"],
                          "close": quote["close"], "volume": quote["volume"]})
    if "adjclose" in r["indicators"]:
        frame["adjclose"] = r["indicators"]["adjclose"][0]["adjclose"]
    meta = {"gmtoffset": r["meta"].get("gmtoffset"), "exchangeTimezoneName": r["meta"].get("exchangeTimezoneName"),
            "currency": r["meta"].get("currency"), "events": r.get("events", {})}
    return frame.drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True), meta


def _save(frame: pd.DataFrame, path: Path) -> None:
    tmp = path.with_name(path.name + ".tmp")
    frame.to_csv(tmp, index=False, compression="gzip")
    tmp.replace(path)


def download_all(symbols: list[str] | None = None) -> None:
    from trading_system import secrets
    CACHE.mkdir(parents=True, exist_ok=True)
    key_id, secret = secrets.lookup("alpaca_key_id"), secrets.lookup("alpaca_secret_key")
    if not key_id or not secret:
        raise SystemExit("Alpaca paper keys are not configured (read-only market data needs them).")
    headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
    alpaca = _http("alpaca_data", 0.35)
    for symbol in symbols or US_SYMBOLS:
        path = CACHE / f"us_5m_{symbol}.csv.gz"
        if not path.exists():
            _save(download_alpaca(symbol, "5Min", US_START, US_END, alpaca, headers), path)
            print("saved", path.name, flush=True)
    if symbols:
        return
    daily = CACHE / "us_1d_SPY.csv.gz"
    if not daily.exists():
        _save(download_alpaca("SPY", "1Day", date(2015, 10, 1), US_END, alpaca, headers), daily)
    yahoo = _http("yahoo", 0.6)
    for symbol in IN_SYMBOLS:
        path = CACHE / f"in_60m_{symbol}.csv.gz"
        if not path.exists():
            frame, meta = download_yahoo(f"{symbol}.NS", "60m", "730d", yahoo)
            (CACHE / f"in_60m_{symbol}.meta.json").write_text(json.dumps(meta, indent=1))
            _save(frame, path)
        dpath = CACHE / f"in_1d_{symbol}.csv.gz"
        if not dpath.exists():
            frame, meta = download_yahoo(f"{symbol}.NS", "1d", "5y", yahoo, events=True)
            (CACHE / f"in_1d_{symbol}.meta.json").write_text(json.dumps(meta, indent=1))
            _save(frame, dpath)
        print("saved", symbol, flush=True)
    write_manifest()


def write_manifest() -> None:
    files = {}
    for path in sorted(CACHE.glob("*")):
        entry: dict[str, Any] = {"sha256": sha256_file(path), "bytes": path.stat().st_size}
        if path.suffixes[-2:] == [".csv", ".gz"]:
            frame = pd.read_csv(path, usecols=["ts"])
            entry.update(rows=len(frame), first=str(frame["ts"].iloc[0]), last=str(frame["ts"].iloc[-1]))
        files[path.name] = entry
    OUT.mkdir(exist_ok=True)
    (OUT / "input_manifest.json").write_text(json.dumps(
        {"written_utc": datetime.now(UTC).isoformat(timespec="seconds"), "files": files}, indent=1) + "\n")


# ------------------------------------------------------------------------------------------------ loading

def load_bars(market: str, symbol: str) -> pd.DataFrame:
    """Bars indexed by exchange-local bar *start* time (tz-aware), columns open/high/low/close/volume."""
    name = f"us_5m_{symbol}.csv.gz" if market == "US" else f"in_60m_{symbol}.csv.gz"
    frame = pd.read_csv(CACHE / name)
    tz = ET if market == "US" else IST
    idx = pd.DatetimeIndex(pd.to_datetime(frame["ts"], utc=True)).tz_convert(tz)
    out = frame[["open", "high", "low", "close", "volume"]].astype("float64")
    out.index = idx
    return out.loc[~out.index.duplicated(keep="last")].sort_index()


def load_daily(market: str, symbol: str) -> pd.DataFrame:
    """Daily bars indexed by exchange-local date (naive)."""
    name = f"us_1d_{symbol}.csv.gz" if market == "US" else f"in_1d_{symbol}.csv.gz"
    frame = pd.read_csv(CACHE / name)
    tz = ET if market == "US" else IST
    days = pd.to_datetime(frame["ts"], utc=True).dt.tz_convert(tz).dt.date
    frame.index = pd.DatetimeIndex(pd.to_datetime(days), name="date")
    return frame.drop(columns=["ts"]).loc[lambda f: ~f.index.duplicated(keep="last")].sort_index()


def corporate_action_days(symbol: str) -> dict[date, str]:
    """India: Yahoo daily dividend/split dates (exchange-local) for one symbol."""
    meta = json.loads((CACHE / f"in_1d_{symbol}.meta.json").read_text())
    out: dict[date, str] = {}
    for kind in ("dividends", "splits"):
        for event in (meta.get("events") or {}).get(kind, {}).values():
            day = datetime.fromtimestamp(int(event["date"]), UTC).astimezone(IST).date()
            out[day] = kind[:-1]
    return out


def expected_bar_starts(market: str, day: date, calendar: Any) -> list[pd.Timestamp] | None:
    """Bar start times for a regular (or U.S. early-close) session; None if the session is skipped."""
    hours = calendar.session_hours(day)
    if hours is None:
        return None
    tz = ET if market == "US" else IST
    if market == "US":
        if hours.open != time(9, 30) or hours.close not in (time(16, 0), time(13, 0)):
            return None
        step = US_BAR
    else:
        if (hours.open, hours.close) != (time(9, 15), time(15, 30)):
            return None
        step = IN_BAR
    start = pd.Timestamp(datetime.combine(day, hours.open), tz=tz)
    close = pd.Timestamp(datetime.combine(day, hours.close), tz=tz)
    out = []
    t = start
    while t < close:
        out.append(t)
        t += step
    return out


def calendar_for(market: str) -> Any:
    return USCalendar() if market == "US" else NSECalendar.bundled()


# -------------------------------------------------------------------------------------------------- audit

def audit() -> dict[str, Any]:
    """Bar completeness only - no returns are computed here."""
    report: dict[str, Any] = {"written_utc": datetime.now(UTC).isoformat(timespec="seconds"), "markets": {}}
    for market, symbols in (("US", US_SYMBOLS), ("IN", IN_SYMBOLS)):
        cal = calendar_for(market)
        per_symbol = {}
        for symbol in symbols:
            bars = load_bars(market, symbol)
            first, last = bars.index[0].date(), bars.index[-1].date()
            if market == "US":
                first = max(first, date(2016, 1, 4))
            sessions = cal.sessions(first, last)
            by_day = bars.groupby(bars.index.date)
            complete = incomplete = skipped = extra = 0
            valid = 0
            off_grid = 0
            missing_examples: list[str] = []
            for day in sessions:
                expected = expected_bar_starts(market, day, cal)
                if expected is None:
                    skipped += 1
                    continue
                got = by_day.get_group(day).index if day in by_day.groups else pd.DatetimeIndex([], tz=expected[0].tz)
                in_session = got[(got >= expected[0]) & (got <= expected[-1])]
                off_grid += int((~in_session.isin(expected)).sum())
                if set(expected) <= set(in_session):
                    complete += 1
                    values = bars.loc[expected, ["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
                    if np.isfinite(values).all() and (values[:, :4] > 0).all() and (values[:, 4] >= 0).all():
                        valid += 1
                    elif len(missing_examples) < 5:
                        missing_examples.append(f"{day}: non-finite/non-positive values")
                else:
                    incomplete += 1
                    if len(missing_examples) < 5:
                        missing_examples.append(f"{day}: {len(set(expected) - set(in_session))} missing")
            bar_days = {d for d in by_day.groups if d >= first}
            extra = len([d for d in bar_days if d not in set(sessions)])
            zero_vol = int((bars["volume"] <= 0).sum()) if market == "IN" else None
            per_symbol[symbol] = {"first": str(first), "last": str(last), "sessions": len(sessions),
                                  "timestamps_complete": complete, "engine_valid": valid,
                                  "incomplete": incomplete, "non_regular_skipped": skipped,
                                  "bars_on_non_sessions": extra, "off_grid_bars": off_grid,
                                  "zero_volume_bars": zero_vol, "missing_examples": missing_examples}
            print(market, symbol, per_symbol[symbol], flush=True)
        report["markets"][market] = per_symbol
    OUT.mkdir(exist_ok=True)
    (OUT / "data_audit.json").write_text(json.dumps(report, indent=1) + "\n")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--us-symbols", help="comma-separated subset of U.S. 5-minute downloads only (parallel workers)")
    ap.add_argument("--audit", action="store_true")
    args = ap.parse_args()
    if args.download:
        download_all(args.us_symbols.split(",") if args.us_symbols else None)
    if args.audit:
        audit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
