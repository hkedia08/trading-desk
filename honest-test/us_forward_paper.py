"""Frozen U.S. forward paper accounts; synthetic adjusted returns, never orders."""

import argparse
import ast
import copy
import gzip
import hashlib
import json
import re
import sqlite3
import sys
import time as clock
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import momentum_improvements as model
import us_market_scan as scan
from audit_momentum_data import adjust_verified_splits
from momentum_portfolio import _execute_weights


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "us-forward"
CACHE = ROOT / ".us-forward-cache"
NY = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
CALENDAR_URL = "https://www.nyse.com/trade/hours-calendars"
DESIGNS = {
    "basis": "total_return_proxy", "initial_capital_usd": 100_000,
    "accounts": ["etf_dual_momentum", "core80_satellite20", "SPY_buy_hold"],
    "stocks": {"universe": "Official current Nasdaq/NYSE/NYSE American common stocks",
               "liquidity_top": 500, "price_min": 10, "adv_sessions": 63,
               "lookback_closes": 253, "vol_sessions": 63, "max_annual_vol": .8,
               "jump_up": .5, "jump_down": -.6, "momentum_lookback": 252,
               "momentum_skip": 21, "holdings": 50, "buffer_rank": 100,
               "satellite_weight_per_name": .004, "SPY_core_weight": .8},
    "etfs": {"risk": model.ETF_RISK, "hurdle_and_fallback": "BIL",
             "holdings": 3, "lookback_closes": 253, "momentum_skip": 21, "momentum_lookback": 252},
    "rebalance": "Last exchange-session close each month; persisted targets at the next future open.",
    "costs": "Existing stock ADV20 tiers: 5/10/25/50bp per side; ETFs 5bp per side.",
    "marks": "Chained Yahoo adjusted-return synthetic units, fractional, not broker shares/dividend accounting.",
    "failure_policy": "Required held/target/ETF data fails atomically. Missing raw universe names disclosed; no candidate replacement hidden.",
    "horizon": "6-month review, 12-month observation without parameter tuning.",
    "risk": "Paper only; no proven edge, survivor/free-data bias; no tax, broker or live orders.",
}
ETF_SYMBOLS = [*model.ETF_RISK, "BIL"]
# Approved post-freeze code amendments (operational only); see india_forward_paper.AMENDMENTS for the mechanism.
AMENDMENTS = (
    {"id": 1, "version": "20261108T181106-6633ad399979",
     "approved": "2026-11-14, by the user via the coordinating chat",
     "changed_files": ["us_forward_paper.py"],
     "from_code_sha256": {"us_forward_paper.py": "c7f535c05427d83a2013adfcaf297a1da0190f5fb116a0f474fad73305daacf8"},
     "reason": "A run that misses a completed U.S. session lost that session's row forever (marks were chained "
               "across the gap) and a missed month-end signal day silently skipped that month's rebalance.",
     "change": "Catch-up: each run processes every completed, unrecorded post-freeze session in date order, each "
               "with adjusted histories and the liquidity universe truncated to that session. An order that existed "
               "before a missed session's open still fills at that open. A month-end signal reached only by catch-up "
               "is computed from that close but saved now and fills at the first U.S. open after it is saved (never "
               "a backdated fill). A session whose SPY, held, filled-target or (signal day) ETF bars are missing "
               "returns waiting_for_data and stops. Strategy rules, parameters, accounts unchanged."},
)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text + "\n", encoding="utf-8")
    temporary.replace(path)


def connect(directory):
    db = sqlite3.connect(directory / "ledger.sqlite", timeout=30)
    db.execute("PRAGMA synchronous=FULL")
    db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), json TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS days (date TEXT PRIMARY KEY, json TEXT NOT NULL)")
    return db


def fingerprint(config, sources):
    hashes = {name: hashlib.sha256(body).hexdigest() for name, body in sorted(sources.items())}
    return hashlib.sha256(canonical({"config": config, "code": hashes})).hexdigest(), hashes


