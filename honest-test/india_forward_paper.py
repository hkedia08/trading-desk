"""Immutable, paper-only Indian forward accounts. No broker or real orders."""

import argparse
import ast
import copy
import csv
import hashlib
import io
import json
import re
import shutil
import sqlite3
import sys
import urllib.request
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import india_market_scan as scan
import india_momentum as model
from momentum_improvements import buffered_holdings


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "india-forward"
HOLIDAYS_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
SPECIAL = {
    "2026-11-08": {
        "open": "14:20", "close": "16:15",
        "source": "https://nsearchives.nseindia.com/content/circulars/CMTR76941.pdf",
    },
}
DESIGNS = {
    "schema_version": 2,
    "version_label": "v2",
    "basis": "total_return_proxy",
    "capital_inr_per_account": 1_000_000,
    "accounts": ["stock_momentum", "etf_dual_momentum", "NIFTYBEES_buy_hold"],
    "stocks": {"top_liquidity": 200, "adv_sessions": 63, "min_price": 50,
               "vol_sessions": 63, "max_annual_vol": .8, "lookback": 253,
               "jump_up": .5, "jump_down": -.6, "momentum_skip": 21,
               "momentum_lookback": 252, "holdings": 30, "buffer_rank": 60},
    "etfs": {"risk": model.ETF_RISK, "hurdle_and_fallback": "LIQUIDBEES",
             "holdings": 3, "median_sessions": 20, "min_median_value_inr": 10_000_000,
             "lookback": 253, "momentum_skip": 21, "momentum_lookback": 252},
    "rebalance": "Last official trading-session close of each calendar month; next session open.",
    "initial": "Freeze using latest completed close; all three accounts first fill at the same future session open.",
    "costs": "Unchanged india_momentum.trade_cost/execute; frozen source contains exact rates.",
    "marks": "Chained Yahoo adjusted returns anchored to saved marks; fractional synthetic TR units, not demat units.",
    "missing_data": "Atomic failure for missing required marks/opens; never fabricate trades. Expire missed fills, report gaps.",
    "horizon": "Review at 6 months; continue to 12 months without parameter tuning.",
    "risk": "Paper only. Survivor/free-data bias; no proven edge. Capital-gains taxes excluded.",
    "liquidity_source": "Median official NSE EQ/BE turnover across the latest 63 completed bhavcopies; "
                        "Yahoo adjusted history is required only for the top-200, holdings and ETFs.",
    "failure_policy": "Non-required scan failures are reported but do not block. Required Yahoo failures attempt "
                      "NSE archive fallback; raw-only NSE history cannot replace adjusted total-return history.",
}


CATCH_UP_AS_OF = time(23, 59)
MAX_MISSING_TOP_SHARE = 0.10
# Approved post-freeze code amendments (operational only). Each may change only the listed files, starting from the
# pinned hashes of the currently accepted code; run() records it once in the version manifest with archived code and
# then accepts only the amended hashes. Frozen config, accounts, ledger rows and strategy parameters never change.
AMENDMENTS = (
    {"id": 1, "version": "v2-20261108T172659-0f688cf31e0a",
     "approved": "2026-11-14, by the user via the coordinating chat",
     "changed_files": ["india_forward_paper.py"],
     "from_code_sha256": {"india_forward_paper.py":
                          "ca44533c5a739e550f2c5795a00303026096f5ca56efa530a2012dace9d4978e"},
     "reason": "A run that misses a completed session lost that session's row forever (marks were chained across the "
               "gap) and a missed month-end signal day silently skipped that month's rebalance.",
     "change": "Catch-up: each run processes every completed, unrecorded post-freeze session in date order, each with "
               "data as of that session (official bhavcopies ending that day; Yahoo histories truncated to it; no "
               "market scan). An order that existed before a missed session's open still fills at that open. A "
               "month-end signal reached only by catch-up is computed from that close but saved now and fills at "
               "the first open after it is saved (never a backdated fill). Any session whose bhavcopy, required "
               "closes/opens, ETF closes on a signal day, or more than 10% of top-200 closes on a signal day are "
               "missing returns waiting_for_data and stops (later sessions wait). Strategy rules, parameters, "
               "accounts unchanged."},
)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def code_sources():
    pending, result = [Path(__file__).resolve()], {}
    while pending:
        path = pending.pop()
        if path.name in result:
            continue
        body = path.read_bytes()
        result[path.name] = body
        for node in ast.walk(ast.parse(body)):
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            for name in names:
                dependency = ROOT / (name.split(".")[0] + ".py")
                if dependency.exists():
                    pending.append(dependency)
    return result


def fingerprint(config, sources):
    hashes = {name: hashlib.sha256(body).hexdigest() for name, body in sorted(sources.items())}
    return hashlib.sha256(canonical({"config": config, "code": hashes})).hexdigest(), hashes


