"""Daily, paper-only signals for Nifty 50, SPY, and QQQ."""

import csv
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd


ROOT = Path(__file__).resolve().parent
LEDGER = ROOT / "paper-signal-ledger.csv"
FEE_RATE = 0.0005
STARTING_CASH = 100_000.0
RISK_NOTE = (
    "Fixed 200-session trend rule has not shown a reliable edge over buy-and-hold; "
    "paper simulation only, 0.05% fee per side, excluding taxes, slippage, spreads, "
    "dividends, and tracking differences."
)

INSTRUMENTS = {
    "NIFTY50": {
        "symbol": "^NSEI",
        "timezone": "Asia/Kolkata",
        "close_time": time(15, 30),
        "currency": "INR",
        "proxy_note": "Nifty 50 is an index, not a directly tradable security.",
    },
    "SPY": {
        "symbol": "SPY",
        "timezone": "America/New_York",
        "close_time": time(16, 0),
        "currency": "USD",
        "proxy_note": "SPY is an ETF; this is not a broker order.",
    },
    "QQQ": {
        "symbol": "QQQ",
        "timezone": "America/New_York",
        "close_time": time(16, 0),
        "currency": "USD",
        "proxy_note": "QQQ is an ETF; this is not a broker order.",
    },
}

LEDGER_FIELDS = [
    "date",
    "instrument",
    "currency",
    "close",
    "sma_50",
    "sma_200",
    "target",
    "action",
    "reason",
    "executed_action",
    "fill_price",
    "fill_fee",
    "cash",
    "units",
    "equity",
    "pnl",
    "data_source",
]


def completed_session_prices(prices, exchange_timezone, close_time, now):
    """Keep only exchange-dated bars whose daily close should be complete."""
    local_now = now.astimezone(ZoneInfo(exchange_timezone))
    today = pd.Timestamp(local_now.date())
    completed = prices.loc[prices.index <= today]
    if local_now.weekday() < 5 and local_now.time() < close_time:
        completed = completed.loc[completed.index < today]
    return completed