def code_sources():
    pending, sources = [Path(__file__).resolve()], {}
    while pending:
        path = pending.pop()
        if path.name in sources:
            continue
        body = path.read_bytes()
        sources[path.name] = body
        for node in ast.walk(ast.parse(body)):
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            for name in names:
                child = ROOT / (name.split(".")[0] + ".py")
                if child.exists():
                    pending.append(child)
    return sources


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def parse_calendar(html):
    parser = TableRows()
    parser.feed(html)
    years, holidays = None, {}
    for row in parser.rows:
        if row and row[0] == "Holiday":
            years = [int(value) for value in row[1:] if value.isdigit()]
            continue
        if not years or len(row) != len(years) + 1:
            continue
        for year, value in zip(years, row[1:]):
            match = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})", value)
            if match:
                day = datetime.strptime(f"{match[1]} {match[2]} {year}", "%B %d %Y").date()
                holidays[str(day)] = row[0]
    if not years or not holidays or any(sum(day.startswith(str(year)) for day in holidays) < 9 for year in years):
        raise ValueError("NYSE holiday table unavailable or incomplete; refusing a guessed calendar.")
    early = {}
    text = re.sub(r"<[^>]+>", " ", html)
    text = " ".join(text.split())
    for year in years:
        thanksgiving = next((pd.Timestamp(day).date() for day, name in holidays.items()
                             if day.startswith(str(year)) and "Thanksgiving" in name), None)
        if thanksgiving is None:
            raise ValueError("NYSE Thanksgiving holiday missing; incomplete calendar.")
        early[str(thanksgiving + timedelta(days=1))] = "13:00"
        # NYSE explicitly publishes July 3 2028 and December 24 2026.
        for day in (f"{year}-07-03", f"{year}-12-24"):
            if day in ("2028-07-03", "2026-12-24"):
                label = "July 3, 2028" if day == "2028-07-03" else "December 24, 2026"
                if label not in text:
                    raise ValueError(f"NYSE early-close declaration missing: {label}.")
                early[day] = "13:00"
    return {"years": years, "holidays": holidays, "early_closes": early, "source": CALENDAR_URL}


def calendar_snapshot(now):
    path = OUTPUT / "calendars" / f"{now.astimezone(IST).date()}.json"
    if path.exists():
        envelope = json.loads(path.read_text())
    else:
        with urllib.request.urlopen(urllib.request.Request(CALENDAR_URL, headers={"User-Agent": "Mozilla/5.0"}),
                                    timeout=25) as response:
            html = response.read().decode()
        envelope = {"calendar": parse_calendar(html), "fetched_at_ist": now.astimezone(IST).isoformat(),
                    "html_sha256": hashlib.sha256(html.encode()).hexdigest()}
        atomic_text(OUTPUT / "calendars" / f"{now.astimezone(IST).date()}.html", html)
        envelope["sha256"] = hashlib.sha256(canonical(envelope["calendar"])).hexdigest()
        atomic_text(path, json.dumps(envelope, indent=2))
    if hashlib.sha256(canonical(envelope["calendar"])).hexdigest() != envelope["sha256"]:
        raise ValueError("Calendar checksum mismatch.")
    return envelope["calendar"], envelope


def hours(day, calendar):
    if day.year not in calendar["years"]:
        raise ValueError(f"Official NYSE calendar does not cover {day.year}.")
    if day.weekday() >= 5 or str(day) in calendar["holidays"]:
        return None
    return time(9, 30), time.fromisoformat(calendar["early_closes"].get(str(day), "16:00"))


def next_session(day, calendar):
    for offset in range(1, 16):
        candidate = day + timedelta(days=offset)
        if hours(candidate, calendar):
            return candidate
    raise ValueError("No next known U.S. trading session.")


def latest_completed(now, calendar):
    local = now.astimezone(NY)
    for offset in range(16):
        candidate = local.date() - timedelta(days=offset)
        session = hours(candidate, calendar)
        if session and now >= datetime.combine(candidate, session[1], NY):
            return candidate
    raise ValueError("No completed U.S. session within supported calendar.")


def future_open(now, calendar):
    local = now.astimezone(NY)
    session = hours(local.date(), calendar)
    if session and local.time() < session[0]:
        return local.date()
    return next_session(local.date(), calendar)


def is_month_end(day, calendar):
    return next_session(day, calendar).month != day.month


def fetch_adjusted(symbol, cutoff, now):
    path = CACHE / "adjusted" / (hashlib.sha256(symbol.encode()).hexdigest()[:20] + ".json.gz")
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as file:
            envelope = json.load(file)
        frame, source = decode_adjusted(envelope, cutoff)
        if (cutoff in frame.index and np.isfinite(frame.at[cutoff, "AdjustedClose"])
                and datetime.fromisoformat(envelope["fetched_at_utc"]) >= datetime.combine(cutoff.date(), time(16), NY)):
            return frame, source
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(scan._yahoo_symbol(symbol), safe='')}?range=5y&interval=1d&events=div%2Csplits")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as response:
                payload = json.load(response)["chart"]
            if payload.get("error") or not payload.get("result"):
                raise ValueError(f"Yahoo chart error for {symbol}: {payload.get('error')}")
            envelope = {"symbol": symbol, "url": url, "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
                        "result": payload["result"][0]}
            frame, source = decode_adjusted(envelope, cutoff)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            with gzip.open(temporary, "wt", encoding="utf-8") as file:
                json.dump(envelope, file)
            temporary.replace(path)
            clock.sleep(.1)
            return frame, source
        except (OSError, ValueError, KeyError, TypeError):
            if attempt == 2:
                raise
            clock.sleep(2 ** attempt)