def official_calendar(now):
    path = OUTPUT / "calendars" / f"{now.astimezone(scan.IST).date()}.json"
    if path.exists():
        envelope = json.loads(path.read_text())
    else:
        request = urllib.request.Request(HOLIDAYS_URL, headers=scan.HEADERS)
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.load(response)
        envelope = {"source": HOLIDAYS_URL, "fetched_at_ist": now.astimezone(scan.IST).isoformat(),
                    "payload": payload, "sha256": hashlib.sha256(canonical(payload)).hexdigest()}
        atomic_text(path, json.dumps(envelope, indent=2))
    payload = envelope["payload"]
    if hashlib.sha256(canonical(payload)).hexdigest() != envelope["sha256"]:
        raise ValueError("Holiday snapshot checksum mismatch.")
    dates = {datetime.strptime(row["tradingDate"], "%d-%b-%Y").date(): row["description"]
             for row in payload["CM"]}
    if not dates or now.astimezone(scan.IST).year not in {date.year for date in dates}:
        raise ValueError("Official cash-market holiday list does not cover this year; no guessed calendar.")
    return dates, envelope


def session_hours(date, holidays):
    special = SPECIAL.get(str(date))
    if special:
        return time.fromisoformat(special["open"]), time.fromisoformat(special["close"])
    if date.weekday() >= 5 or date in holidays:
        return None
    if date.year not in {day.year for day in holidays}:
        raise ValueError(f"Unknown official holiday year {date.year}.")
    return time(9, 15), time(15, 30)


def next_session(date, holidays):
    for days in range(1, 16):
        candidate = date + timedelta(days=days)
        if session_hours(candidate, holidays):
            return candidate
    raise ValueError("No next verified session in calendar.")


def month_end(date, holidays):
    return next_session(date, holidays).month != date.month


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


def new_accounts():
    return {name: {"cash": float(DESIGNS["capital_inr_per_account"]), "units": {}, "marks": {},
                   "high": float(DESIGNS["capital_inr_per_account"]), "equity": float(DESIGNS["capital_inr_per_account"])}
            for name in DESIGNS["accounts"]}


def official_liquidity(universe, sessions):
    """Median point-in-time NSE traded value; only symbols present in all 63 sessions qualify."""
    ordered = sorted(sessions.items())
    if len(ordered) != 63:
        raise ValueError(f"Expected 63 official bhavcopies, got {len(ordered)}.")
    date, latest = ordered[-1]
    values = {}
    for item in universe:
        symbol = item["symbol"]
        rows = [session[symbol] for _, session in ordered if symbol in session]
        if len(rows) != len(ordered):
            continue
        try:
            close = float(latest[symbol]["CLOSE_PRICE"])
            traded = np.asarray([float(row["TURNOVER_LACS"]) * 100_000 for row in rows])
        except (KeyError, TypeError, ValueError):
            continue
        if np.isfinite(close) and close >= 50 and np.isfinite(traded).all() and (traded >= 0).all():
            values[symbol] = float(np.median(traded))
    ranked = sorted(values, key=lambda symbol: (-values[symbol], symbol))[:200]
    return date, pd.Series(values, dtype=float), ranked


def nse_adjusted_history_fallback(symbol):
    """Reject the NSE provider's raw-only bars rather than mixing incompatible return bases."""
    raise ValueError(f"NSE archive fallback for {symbol} is not feasible: trading_system.data's NSE provider "
                     "supplies unadjusted OHLCV without corporate-action adjustments, not adjusted "
                     "total-return history.")


def resolve_fetch_failures(histories, failures, required_symbols, fallback=nse_adjusted_history_fallback):
    optional, fallback_attempts, required_errors = [], [], []
    for failure in failures:
        symbol = failure["symbol"]
        if symbol not in required_symbols:
            optional.append(failure)
            continue
        attempt = {"symbol": symbol, "yahoo_error": failure["error"], "fallback": "NSE archive"}
        try:
            frame = fallback(symbol)
            if frame is None or frame.empty:
                raise ValueError("NSE archive returned no compatible adjusted history.")
            histories[symbol] = frame
            attempt["status"] = "used"
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            attempt["status"] = "failed"
            attempt["error"] = f"{type(exc).__name__}: {exc}"
            required_errors.append(f"{symbol}: Yahoo failed ({failure['error']}); NSE fallback failed "
                                   f"({attempt['error']}).")
        fallback_attempts.append(attempt)
    if required_errors:
        raise ValueError("Required adjusted history unavailable. " + " ".join(required_errors))
    return optional, fallback_attempts


