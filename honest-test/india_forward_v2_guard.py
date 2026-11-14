"""Operational wrapper for the frozen India V2 paper runner. Paper only; no broker or orders.

When the latest completed NSE session's official bhavcopy or the provider's closes for NIFTYBEES and the
held/pending symbols are not published yet, return ``waiting_for_data`` (exit 0) and write nothing.
Otherwise delegate unchanged to ``india_forward_paper.run``
(which also catches up earlier missed sessions, amendment 1). This file is deliberately not imported by any
frozen runner, so the V2 (and V4) code fingerprints, rules, parameters, accounts and history are unchanged.
"""

import hashlib
import json
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import india_forward_paper as base
import india_market_scan as scan


def _active_directory():
    active = json.loads((base.OUTPUT / "active.json").read_text())
    return base.OUTPUT / "versions" / active["version"]


def _read_only_state(directory, day):
    """Return (already_recorded, state) without taking a write lock or creating files."""
    path = directory / "ledger.sqlite"
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        recorded = db.execute("SELECT 1 FROM days WHERE date=?", (day,)).fetchone() is not None
        state = json.loads(db.execute("SELECT json FROM state WHERE id=1").fetchone()[0])
    finally:
        db.close()
    return recorded, state


def official_calendar(now):
    path = base.OUTPUT / "calendars" / f"{now.astimezone(scan.IST).date()}.json"
    if path.exists():
        envelope = json.loads(path.read_text())
        payload = envelope["payload"]
        if hashlib.sha256(base.canonical(payload)).hexdigest() != envelope["sha256"]:
            raise ValueError("Holiday snapshot checksum mismatch.")
    else:
        request = urllib.request.Request(base.HOLIDAYS_URL, headers=scan.HEADERS)
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.load(response)
    dates = {datetime.strptime(row["tradingDate"], "%d-%b-%Y").date(): row["description"]
             for row in payload["CM"]}
    if now.astimezone(scan.IST).year not in {day.year for day in dates}:
        raise ValueError("Official cash-market holiday list does not cover this year; no guessed calendar.")
    return dates


def official_session_published(day):
    url = f"{scan.NSE}/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"
    request = urllib.request.Request(url, headers=scan.HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            rows = scan.table(response.read().decode("utf-8-sig"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    if not rows or not {"SYMBOL", "SERIES", "DATE1", "CLOSE_PRICE", "TURNOVER_LACS"} <= rows[0].keys():
        raise ValueError(f"Invalid bhavcopy schema for {day.date()}.")
    embedded = {pd.to_datetime(row["DATE1"], format="%d-%b-%Y").date() for row in rows}
    return embedded == {day.date()}


def provider_history(symbol, now):
    # Readiness needs only the latest daily candle, not a second five-year download.
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}"
           "?range=1mo&interval=1d")
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)
    if payload["chart"].get("error") or not payload["chart"].get("result"):
        raise ValueError(f"Yahoo chart error: {payload['chart'].get('error')}")
    return scan.decode_history({"symbol": symbol, "fetched_at_utc": now.isoformat(),
                                "result": payload["chart"]["result"][0]})[0]


def readiness(now, state):
    """None when official and provider data for today's completed session exist, else the reason."""
    day = pd.Timestamp(now.astimezone(scan.IST).date())
    if not official_session_published(day):
        return f"Official NSE bhavcopy for {day.date()} not yet published."
    symbols = {"NIFTYBEES"} | {symbol for account in state["accounts"].values() for symbol in account["units"]}
    if state.get("pending"):
        symbols |= {symbol for weights in state["pending"]["weights"].values() for symbol in weights}
    missing = []
    for symbol in sorted(symbols):
        try:
            frame = provider_history(symbol + ".NS", now)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return None  # Delegate hard failures to the frozen runner's fallback/abort policy.
        if day not in frame.index or not np.isfinite(frame.at[day, "Close"]):
            missing.append(symbol)
    if missing:
        return f"Provider has no {day.date()} close yet for {', '.join(missing[:5])} ({len(missing)} symbols)."
    return None


def run(now=None):
    now = now or datetime.now(timezone.utc)
    directory = _active_directory()
    manifest = json.loads((directory / "manifest.json").read_text())
    digest, hashes = base.fingerprint(manifest["config"], base.code_sources())
    accepted = base.accepted_record(manifest)
    if digest != accepted["sha256_config_and_code"] or hashes != accepted["code_sha256"]:
        return base.run(now)  # The runner records a pinned approved amendment, or raises its own refusal.
    holidays = official_calendar(now)
    local = now.astimezone(scan.IST)
    hours = base.session_hours(local.date(), holidays)
    if not hours or local.time() < hours[1]:
        return base.run(now)
    recorded, state = _read_only_state(directory, str(local.date()))
    if recorded or str(local.date()) <= state["freeze_date"]:
        return base.run(now)
    reason = readiness(now, state)
    if reason:
        return {"status": "waiting_for_data", "date": str(local.date()), "reason": reason, "written": False}
    return base.run(now)


if __name__ == "__main__":
    try:
        print(json.dumps(run(), indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
        base.atomic_text(base.OUTPUT / "errors" / f"{datetime.now(scan.IST):%Y-%m-%dT%H%M%S}.json",
                         json.dumps({"error": f"{type(exc).__name__}: {exc}", "no_broker": True}))
        print(f"Forward paper run failed: {exc}", file=sys.stderr)
        sys.exit(1)