def decode_adjusted(envelope, cutoff):
    result = envelope["result"]
    if result.get("meta", {}).get("dataGranularity") != "1d":
        raise ValueError("Non-daily adjusted prices.")
    quote = result["indicators"]["quote"][0]
    adjusted = result["indicators"]["adjclose"][0]["adjclose"]
    index = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(NY).normalize().tz_localize(None)
    frame = pd.DataFrame({"Open": quote["open"], "Close": quote["close"],
                          "Volume": quote["volume"], "AdjustedClose": adjusted}, index=index).sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")].loc[:cutoff]
    invalid = frame[["Open", "Close", "AdjustedClose"]].le(0)
    invalid_count = int(invalid.sum().sum())
    frame[invalid.columns] = frame[invalid.columns].mask(invalid)
    corrected, corrections = adjust_verified_splits(frame[["Open", "Close", "Volume"]],
                                                    result.get("events", {}).get("splits", {}))
    adjusted = frame.AdjustedClose.copy()
    for correction in corrections:
        day = pd.Timestamp(correction["date"])
        pos = frame.index.get_loc(day)
        factor = correction["price_factor"]
        if .7 <= adjusted.iloc[pos] / adjusted.iloc[pos - 1] / factor <= 1.3:
            adjusted.loc[:frame.index[pos - 1]] *= factor
    frame = corrected.assign(AdjustedClose=adjusted, AdjustedOpen=corrected.Open * adjusted / corrected.Close)
    return frame, {"url": envelope["url"], "fetched_at_utc": envelope["fetched_at_utc"],
                   "sha256": hashlib.sha256(frame.to_csv().encode()).hexdigest(),
                   "invalid_price_cells": invalid_count, "split_corrections": corrections}


def raw_universe(now, cutoff):
    directory = CACHE / "universe" / str(cutoff.date())
    urls = {
        "nasdaq": "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
        "other": "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
    }
    texts = {}
    for name, url in urls.items():
        path = directory / f"{name}.txt"
        if not path.exists():
            atomic_text(path, scan._download_text(url))
        texts[name] = path.read_text()
    universe, counts = scan.build_universe(texts["nasdaq"], texts["other"])
    histories, failures = {}, []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for index, (item, prices, error, _) in enumerate(pool.map(lambda item: scan._prepare_symbol(item, now, False), universe), 1):
            if error:
                failures.append({"symbol": item["symbol"], "error": error})
            elif cutoff not in prices.index:
                failures.append({"symbol": item["symbol"], "error": "Missing latest completed session; omitted from liquidity rank."})
            else:
                histories[item["symbol"]] = prices.loc[:cutoff]
            if index % 500 == 0 or index == len(universe):
                print(f"U.S. liquidity histories {index}/{len(universe)}, failures {len(failures)}", flush=True)
    scan._write_csv(directory / "failures.csv", failures, ["symbol", "error"])
    if not histories:
        raise ValueError("No current U.S. liquidity histories.")
    return histories, failures, {"counts": counts, "sources": urls,
                                "sha256": {name: hashlib.sha256(text.encode()).hexdigest() for name, text in texts.items()}}


def bundle(now, cutoff, selection, required=()):
    histories, sources, issues = {}, {}, []
    stock_features = None
    selected_candidates = []
    provenance = {}
    if selection:
        raw, failures, provenance = raw_universe(now, cutoff)
        issues.extend(f"Liquidity universe missing {row['symbol']}: {row['error']}" for row in failures)
        if failures:
            issues.append("Current available listings rank excludes disclosed missing raw histories; not a verified complete universe.")
        prices = pd.DataFrame({symbol: frame.Close for symbol, frame in raw.items()})
        volumes = pd.DataFrame({symbol: frame.Volume for symbol, frame in raw.items()})
        adv = (prices * volumes).rolling(63, min_periods=63).mean()
        selected_candidates = list(adv.loc[cutoff].loc[prices.loc[cutoff].ge(10) & adv.loc[cutoff].notna()]
                                   .sort_values(ascending=False, kind="stable").head(500).index)
    needed = sorted(set(ETF_SYMBOLS) | set(required) | set(selected_candidates))
    def one(symbol):
        try:
            frame, source = fetch_adjusted(symbol, cutoff, now)
            return symbol, frame, source, None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return symbol, None, None, f"{type(exc).__name__}: {exc}"
    with ThreadPoolExecutor(max_workers=4) as pool:
        for index, (symbol, frame, source, error) in enumerate(pool.map(one, needed), 1):
            if error:
                raise ValueError(f"Required top-liquidity/ETF/held history failed {symbol}: {error}; no silent replacement.")
            histories[symbol], sources[symbol] = frame, source
            if index % 100 == 0 or index == len(needed):
                print(f"U.S. adjusted histories {index}/{len(needed)}", flush=True)
    calendar = histories["SPY"].index
    if cutoff not in calendar or not np.isfinite(histories["SPY"].at[cutoff, "AdjustedClose"]):
        raise ValueError("SPY completed close unavailable.")
    if selection:
        adjusted = pd.DataFrame({symbol: histories[symbol].AdjustedClose.reindex(calendar) for symbol in selected_candidates})
        raw_prices = prices.reindex(index=calendar, columns=selected_candidates)
        raw_volumes = volumes.reindex(index=calendar, columns=selected_candidates)
        flags = model.unresolved_flags(calendar, selected_candidates)
        refreshed = pd.DataFrame({symbol: histories[symbol].Close.reindex(calendar) for symbol in selected_candidates})
        returns = refreshed.pct_change(fill_method=None)
        flags |= returns.gt(.5) | returns.lt(-.6)
        stock_features = model.stock_features(adjusted, raw_prices, raw_volumes, flags)
    return {"date": str(cutoff.date()), "histories": histories, "sources": sources,
            "stock_features": stock_features, "issues": issues, "universe": provenance}