def data_bundle(now, required_symbols=(), holidays=None, catch_up=False):
    if catch_up:
        # Past session: no live market scan (it would mix in later data); everything below is truncated to `now`.
        summary = {"catch_up": True, "failed_symbols": []}
    else:
        summary = scan.run(refresh=True, now=now, include_current_weekend=True)
    universe, _, _, sessions, provenance = scan.load_official(
        now, include_current_weekend=True, session_count=63)
    decision_date, official_adv63, top_symbols = official_liquidity(universe, sessions)
    if decision_date != max(sessions):
        raise ValueError("Official turnover history is not aligned to the decision session.")
    held = set(required_symbols) - set(model.ETFS)
    stock_symbols = list(dict.fromkeys([*top_symbols, *sorted(held)]))
    required = set(stock_symbols) | set(model.ETFS) | set(required_symbols)
    required_items = [{"symbol": symbol} for symbol in stock_symbols]
    histories, failures, sources = scan.fetch_many(required_items, refresh=False)
    optional_failures, fallback_attempts = resolve_fetch_failures(
        histories, failures, required, nse_adjusted_history_fallback)
    for symbol in sorted(set(model.ETFS) | set(required_symbols)):
        if symbol in histories:
            continue
        try:
            envelope = scan.fetch_history(symbol + ".NS", refresh=False)
            histories[symbol], _ = scan.decode_history(envelope)
            sources[symbol] = {"url": envelope["source_url"],
                               "fetched_at_utc": envelope["fetched_at_utc"],
                               "sha256": hashlib.sha256(histories[symbol].to_csv().encode()).hexdigest()}
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            try:
                histories[symbol] = nse_adjusted_history_fallback(symbol)
            except (OSError, ValueError, RuntimeError, KeyError) as fallback_error:
                fallback_attempts.append({"symbol": symbol, "yahoo_error": f"{type(exc).__name__}: {exc}",
                                          "fallback": "NSE archive", "status": "failed",
                                          "error": f"{type(fallback_error).__name__}: {fallback_error}"})
                raise ValueError(f"Required adjusted history unavailable for {symbol}: Yahoo failed "
                                 f"({exc}); NSE fallback failed ({fallback_error}).") from exc
    date = max(sessions)
    calendar = histories["NIFTYBEES"].dropna(subset=["Open", "Close"]).index
    calendar = calendar[calendar <= date]
    if holidays:
        calendar = calendar[~calendar.isin([pd.Timestamp(day) for day in holidays if str(day) not in SPECIAL])]
    if date not in calendar:
        raise ValueError(f"NIFTYBEES is missing the official completed session {date.date()}.")
    adjusted = pd.DataFrame({symbol: frame.AdjustedClose.reindex(calendar) for symbol, frame in histories.items()})
    raw = pd.DataFrame({symbol: frame.Close.reindex(calendar) for symbol, frame in histories.items()})
    volume = pd.DataFrame({symbol: frame.Volume.reindex(calendar) for symbol, frame in histories.items()})
    features = model.features(adjusted, raw, volume)
    features["adv63"].loc[date] = official_adv63.reindex(features["adv63"].columns)
    scan_failures = summary.get("failed_symbols", [])
    failures_by_symbol = {row["symbol"]: row for row in [*scan_failures, *optional_failures]}
    non_required_failures = [row for symbol, row in sorted(failures_by_symbol.items()) if symbol not in required]
    data_issues = {"non_required_fetch_failures": non_required_failures,
                   "required_fallback_attempts": fallback_attempts,
                   "official_turnover_session_count": len(sessions),
                   "official_turnover_sources": provenance}
    summary["non_required_fetch_failures"] = non_required_failures
    summary["required_fallback_attempts"] = fallback_attempts
    return {"date": str(date.date()), "histories": histories, "features": features,
            "stock_symbols": stock_symbols, "official_adv63": official_adv63,
            "scan": summary, "data_issues": data_issues, "sources": sources, "official": sessions[date]}