def fetch_daily_prices(symbol, exchange_timezone, close_time, now=None):
    """Fetch daily OHLC bars and exclude today's unfinished session."""
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(ZoneInfo(exchange_timezone))
    encoded_symbol = urllib.parse.quote(symbol, safe="")
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_symbol}"
        "?range=5y&interval=1d"
    )
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)

    chart = payload.get("chart", {})
    if chart.get("error"):
        raise ValueError(f"Yahoo Finance returned an error: {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise ValueError(f"Yahoo Finance returned no daily prices for {symbol}.")
    result = results[0]
    timestamps = result.get("timestamp") or []
    quotes = (result.get("indicators", {}).get("quote") or [{}])[0]
    if not timestamps or not quotes.get("open") or not quotes.get("close"):
        raise ValueError(f"Yahoo Finance returned incomplete OHLC data for {symbol}.")

    count = len(timestamps)
    if len(quotes["open"]) != count or len(quotes["close"]) != count:
        raise ValueError(f"Yahoo Finance returned mismatched daily bars for {symbol}.")

    dates = (
        pd.to_datetime(timestamps, unit="s", utc=True)
        .tz_convert(ZoneInfo(exchange_timezone))
        .date
    )
    prices = pd.DataFrame(
        {"Open": quotes["open"], "Close": quotes["close"]},
        index=pd.DatetimeIndex(dates, name="Date"),
    )
    prices = prices.dropna(subset=["Open", "Close"]).sort_index()
    prices = prices.loc[~prices.index.duplicated(keep="last")]

    prices = completed_session_prices(prices, exchange_timezone, close_time, now)

    if prices.empty:
        raise ValueError(f"No completed daily OHLC bars are available for {symbol}.")
    if (prices[["Open", "Close"]] <= 0).any().any():
        raise ValueError(f"Yahoo Finance returned nonpositive prices for {symbol}.")
    return prices


def build_signal_table(prices):
    """Calculate close-time 50- and 200-session averages and 200-day targets."""
    if prices.empty or not prices.index.is_monotonic_increasing:
        raise ValueError("Prices must be nonempty and sorted by session date.")
    if prices.index.has_duplicates:
        raise ValueError("Prices must have unique session dates.")

    close = prices["Close"].astype(float)
    table = pd.DataFrame(index=prices.index)
    table["sma_50"] = close.rolling(50, min_periods=50).mean()
    table["sma_200"] = close.rolling(200, min_periods=200).mean()
    table["target"] = close > table["sma_200"]
    table["target"] = table["target"].where(table["sma_200"].notna())
    return table


def signal_action(target, invested):
    if target and not invested:
        return "BUY"
    if invested and not target:
        return "SELL"
    return "HOLD" if invested else "CASH"


def apply_target_at_open(cash, units, target, open_price, fee_rate=FEE_RATE):
    """Execute the previous close's target at this session's open."""
    if not 0 <= fee_rate < 1:
        raise ValueError("Fee rate must be between zero and one.")
    if open_price <= 0:
        raise ValueError("Open price must be positive.")
    if target and units == 0:
        units = cash / (open_price * (1 + fee_rate))
        fee = units * open_price * fee_rate
        cash -= units * open_price + fee
        return cash, units, "BUY", fee
    if not target and units > 0:
        fee = units * open_price * fee_rate
        cash += units * open_price - fee
        return cash, 0.0, "SELL", fee
    return cash, units, "HOLD" if units else "CASH", 0.0


def _read_ledger():
    if not LEDGER.exists():
        return []
    with LEDGER.open("r", newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames != LEDGER_FIELDS:
            raise ValueError(f"{LEDGER} has an unexpected CSV header; refusing to alter it.")
        return list(reader)


def _append_rows(rows):
    if not rows:
        return
    write_header = not LEDGER.exists() or LEDGER.stat().st_size == 0
    with LEDGER.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=LEDGER_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerows(rows)


def _format_number(value):
    return "" if pd.isna(value) else f"{float(value):.6f}"


def _make_row(
    instrument,
    config,
    date,
    price,
    averages,
    target,
    cash,
    units,
    executed_action="",
    fill_price="",
    fill_fee=0.0,
):
    close = float(price["Close"])
    equity = cash + units * close
    invested = units > 0
    action = signal_action(target, invested)
    sma50 = averages["sma_50"]
    sma200 = averages["sma_200"]
    above_sma50 = "above" if close > sma50 else "below"
    relation = "above" if target else "at or below"
    reason = (
        f"Close {close:.4f} is {relation} the 200-session SMA "
        f"({sma200:.4f}); it is {above_sma50} the 50-session SMA "
        f"({sma50:.4f}), shown for context only. {config['proxy_note']}"
    )
    return {
        "date": date.strftime("%Y-%m-%d"),
        "instrument": instrument,
        "currency": config["currency"],
        "close": _format_number(close),
        "sma_50": _format_number(sma50),
        "sma_200": _format_number(sma200),
        "target": "LONG" if target else "CASH",
        "action": action,
        "reason": reason,
        "executed_action": executed_action,
        "fill_price": _format_number(fill_price) if fill_price != "" else "",
        "fill_fee": _format_number(fill_fee),
        "cash": _format_number(cash),
        "units": _format_number(units),
        "equity": _format_number(equity),
        "pnl": _format_number(equity - STARTING_CASH),
        "data_source": "Yahoo Finance chart API; daily OHLC",
    }


def update_instrument_ledger(instrument, config, prices, old_rows):
    """Append each unseen completed session, filling prior-close targets next open."""
    signals = build_signal_table(prices)
    instrument_rows = [row for row in old_rows if row["instrument"] == instrument]
    last_row = instrument_rows[-1] if instrument_rows else None
    if last_row is None:
        first_date = prices.index[-1]
        averages = signals.loc[first_date]
        if pd.isna(averages["sma_200"]):
            raise ValueError(f"{instrument} needs at least 200 completed closes.")
        row = _make_row(
            instrument,
            config,
            first_date,
            prices.loc[first_date],
            averages,
            bool(averages["target"]),
            STARTING_CASH,
            0.0,
        )
        _append_rows([row])
        return row, [row]

    last_date = pd.Timestamp(last_row["date"])
    new_dates = prices.index[prices.index > last_date]
    if len(new_dates) == 0:
        return last_row, []

    cash = float(last_row["cash"])
    units = float(last_row["units"])
    prior_target = last_row["target"] == "LONG"
    additions = []
    for session_date in new_dates:
        price = prices.loc[session_date]
        cash, units, executed_action, fee = apply_target_at_open(
            cash, units, prior_target, float(price["Open"])
        )
        averages = signals.loc[session_date]
        if pd.isna(averages["sma_200"]):
            raise ValueError(f"{instrument} needs at least 200 completed closes.")
        target = bool(averages["target"])
        row = _make_row(
            instrument,
            config,
            session_date,
            price,
            averages,
            target,
            cash,
            units,
            executed_action,
            float(price["Open"]) if executed_action in ("BUY", "SELL") else "",
            fee,
        )
        additions.append(row)
        prior_target = target

    _append_rows(additions)
    return additions[-1], additions


def _session_status(config, prices, now):
    local_now = now.astimezone(ZoneInfo(config["timezone"]))
    last_date = prices.index[-1].date()
    if local_now.weekday() < 5 and local_now.time() < config["close_time"]:
        return "close pending; showing last completed session"
    if last_date == local_now.date():
        return "daily close available"
    return "latest available close; today's session data unavailable or market closed"


def run(now=None):
    now = now or datetime.now(timezone.utc)
    old_rows = _read_ledger()
    print("Daily paper signals - fixed 200-session SMA regime")
    print("Close-time signals; hypothetical fills at the next session open; no broker orders.")
    print(f"Fee assumption: {FEE_RATE * 100:.2f}% per side. Ledger: {LEDGER}")
    print("No reliable edge over buy-and-hold has been established.")

    for instrument, config in INSTRUMENTS.items():
        try:
            prices = fetch_daily_prices(
                config["symbol"], config["timezone"], config["close_time"], now
            )
            latest, _ = update_instrument_ledger(
                instrument, config, prices, old_rows
            )
            old_rows.append(latest)
            print(
                f"\n{instrument} | {latest['date']} close | "
                f"{_session_status(config, prices, now)}"
            )
            print(
                f"  {latest['action']} ({latest['target']}); "
                f"close {latest['close']} {latest['currency']}; "
                f"SMA50 {latest['sma_50']}; SMA200 {latest['sma_200']}"
            )
            print(f"  Reason: {latest['reason']}")
            print(
                f"  Paper: cash {latest['cash']}, units {latest['units']}, "
                f"equity {latest['equity']}, P&L {latest['pnl']} "
                f"{latest['currency']}; latest fill {latest['executed_action'] or 'none'}; "
                f"next-open action {latest['action']}"
            )
            print(f"  Risk: {RISK_NOTE}")
        except (
            OSError,
            urllib.error.URLError,
            TimeoutError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            print(f"\n{instrument} | DATA UNAVAILABLE: {error}", file=sys.stderr)


def main():
    run()


if __name__ == "__main__":
    main()