def accounts():
    return {name: {"cash": 100_000., "equity": 100_000., "high": 100_000.,
                   "units": {}, "marks": {}} for name in DESIGNS["accounts"]}


def pending_targets(state, data, now, calendar, initial=False):
    cutoff = pd.Timestamp(data["date"])
    rank, counts = model.liquid_rank(data["stock_features"], cutoff)
    incumbents = [symbol for symbol in state["accounts"]["core80_satellite20"]["units"] if symbol != "SPY"]
    selected = model.buffered_holdings(rank, incumbents)
    stocks = {symbol: .004 for symbol in selected}
    stocks["SPY"] = stocks.get("SPY", 0.) + .8
    closes = pd.DataFrame({symbol: data["histories"][symbol].AdjustedClose for symbol in ETF_SYMBOLS}).loc[:cutoff]
    values = (closes.shift(21) / closes.shift(252) - 1).loc[cutoff]
    values = values.where(closes.notna().rolling(253, min_periods=253).sum().eq(253).loc[cutoff])
    weights = {"core80_satellite20": stocks}
    issues = []
    if not np.isfinite(values["BIL"]):
        if initial:
            raise ValueError("Defensive BIL warmup missing; common initial freeze blocked.")
        issues.append("ETF monthly rebalance skipped: BIL has no complete momentum warmup.")
    else:
        weights["etf_dual_momentum"] = model.dual_weights(values)
    if initial:
        weights["SPY_buy_hold"] = {"SPY": 1.}
    involved = set(symbol for group in weights.values() for symbol in group)
    involved |= {symbol for account in state["accounts"].values() for symbol in account["units"]}
    anchors, rates = {}, {}
    for symbol in involved:
        close = data["histories"][symbol].at[cutoff, "Close"]
        if not np.isfinite(close) or close <= 0:
            raise ValueError(f"Invalid signal-close anchor {symbol}.")
        anchors[symbol] = float(close)
        if symbol in ETF_SYMBOLS:
            rates[symbol] = .0005
        else:
            feature = data["stock_features"]["adv20"]
            adv = feature.at[cutoff, symbol] if symbol in feature else np.nan
            rates[symbol] = .0005 if adv >= 1e8 else .001 if adv >= 2.5e7 else .0025 if adv >= 5e6 else .005
            if not np.isfinite(adv):
                issues.append(f"{symbol}: unavailable prior ADV20; conservative 50bp exit cost.")
    return {"signal_date": data["date"], "created_at_ist": now.astimezone(IST).isoformat(),
            "fill_date": str(future_open(now, calendar)), "weights": weights,
            "anchors": anchors, "cost_rates": rates, "filter_counts": counts, "initial": initial}, issues