def make_pending(state, bundle, now, holidays, initial=False):
    date = pd.Timestamp(bundle["date"])
    f = bundle["features"]
    stock_features = {key: frame.loc[:, bundle["stock_symbols"]] for key, frame in f.items()}
    rank, stages = model.stock_rank(stock_features, date, bundle.get("official_adv63"))
    previous = list(state["accounts"]["stock_momentum"]["units"])
    selected = buffered_holdings(rank, previous, count=30, buffer_rank=60)
    if len(selected) != 30:
        raise ValueError("Fewer than 30 eligible stocks; initial/rebalance selection requires review, no tuning.")
    eligible = f["complete"].loc[date, model.ETFS] & f["median20"].loc[date, model.ETFS].ge(10_000_000)
    eligible &= ~f["jump"].loc[date, model.ETFS]
    values = f["momentum"].loc[date, model.ETFS].where(eligible)
    if not np.isfinite(values["LIQUIDBEES"]):
        if initial:
            raise ValueError("LIQUIDBEES eligibility unavailable; common initial start cannot be frozen.")
        weights = {"stock_momentum": {symbol: 1 / 30 for symbol in selected}}
        issues = ["ETF monthly rebalance skipped: LIQUIDBEES fails frozen eligibility."]
    else:
        weights = {"stock_momentum": {symbol: 1 / 30 for symbol in selected},
                   "etf_dual_momentum": model.dual_weights(values)}
        issues = []
    if initial:
        weights["NIFTYBEES_buy_hold"] = {"NIFTYBEES": 1.}
    involved = set(symbol for group in weights.values() for symbol in group)
    involved |= {symbol for account in state["accounts"].values() for symbol in account["units"]}
    anchors, adv = {}, {}
    for symbol in sorted(involved):
        frame = bundle["histories"][symbol]
        close = frame.at[date, "Close"]
        if not np.isfinite(close) or close <= 0:
            raise ValueError(f"Missing signal-close anchor {symbol}.")
        anchors[symbol] = float(close)
        value = f["adv20"].at[date, symbol]
        adv[symbol] = float(value) if np.isfinite(value) else None
    fill = next_session(now.astimezone(scan.IST).date(), holidays)
    return {"signal_date": str(date.date()), "created_at_ist": now.astimezone(scan.IST).isoformat(),
            "fill_date": str(fill), "weights": weights, "anchors": anchors, "adv20": adv,
            "filter_counts": stages, "initial": initial}, issues


def advance(state, bundle, now, holidays):
    """One atomic day's transition; only orders persisted before the open can fill."""
    result = copy.deepcopy(state)
    local, date = now.astimezone(scan.IST), bundle["date"]
    if date != str(local.date()) or date <= result["freeze_date"]:
        raise ValueError("No backdating: only today's completed post-freeze session can update accounts.")
    hours = session_hours(local.date(), holidays)
    if not hours or local.time() < hours[1]:
        raise ValueError("Not a completed exchange session.")
    if result.get("last_date") and date <= result["last_date"]:
        raise ValueError("Duplicate or historical account transition.")
    pending, issues, trades = result["pending"], [], []
    if result.get("last_date") and str(next_session(pd.Timestamp(result["last_date"]).date(), holidays)) != date:
        issues.append("Missed daily run(s): marks updated by chained return; no retrospective trades.")
    if pending and pending["fill_date"] < date:
        issues.append(f"Expired missed-open orders for {pending['fill_date']}; no backdated fills.")
        result["pending"] = pending = None
    if pending and pending["fill_date"] == date:
        if datetime.fromisoformat(pending["created_at_ist"]) >= datetime.combine(local.date(), hours[0], scan.IST):
            raise ValueError("Order was not saved before the session open.")
    daily = []
    for name, account in result["accounts"].items():
        targets = pending["weights"].get(name) if pending and pending["fill_date"] == date else None
        involved = set(account["units"]) | set(targets or {})
        closes, opens = {}, {}
        for symbol in involved:
            frame = bundle["histories"].get(symbol)
            if frame is None or pd.Timestamp(date) not in frame.index:
                raise ValueError(f"Missing required history/close: {symbol}.")
            anchor_date = result.get("last_date") if symbol in account["units"] else pending["signal_date"]
            anchor = account["marks"][symbol] if symbol in account["units"] else pending["anchors"][symbol]
            denominator = frame.at[pd.Timestamp(anchor_date), "AdjustedClose"]
            close = frame.at[pd.Timestamp(date), "AdjustedClose"]
            opening = frame.at[pd.Timestamp(date), "AdjustedOpen"]
            if not np.isfinite(denominator) or denominator <= 0 or not np.isfinite(close) or close <= 0:
                raise ValueError(f"Invalid adjusted return/mark for {symbol}.")
            closes[symbol], opens[symbol] = float(anchor * close / denominator), float(anchor * opening / denominator)
            if targets is not None and (not np.isfinite(opens[symbol]) or opens[symbol] <= 0):
                raise ValueError(f"Missing required opening price {symbol}; no fabricated/partial fill.")
            official = bundle["official"].get(symbol)
            raw = frame.at[pd.Timestamp(date), "Close"]
            if official and abs(raw / float(official["CLOSE_PRICE"]) - 1) > .01:
                raise ValueError(f"Official/Yahoo close disagreement >1% for holding/target {symbol}.")
        fee, turnover = 0., 0.
        if targets is not None:
            adv = {symbol: value if value is not None else np.nan for symbol, value in pending["adv20"].items()}
            account["cash"], account["units"], fee, turnover, fills = model.execute(
                account["cash"], account["units"], targets, opens, account["marks"], adv)
            trades.extend({"account": name, "date": date, "signal_date": pending["signal_date"], **row} for row in fills)
            if not result.get("start_date"):
                result["start_date"] = date
        account["marks"] = {symbol: closes[symbol] for symbol in account["units"]}
        value = sum(quantity * account["marks"][symbol] for symbol, quantity in account["units"].items())
        previous = account["equity"]
        account["equity"] = account["cash"] + value
        account["high"] = max(account["high"], account["equity"])
        if account["cash"] < -1e-6 or account["equity"] <= 0:
            raise ValueError("Long-only account funding invariant failed.")
        daily.append({"date": date, "account": name, "equity_inr": account["equity"],
                      "return_since_start_percent": (account["equity"] / 1_000_000 - 1) * 100,
                      "daily_return_percent": (account["equity"] / previous - 1) * 100,
                      "drawdown_percent": (account["equity"] / account["high"] - 1) * 100,
                      "cash_inr": account["cash"], "holdings_count": len(account["units"]),
                      "fees_inr": fee, "turnover": turnover})
    benchmark = next(row["return_since_start_percent"] for row in daily if row["account"] == "NIFTYBEES_buy_hold")
    for row in daily:
        row["excess_vs_niftybees_percentage_points"] = row["return_since_start_percent"] - benchmark
    if pending and pending["fill_date"] == date:
        result["pending"] = None
    rebalance = month_end(local.date(), holidays)
    if not result.get("start_date") or rebalance:
        result["pending"], extra = make_pending(result, bundle, now, holidays, initial=not result.get("start_date"))
        issues.extend(extra)
    scan_issues = bundle["scan"].get("failed_or_missing_symbols", 0)
    if scan_issues:
        issues.append(f"Daily scan reports {scan_issues} missing/failed symbols; optional failures do not block "
                      "the ledger. See the dated scan failure CSV.")
    result["last_date"] = date
    return result, {"date": date, "daily": daily, "trades": trades, "issues": issues,
                    "rebalance_day": rebalance, "pending": result["pending"],
                    "scan": {key: bundle["scan"].get(key) for key in ("buy", "cash", "above_sma200_percent")},
                    "source_hashes": bundle["sources"], "data_issues": bundle.get("data_issues", {})}