def advance(state, data, now, calendar):
    result = copy.deepcopy(state)
    cutoff = pd.Timestamp(data["date"]).date()
    if cutoff != latest_completed(now, calendar):
        raise ValueError("Not the latest completed exchange session.")
    if datetime.combine(cutoff, hours(cutoff, calendar)[0], NY) <= datetime.fromisoformat(result["freeze_at_ist"]):
        raise ValueError("No backdating before the actual freeze timestamp.")
    if result.get("last_date") and data["date"] <= result["last_date"]:
        raise ValueError("Duplicate or historical session.")
    pending, issues, trades = result["pending"], list(data["issues"]), []
    if result.get("last_date") and str(next_session(pd.Timestamp(result["last_date"]).date(), calendar)) != data["date"]:
        issues.append("Missed session marks chained across the gap; no retrospective trades.")
    if pending and pending["fill_date"] < data["date"]:
        issues.append(f"Expired missed-open targets {pending['fill_date']}; no backdated fills.")
        result["pending"] = pending = None
    fill_today = pending and pending["fill_date"] == data["date"]
    if fill_today and datetime.fromisoformat(pending["created_at_ist"]) >= datetime.combine(cutoff, hours(cutoff, calendar)[0], NY):
        raise ValueError("Targets were not persisted before the open.")
    daily = []
    for name, account in result["accounts"].items():
        targets = pending["weights"].get(name) if fill_today else None
        involved = set(account["units"]) | set(targets or {})
        marks, opens = {}, {}
        for symbol in involved:
            frame = data["histories"].get(symbol)
            if frame is None or pd.Timestamp(cutoff) not in frame.index:
                raise ValueError(f"Required held/target history missing {symbol}.")
            anchor_date = result["last_date"] if symbol in account["units"] else pending["signal_date"]
            anchor = account["marks"][symbol] if symbol in account["units"] else pending["anchors"][symbol]
            denominator = frame.at[pd.Timestamp(anchor_date), "AdjustedClose"]
            close, opening = frame.at[pd.Timestamp(cutoff), "AdjustedClose"], frame.at[pd.Timestamp(cutoff), "AdjustedOpen"]
            if not np.isfinite(denominator) or denominator <= 0 or not np.isfinite(close) or close <= 0:
                raise ValueError(f"Missing required adjusted mark {symbol}.")
            marks[symbol] = float(anchor * close / denominator)
            opens[symbol] = float(anchor * opening / denominator)
            if targets is not None and (not np.isfinite(opens[symbol]) or opens[symbol] <= 0):
                raise ValueError(f"Missing next-open fill {symbol}; all accounts unchanged.")
        fee, turnover = 0., 0.
        before = dict(account["units"])
        if targets is not None:
            account["cash"], account["units"], fee, turnover, fills = _execute_weights(
                account["cash"], account["units"], targets, opens, account["marks"], pending["cost_rates"])
            for fill in fills:
                fill["quantity"] = abs(account["units"].get(fill["symbol"], 0.) - before.get(fill["symbol"], 0.))
                trades.append({"account": name, "date": data["date"], "signal_date": pending["signal_date"], **fill})
            if not result.get("start_date"):
                result["start_date"] = data["date"]
        previous = account["equity"]
        account["marks"] = {symbol: marks[symbol] for symbol in account["units"]}
        value = sum(quantity * account["marks"][symbol] for symbol, quantity in account["units"].items())
        account["equity"] = value + account["cash"]
        account["high"] = max(account["high"], account["equity"])
        if account["cash"] < -1e-6 or account["equity"] <= 0:
            raise ValueError("Cash-funded long-only invariant failed.")
        daily.append({"date": data["date"], "account": name, "equity_usd": account["equity"],
                      "return_since_start_percent": (account["equity"] / 100_000 - 1) * 100,
                      "excess_vs_spy_percentage_points": 0., "daily_return_percent": (account["equity"] / previous - 1) * 100,
                      "drawdown_percent": (account["equity"] / account["high"] - 1) * 100,
                      "holdings_count": len(account["units"]), "cash_usd": account["cash"], "fees_usd": fee,
                      "turnover": turnover, "holdings_changed": sum(abs(account["units"].get(s, 0.) - before.get(s, 0.)) > 1e-9
                                                                for s in set(before) | set(account["units"]))})
    benchmark = next(row["return_since_start_percent"] for row in daily if row["account"] == "SPY_buy_hold")
    for row in daily:
        row["excess_vs_spy_percentage_points"] = row["return_since_start_percent"] - benchmark
    if fill_today:
        result["pending"] = None
    rebalance = is_month_end(cutoff, calendar)
    if rebalance or not result.get("start_date"):
        result["pending"], extra = pending_targets(result, data, now, calendar, initial=not result.get("start_date"))
        issues.extend(extra)
    result["last_date"] = data["date"]
    return result, {"date": data["date"], "reported_at_ist": now.astimezone(IST).isoformat(),
                    "daily": daily, "trades": trades, "issues": issues, "rebalance_day": rebalance,
                    "pending": result["pending"], "sources": data["sources"], "universe": data["universe"]}


def export(db, directory, manifest):
    records = [json.loads(row[0]) for row in db.execute("SELECT json FROM days ORDER BY date")]
    for record in records:
        lines = [f"# U.S. forward paper: {record['date']} exchange session", "",
                 f"Reported {record['reported_at_ist']}; version `{manifest['version']}`.",
                 "Synthetic adjusted-return paper accounts; no proven edge or broker orders.", "",
                 "| Account | Equity USD | Return | Excess vs SPY | Drawdown | Holdings |",
                 "|---|---:|---:|---:|---:|---:|"]
        for row in record["daily"]:
            lines.append(f"| {row['account']} | {row['equity_usd']:,.2f} | {row['return_since_start_percent']:.2f}% | "
                         f"{row['excess_vs_spy_percentage_points']:.2f}pp | {row['drawdown_percent']:.2f}% | {row['holdings_count']} |")
        lines.extend(["", "Pending future targets: " + json.dumps(record["pending"], sort_keys=True),
                      "", "Data issues: " + ("; ".join(record["issues"]) or "none reported"),
                      "", f"Monthly signal day: {record['rebalance_day']}"])
        text = "\n".join(lines)
        atomic_text(directory / "reports" / f"{record['date']}.md", text)
        atomic_text(OUTPUT / "reports" / f"{record['date']}.md", text)
    import csv
    import io
    for name, rows, defaults in (
        ("daily.csv", [row for record in records for row in record["daily"]], ["date", "account", "equity_usd"]),
        ("trades.csv", [row for record in records for row in record["trades"]], ["date", "account", "symbol", "action"]),
    ):
        stream = io.StringIO()
        fields = list(dict.fromkeys(key for row in rows for key in row)) if rows else defaults
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)
        atomic_text(directory / name, stream.getvalue().rstrip())
        if name == "daily.csv":
            atomic_text(OUTPUT / "cumulative.csv", stream.getvalue().rstrip())
    state = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
    atomic_text(directory / "state.json", json.dumps(state, indent=2))