def report_text(record, version):
    lines = [f"# India forward paper report: {record['date']}", "",
             f"Frozen version: `{version}`. Paper only; no proven edge; estimated costs, no capital-gains tax.", "",
             "| Account | Equity INR | Return | Excess vs NIFTYBEES | Drawdown | Holdings |",
             "|---|---:|---:|---:|---:|---:|"]
    for row in record["daily"]:
        lines.append(f"| {row['account']} | {row['equity_inr']:,.2f} | {row['return_since_start_percent']:.2f}% | "
                     f"{row['excess_vs_niftybees_percentage_points']:.2f}pp | {row['drawdown_percent']:.2f}% | {row['holdings_count']} |")
    pending = record["pending"]
    lines += ["", "Pending hypothetical targets: " + (f"next open {pending['fill_date']}; "
              + json.dumps(pending["weights"], sort_keys=True) if pending else "none."),
              "", "Data issues: " + ("; ".join(record["issues"]) if record["issues"] else "none reported."),
              "", "Monthly rebalance signal day: " + str(record["rebalance_day"])]
    data_issues = record.get("data_issues", {})
    optional = data_issues.get("non_required_fetch_failures", [])
    attempts = data_issues.get("required_fallback_attempts", [])
    if optional or attempts:
        lines += ["", "Fetch detail:"]
        lines.extend(f"- Non-required `{item['symbol']}`: {item['error']}" for item in optional)
        lines.extend(f"- Required `{item['symbol']}` fallback {item['status']}: {item.get('error', '')}"
                     for item in attempts)
    return "\n".join(lines)


def export(db, directory, manifest):
    records = [json.loads(row[0]) for row in db.execute("SELECT json FROM days ORDER BY date")]
    for record in records:
        atomic_text(OUTPUT / "reports" / f"{record['date']}.md", report_text(record, manifest["version"]))
        atomic_text(directory / "reports" / f"{record['date']}.md", report_text(record, manifest["version"]))
    for filename, rows, defaults in (
        ("daily.csv", [row for record in records for row in record["daily"]], ["date", "account", "equity_inr"]),
        ("trades.csv", [row for record in records for row in record["trades"]], ["date", "account", "symbol", "action"]),
    ):
        stream = io.StringIO()
        fields = list(dict.fromkeys(key for row in rows for key in row)) if rows else defaults
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)
        atomic_text(directory / filename, stream.getvalue().rstrip())
        if filename == "daily.csv":
            atomic_text(OUTPUT / "cumulative.csv", stream.getvalue().rstrip())
    state = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
    atomic_text(directory / "state.json", json.dumps(state, indent=2, allow_nan=False))