def freeze(new_version=False):
    if (OUTPUT / "active.json").exists() and not new_version:
        raise ValueError("Active forward ledger exists; cannot reset it.")
    previous_version = None
    if (OUTPUT / "active.json").exists():
        previous_version = json.loads((OUTPUT / "active.json").read_text())["version"]
        previous_dir = OUTPUT / "versions" / previous_version
        with connect(previous_dir) as db:
            previous_state = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
            if previous_state["start_date"] or db.execute("SELECT 1 FROM days LIMIT 1").fetchone():
                raise ValueError("Refusing to supersede a U.S. version after it has recorded fills or daily marks.")
    now = datetime.now(timezone.utc)
    calendar, calendar_source = calendar_snapshot(now)
    cutoff = latest_completed(now, calendar)
    data = bundle(now, pd.Timestamp(cutoff), True)
    now = datetime.now(timezone.utc)
    config = {**DESIGNS, "freeze_at_ist": now.astimezone(IST).isoformat(), "decision_close": str(cutoff)}
    sources = code_sources()
    digest, hashes = fingerprint(config, sources)
    version = now.astimezone(IST).strftime("%Y%m%dT%H%M%S") + "-" + digest[:12]
    state = {"freeze_at_ist": config["freeze_at_ist"], "accounts": accounts(),
             "last_date": None, "start_date": None, "pending": None}
    state["pending"], issues = pending_targets(state, data, now, calendar, True)
    issues = [*data["issues"], *issues]
    manifest = {"version": version, "config": config, "sha256_config_and_code": digest,
                "code_sha256": hashes, "initial_sources": data["sources"], "initial_universe": data["universe"],
                "initial_calendar": calendar_source, "issues": issues}
    directory = OUTPUT / "versions" / version
    directory.mkdir(parents=True, exist_ok=False)
    for name, body in sources.items():
        destination = directory / "code" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
    atomic_text(directory / "manifest.json", json.dumps(manifest, indent=2))
    with connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state, allow_nan=False),))
    atomic_text(OUTPUT / "active.json", json.dumps({"version": version}))
    with connect(directory) as db:
        export(db, directory, manifest)
    if previous_version:
        superseded_path = OUTPUT / "superseded.json"
        superseded = json.loads(superseded_path.read_text()) if superseded_path.exists() else {}
        superseded[previous_version] = {
            "status": "superseded",
            "superseded_by": version,
            "reason": "India V2 changed shared-module bytes included in the prior U.S. freeze hash. "
                      "The prior version had no fills; U.S. V2 preserves its rules and starts fresh accounts "
                      "with a U.S.-only dependency hash.",
            "superseded_at_ist": config["freeze_at_ist"],
        }
        atomic_text(superseded_path, json.dumps(superseded, indent=2))
    atomic_text(OUTPUT / "reports" / f"{now.astimezone(IST).date()}.md",
                f"# U.S. forward freeze\n\nVersion `{version}`; SHA256 `{digest}`.\n\n"
                f"Three USD100,000 cash accounts; no fills. Decision close {cutoff}; first pending fill "
                f"{state['pending']['fill_date']} U.S. open. Freeze {config['freeze_at_ist']}.\n\n"
                "Data issues: " + ("; ".join(issues) or "none reported") + "\n\nNo proven edge; paper only.")
    return {"status": "frozen", "version": version, "sha256": digest,
            "first_fill": state["pending"]["fill_date"], "issues": issues}


class DataNotReady(Exception):
    """A completed session's data is not (yet) complete; nothing is written for it or any later session."""


AMENDMENT_PINS = ROOT / "forward_amendment_pins.json"


def approved_pin(version, entry_id):
    """Exact approved destination fingerprint for an amendment (config+code digest and per-file code hashes).

    Kept in a separate, reviewed JSON file because a source file cannot contain its own hash. Without a matching
    pin an amendment is never accepted, so extra edits inside an approved file (or config edits) are refused.
    """
    pins = json.loads(AMENDMENT_PINS.read_text()) if AMENDMENT_PINS.exists() else {}
    return pins.get(f"{version}/{entry_id}")


def accepted_record(manifest):
    recorded = manifest.get("amendments", [])
    return recorded[-1] if recorded else manifest


def pending_amendment(manifest, version, hashes, digest, amendments=None):
    previous = accepted_record(manifest)["code_sha256"]
    changed = {name for name in hashes if hashes[name] != previous.get(name)} | (set(previous) - set(hashes))
    for entry in AMENDMENTS if amendments is None else amendments:
        if (entry["id"] == len(manifest.get("amendments", [])) + 1 and entry["version"] == version
                and set(hashes) == set(previous) and changed == set(entry["changed_files"])
                and all(previous.get(name) == value for name, value in entry["from_code_sha256"].items())
                and (pin := approved_pin(version, entry["id"])) is not None
                and pin["sha256_config_and_code"] == digest and pin["code_sha256"] == hashes):
            return entry
    return None


def verify_code(directory, version, manifest):
    sources = code_sources()
    digest, hashes = fingerprint(manifest["config"], sources)
    accepted = accepted_record(manifest)
    if digest == accepted["sha256_config_and_code"] and hashes == accepted["code_sha256"]:
        return manifest, None
    entry = pending_amendment(manifest, version, hashes, digest)
    if entry is None:
        raise ValueError("Frozen config/code changed; separately authorized new ledgers or a pinned, approved "
                         "amendment required.")
    folder = directory / "amendments" / str(entry["id"]) / "code"
    for name, body in sources.items():
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(body)
    record = {**entry, "recorded_at_ist": datetime.now(IST).isoformat(), "sha256_config_and_code": digest,
              "code_sha256": hashes, "previous_sha256_config_and_code": accepted["sha256_config_and_code"],
              "config_unchanged": True, "archived_code": folder.relative_to(directory).as_posix()}
    manifest = {**manifest, "amendments": [*manifest.get("amendments", []), record]}
    atomic_text(directory / "manifest.json", json.dumps(manifest, indent=2))
    return manifest, record


def completed_sessions_after(state, now, calendar):
    """Unrecorded completed post-freeze sessions, oldest first (U.S. exchange dates)."""
    freeze_at = datetime.fromisoformat(state["freeze_at_ist"])
    day = (pd.Timestamp(state["last_date"]).date() + timedelta(days=1) if state.get("last_date")
           else freeze_at.astimezone(NY).date())
    last, out = latest_completed(now, calendar), []
    while day <= last:
        session = hours(day, calendar)
        if session and datetime.combine(day, session[0], NY) > freeze_at:
            out.append(day)
        day += timedelta(days=1)
    return out


def readiness(data, state, day, calendar):
    cutoff = pd.Timestamp(day)
    pending = state.get("pending")
    fills = bool(pending and pending["fill_date"] == str(day))
    needed = {symbol: ("AdjustedClose", "Close") for account in state["accounts"].values()
              for symbol in account["units"]}
    needed["SPY"] = ("AdjustedClose", "Close")
    if fills:
        needed.update({symbol: ("AdjustedClose", "Close", "AdjustedOpen")
                       for weights in pending["weights"].values() for symbol in weights})
    if is_month_end(day, calendar):
        needed.update({symbol: needed.get(symbol, ("AdjustedClose", "Close")) for symbol in ETF_SYMBOLS})

    def usable(symbol, fields):
        frame = data["histories"].get(symbol)
        return (frame is not None and cutoff in frame.index
                and all(np.isfinite(frame.at[cutoff, field]) and frame.at[cutoff, field] > 0 for field in fields))

    missing = sorted(symbol for symbol, fields in needed.items() if not usable(symbol, fields))
    return (f"No usable {day} provider bar for {', '.join(missing[:5])} ({len(missing)} symbols)."
            if missing else None)


def finalize_new_orders(db, state, records, now, fill_date, decisions=None):
    """Stamp orders created in this run at commit time and give them the first open after that (no backdating).

    Called immediately before the run's single commit, so an order can never fill at an open that began
    before it was durably saved.
    """
    pending = state.get("pending")
    signal_days = {record["date"] for record in records}
    if not pending or pending.get("signal_date") not in signal_days:
        return
    saved = max(now, datetime.now(timezone.utc))
    before = pending.get("fill_date")
    pending["created_at_ist"] = saved.astimezone(IST).isoformat()
    fill = fill_date(pd.Timestamp(pending["signal_date"]).date(), saved)
    pending["fill_date"] = str(fill) if fill else None
    for decision in decisions or []:
        if decision.get("signal_date") == pending["signal_date"]:
            decision["fill_date"] = pending["fill_date"]
    for record in records:
        if (record.get("pending") or {}).get("signal_date") == pending["signal_date"]:
            record["pending"] = pending
            if record["date"] == pending["signal_date"] and pending["fill_date"] != before:
                record["issues"].append(f"Order timestamp finalized at commit {pending['created_at_ist']}; "
                                        f"fills at the {pending['fill_date']} open.")
            db.execute("UPDATE days SET json=? WHERE date=?", (json.dumps(record, allow_nan=False), record["date"]))
    db.execute("UPDATE state SET json=? WHERE id=1", (json.dumps(state, allow_nan=False),))