def freeze(now, new_version=False):
    active_path = OUTPUT / "active.json"
    previous_version = json.loads(active_path.read_text())["version"] if active_path.exists() else None
    if previous_version and not new_version:
        raise ValueError("An active version already exists; never overwrite or reset a forward ledger.")
    holidays, calendar = official_calendar(now)
    bundle = data_bundle(now, holidays=holidays)
    if pd.Timestamp(bundle["date"]).date() >= now.astimezone(scan.IST).date():
        hours = session_hours(now.astimezone(scan.IST).date(), holidays)
        if not hours or now.astimezone(scan.IST).time() < hours[1]:
            raise ValueError("Freeze cannot use an unfinished session.")
    now = datetime.now(timezone.utc)
    config = {**DESIGNS, "freeze_at_ist": now.astimezone(scan.IST).isoformat(),
              "freeze_date": str(now.astimezone(scan.IST).date()), "decision_close": bundle["date"]}
    sources = code_sources()
    digest, hashes = fingerprint(config, sources)
    version = "v2-" + now.astimezone(scan.IST).strftime("%Y%m%dT%H%M%S") + "-" + digest[:12]
    directory = OUTPUT / "versions" / version
    state = {"freeze_date": config["freeze_date"], "accounts": new_accounts(),
             "start_date": None, "last_date": None, "pending": None}
    state["pending"], issues = make_pending(state, bundle, now, holidays, initial=True)
    manifest = {"version": version, "sha256_config_and_code": digest, "config": config,
                "code_sha256": hashes, "initial_sources": bundle["sources"],
                "initial_calendar": calendar, "issues": issues,
                "data_issues_by_date": {config["decision_close"]: bundle.get("data_issues", {})},
                "planned_first_fill_date": state["pending"]["fill_date"]}
    directory.mkdir(parents=True, exist_ok=False)
    for name, body in sources.items():
        destination = directory / "code" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
    atomic_text(directory / "manifest.json", json.dumps(manifest, indent=2))
    with connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state, allow_nan=False),))
    with connect(directory) as db:
        export(db, directory, manifest)
    if previous_version:
        old_active = json.loads((OUTPUT / "superseded.json").read_text()) if (OUTPUT / "superseded.json").exists() else {}
        superseded = dict(old_active)
        superseded[previous_version] = {
            "status": "superseded",
            "superseded_by": version,
            "reason": "V1 aborted on non-required Yahoo history failures; no fills were recorded. "
                      "V2 preserves the strategy and starts fresh accounts with the required-symbol failure policy.",
            "superseded_at_ist": config["freeze_at_ist"],
        }
        atomic_text(OUTPUT / "superseded.json", json.dumps(superseded, indent=2))
    atomic_text(active_path, json.dumps({"version": version}))
    atomic_text(OUTPUT / "reports" / f"{config['freeze_date']}.md",
                f"# India forward freeze: {config['freeze_date']}\n\nVersion `{version}`; SHA-256 `{digest}`.\n\n"
                f"Three cash accounts of INR1,000,000 each. No executed trades. "
                f"Known close: {bundle['date']}; pending first common fill: {state['pending']['fill_date']}.\n\n"
                "Paper only; no proven edge. Exact target weights are saved in version state.json.")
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
    """The code fingerprint currently accepted for a version: its last recorded amendment, else the freeze."""
    recorded = manifest.get("amendments", [])
    return recorded[-1] if recorded else manifest


def pending_amendment(manifest, version, hashes, digest, amendments=None):
    """The single approved amendment whose pinned destination equals the current code, if any (pure)."""
    accepted = accepted_record(manifest)
    previous = accepted["code_sha256"]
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
    """Accept the accepted code, or record one pinned approved amendment (code archived); otherwise refuse."""
    sources = code_sources()
    digest, hashes = fingerprint(manifest["config"], sources)
    accepted = accepted_record(manifest)
    if digest == accepted["sha256_config_and_code"] and hashes == accepted["code_sha256"]:
        return manifest, None
    entry = pending_amendment(manifest, version, hashes, digest)
    if entry is None:
        raise ValueError("Frozen code/config changed. Refusing this ledger; a separately authorized new version or "
                         "a pinned, approved amendment is required.")
    folder = directory / "amendments" / str(entry["id"]) / "code"
    for name, body in sources.items():
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(body)
    record = {**entry, "recorded_at_ist": datetime.now(scan.IST).isoformat(), "sha256_config_and_code": digest,
              "code_sha256": hashes, "previous_sha256_config_and_code": accepted["sha256_config_and_code"],
              "config_unchanged": True, "archived_code": folder.relative_to(directory).as_posix()}
    manifest = {**manifest, "amendments": [*manifest.get("amendments", []), record]}
    atomic_text(directory / "manifest.json", json.dumps(manifest, indent=2))
    return manifest, record


def completed_sessions_after(after, now, holidays):
    """Official sessions strictly after ``after`` (ISO date) whose close is at or before ``now``, oldest first."""
    last, day, out = now.astimezone(scan.IST).date(), pd.Timestamp(after).date() + timedelta(days=1), []
    while day <= last:
        hours = session_hours(day, holidays)
        if hours and now >= datetime.combine(day, hours[1], scan.IST):
            out.append(day)
        day += timedelta(days=1)
    return out


def first_open_after(day, now, holidays):
    """First session after ``day`` whose open is after ``now`` (catch-up orders never fill at a past open)."""
    candidate = max(day, now.astimezone(scan.IST).date() - timedelta(days=1))
    for _ in range(15):
        candidate = next_session(candidate, holidays)
        if now < datetime.combine(candidate, session_hours(candidate, holidays)[0], scan.IST):
            return candidate
    raise ValueError("No future verified session open in calendar.")


LISTING_FILES = ("EQUITY_L.csv", "eq_etfseclist.csv")


def seed_listing_snapshot(day):
    """As-of listing files for a past session: that day's snapshot if saved, else a copy of the latest earlier one.

    Never lets load_official download today's (later) listings into a past session's snapshot.
    """
    root, target = scan.CACHE / "official", scan.CACHE / "official" / str(day)
    if all((target / name).exists() for name in LISTING_FILES):
        return str(day)
    earlier = sorted(path for path in root.iterdir() if path.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.name)
                     and path.name < str(day) and all((path / name).exists() for name in LISTING_FILES)) \
        if root.is_dir() else []
    if not earlier:
        raise DataNotReady(f"No official listing snapshot on or before {day}; refusing to use later listings.")
    target.mkdir(parents=True, exist_ok=True)
    for name in (*LISTING_FILES, "ind_nifty500list.csv"):
        if (earlier[-1] / name).exists() and not (target / name).exists():
            shutil.copyfile(earlier[-1] / name, target / name)
    return earlier[-1].name


def readiness(bundle, state, day, holidays):
    """(missing symbols, reason) for a session; reason None when every needed close/open is present."""
    date = pd.Timestamp(day)
    pending = state.get("pending")
    fills = bool(pending and pending["fill_date"] == str(day))
    signal = month_end(day, holidays) or (not state.get("start_date") and not fills)

    def usable(symbol, fields):
        frame = bundle["histories"].get(symbol)
        return (frame is not None and date in frame.index
                and all(np.isfinite(frame.at[date, field]) and frame.at[date, field] > 0 for field in fields))

    needed = {symbol: ("Close", "AdjustedClose") for account in state["accounts"].values()
              for symbol in account["units"]}
    needed["NIFTYBEES"] = ("Close", "AdjustedClose")
    if fills:
        needed.update({symbol: ("Close", "AdjustedClose", "AdjustedOpen")
                       for weights in pending["weights"].values() for symbol in weights})
    if signal:
        needed.update({symbol: needed.get(symbol, ("Close", "AdjustedClose")) for symbol in model.ETFS})
    missing = sorted(symbol for symbol, fields in needed.items() if not usable(symbol, fields))
    if missing:
        return missing, (f"No usable {day} provider bar for required {', '.join(missing[:5])} "
                         f"({len(missing)} symbols).")
    if signal:
        top = list(bundle.get("stock_symbols", []))
        absent = [symbol for symbol in top if not usable(symbol, ("Close", "AdjustedClose"))]
        if len(absent) > MAX_MISSING_TOP_SHARE * max(len(top), 1):
            return absent, (f"Signal day {day}: no provider close for {len(absent)}/{len(top)} liquidity candidates "
                            f"(e.g. {', '.join(absent[:5])}).")
    return [], None