def run(now=None):
    now = now or datetime.now(timezone.utc)
    active = json.loads((OUTPUT / "active.json").read_text())
    directory = OUTPUT / "versions" / active["version"]
    calendar, _ = calendar_snapshot(now)
    cutoff = latest_completed(now, calendar)
    with connect(directory) as db:
        db.execute("BEGIN IMMEDIATE")
        manifest, amendment = verify_code(directory, active["version"],
                                          json.loads((directory / "manifest.json").read_text()))
        extra = {"amendment_recorded": amendment["id"]} if amendment else {}
        state = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
        if datetime.combine(cutoff, hours(cutoff, calendar)[0], NY) <= datetime.fromisoformat(state["freeze_at_ist"]):
            return {"status": "skip", "reason": "No completed post-freeze session.", "date": str(cutoff), **extra}
        sessions = completed_sessions_after(state, now, calendar)
        if not sessions:
            export(db, directory, manifest)
            return {"status": "already_recorded", "date": str(cutoff), **extra}
        processed, waiting = [], None
        for day in sessions:
            live = day == cutoff
            close = datetime.combine(day, hours(day, calendar)[1], NY)
            as_of = now if live else close + timedelta(minutes=1)
            required = {symbol for account in state["accounts"].values() for symbol in account["units"]}
            if state["pending"]:
                required |= {symbol for weights in state["pending"]["weights"].values() for symbol in weights}
            initial_needs_new_target = (not state["start_date"] and
                                       (not state["pending"] or state["pending"]["fill_date"] < str(day)))
            selection = initial_needs_new_target or is_month_end(day, calendar)
            try:
                try:
                    data = bundle(now, pd.Timestamp(day), selection, required)
                except ValueError as exc:
                    if "SPY completed close unavailable" in str(exc):
                        raise DataNotReady(f"{day}: {exc}") from exc
                    raise
                reason = readiness(data, state, day, calendar)
                if reason:
                    raise DataNotReady(reason)
            except DataNotReady as exc:
                waiting = {"date": str(day), "reason": str(exc)}
                break
            before = state["pending"]
            state, record = advance(state, data, as_of, calendar)
            new = state["pending"] if state["pending"] and state["pending"]["signal_date"] == str(day) else None
            if new and before and before["fill_date"] > str(day):
                record["issues"].append(f"Unfilled targets from signal {before['signal_date']} superseded by this "
                                        "newer signal (catch-up spanned two signal days).")
            if not live:
                saved = max(now, datetime.now(timezone.utc))
                record["catch_up"] = {"as_of_ist": as_of.astimezone(IST).isoformat(),
                                      "recorded_at_ist": saved.astimezone(IST).isoformat()}
                if new:
                    new["created_at_ist"] = saved.astimezone(IST).isoformat()
                    new["fill_date"] = str(future_open(saved, calendar))
                    record["issues"].append(f"Catch-up signal from the {day} close; targets saved "
                                            f"{new['created_at_ist']} fill at the {new['fill_date']} U.S. open "
                                            "(never at a past open).")
            db.execute("INSERT INTO days VALUES(?,?)", (record["date"], json.dumps(record, allow_nan=False)))
            db.execute("UPDATE state SET json=? WHERE id=1", (json.dumps(state, allow_nan=False),))
            processed.append(record)
        finalize_new_orders(db, state, processed, now, lambda day, saved: future_open(saved, calendar))
        db.commit()  # One transaction: the write lock is held for the whole catch-up (no interleaved runner).
        export(db, directory, manifest)
    if not processed:
        return {"status": "waiting_for_data", **waiting, "written": False, **extra}
    last = processed[-1]
    outcome = {"status": "updated", "date": last["date"], "issues": last["issues"],
               "rebalance_day": last["rebalance_day"], "daily": last["daily"], **extra}
    if len(processed) > 1 or "catch_up" in last:
        outcome["sessions_recorded"] = [record["date"] for record in processed]
    if waiting:
        outcome["waiting_for_data"] = waiting
    return outcome


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freeze", action="store_true")
    parser.add_argument("--new-version", action="store_true")
    args = parser.parse_args()
    if args.new_version and not args.freeze:
        parser.error("--new-version requires --freeze")
    try:
        print(json.dumps(freeze(args.new_version) if args.freeze else run(), indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
        atomic_text(OUTPUT / "errors" / f"{datetime.now(IST):%Y-%m-%dT%H%M%S}.json",
                    json.dumps({"error": f"{type(exc).__name__}: {exc}", "paper_only": True}))
        print(f"U.S. forward paper failed: {exc}", file=sys.stderr)
        sys.exit(1)