def session_bundle(as_of, day, state, holidays, live):
    """As-of data for one completed session, re-fetching missing provider bars once; DataNotReady if incomplete."""
    required = {symbol for account in state["accounts"].values() for symbol in account["units"]}
    if state["pending"]:
        required |= {symbol for weights in state["pending"]["weights"].values() for symbol in weights}
    listing = None if live else seed_listing_snapshot(day)
    first = None
    for attempt in (0, 1):
        try:
            bundle = data_bundle(as_of, required, holidays, not live or attempt == 1)
        except ValueError as exc:
            if "NIFTYBEES is missing the official completed session" not in str(exc):
                raise
            missing, reason = ["NIFTYBEES"], str(exc)
        else:
            first = first or bundle
            if bundle["date"] != str(day):
                raise DataNotReady(f"Official NSE bhavcopy for {day} not yet published (latest {bundle['date']}).")
            missing, reason = readiness(bundle, state, day, holidays)
            if reason is None:
                break
        if attempt == 0:
            for symbol in missing:
                try:
                    scan.fetch_history(symbol + ".NS", refresh=True)
                except (OSError, ValueError, KeyError, IndexError, TypeError):
                    pass
    else:
        raise DataNotReady(reason)
    bundle["scan"] = first["scan"]
    if listing and listing != str(day):
        bundle.setdefault("data_issues", {})["listing_snapshot_copied_from"] = listing
    return bundle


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
    pending["created_at_ist"] = saved.astimezone(scan.IST).isoformat()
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
    holidays, _ = official_calendar(now)
    local = now.astimezone(scan.IST)
    hours = session_hours(local.date(), holidays)
    today_done = bool(hours) and local.time() >= hours[1]
    with connect(directory) as db:
        db.execute("BEGIN IMMEDIATE")
        manifest, amendment = verify_code(directory, active["version"],
                                          json.loads((directory / "manifest.json").read_text()))
        extra = {"amendment_recorded": amendment["id"]} if amendment else {}
        state = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
        sessions = completed_sessions_after(state.get("last_date") or state["freeze_date"], now, holidays)
        if not sessions:
            if not today_done:
                return {"status": "skip", "reason": "Non-trading day or session not completed.",
                        "date": str(local.date()), **extra}
            if db.execute("SELECT 1 FROM days WHERE date=?", (str(local.date()),)).fetchone():
                export(db, directory, manifest)
                return {"status": "already_recorded", "date": str(local.date()), **extra}
            return {"status": "skip", "reason": "No pre-freeze or same-day backdating.", **extra}
        processed, waiting = [], None
        for day in sessions:
            live = today_done and day == local.date()
            as_of = now if live else datetime.combine(day, CATCH_UP_AS_OF, scan.IST)
            try:
                bundle = session_bundle(as_of, day, state, holidays, live)
            except DataNotReady as exc:
                waiting = {"date": str(day), "reason": str(exc)}
                break
            before = state["pending"]
            state, record = advance(state, bundle, as_of, holidays)
            new = state["pending"] if state["pending"] and state["pending"]["signal_date"] == str(day) else None
            if new and before and before["fill_date"] > str(day):
                record["issues"].append(f"Unfilled targets from signal {before['signal_date']} superseded by this "
                                        "newer signal (catch-up spanned two signal days).")
            if not live:
                saved = max(now, datetime.now(timezone.utc))
                record["catch_up"] = {"as_of_ist": as_of.isoformat(), "recorded_at_ist": saved.astimezone(scan.IST)
                                      .isoformat()}
                if new:
                    new["created_at_ist"] = saved.astimezone(scan.IST).isoformat()
                    new["fill_date"] = str(first_open_after(day, saved, holidays))
                    record["issues"].append(f"Catch-up signal from the {day} close; orders saved "
                                            f"{new['created_at_ist']} fill at the {new['fill_date']} open "
                                            "(never at a past open).")
            manifest.setdefault("data_issues_by_date", {})[record["date"]] = bundle.get("data_issues", {})
            db.execute("INSERT INTO days VALUES(?,?)", (record["date"], json.dumps(record, allow_nan=False)))
            db.execute("UPDATE state SET json=? WHERE id=1", (json.dumps(state, allow_nan=False),))
            processed.append(record)
        finalize_new_orders(db, state, processed, now, lambda day, saved: first_open_after(day, saved, holidays))
        db.commit()  # One transaction: the write lock is held for the whole catch-up (no interleaved runner).
        if processed:
            atomic_text(directory / "manifest.json", json.dumps(manifest, indent=2))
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
    parser.add_argument("--freeze", action="store_true", help="Create the initial immutable version once, without historical fills.")
    parser.add_argument("--new-version", action="store_true", help="With --freeze, start separate new ledgers; preserve all old versions.")
    args = parser.parse_args()
    if args.new_version and not args.freeze:
        parser.error("--new-version requires --freeze")
    try:
        outcome = freeze(datetime.now(timezone.utc), args.new_version) if args.freeze else run()
        print(json.dumps(outcome, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
        atomic_text(OUTPUT / "errors" / f"{datetime.now(scan.IST):%Y-%m-%dT%H%M%S}.json",
                    json.dumps({"error": f"{type(exc).__name__}: {exc}", "no_broker": True}))
        print(f"Forward paper run failed: {exc}", file=sys.stderr)
        sys.exit(1)
