"""Data acquisition for the India momentum v2 research round (no strategy is evaluated here).

Downloads and caches, politely and fail-closed:

* every official NSE cash-market bhavcopy from ``DATA_START`` to ``END`` (legacy + UDiFF archives). Years
  with a verified NSE holiday list (2020+) use that calendar; earlier years have no verified list in this
  repository, so **every calendar day** (weekends included, to catch special sessions) is probed and the
  session calendar is *derived from the archive*: a day is a session iff NSE published a bhavcopy whose
  embedded date equals the requested date. 404s and wrong-date files are cached as negatives so reruns do
  not hit NSE again; transient errors and access denials abort (nothing is guessed).
* BSE corporate actions per year (splits, bonuses, dividends) and the scrip master.
* NSE ``symbolchange.csv`` and ``delisted.xlsx``.
* AMFI NAV histories (via the free ``api.mfapi.in`` mirror of AMFI data) for the Nifty200 Momentum 30 index
  fund benchmark and a liquid fund used as the cash sleeve.
* Yahoo ``^NSEI`` (Nifty 50 price index) as a cross-check of the NIFTYBEES-based regime series.

Run from ``honest-test``: ``python -B india_v2_data.py`` (resumable; cached files are re-validated).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

from trading_system.core.models import Market  # noqa: E402
from trading_system.data.bse import BseCorporateActionFeed, bse_http  # noqa: E402
from trading_system.data.calendars import NSECalendar  # noqa: E402
from trading_system.data.errors import DataUnavailableError, SchemaError  # noqa: E402
from trading_system.data.http import HttpClient  # noqa: E402
from trading_system.data.nse_archive import NseBhavcopyArchive, NseDelistedFeed  # noqa: E402
from trading_system.data.providers.nse import nse_http  # noqa: E402
from trading_system.data.store import BarStore  # noqa: E402
from trading_system.data.symbol_changes import SymbolChangeFeed  # noqa: E402

CACHE = ROOT / ".india-v2-data-cache"     # gitignored (*-data-cache/)
DATA_START = date(2005, 1, 1)
END = date(2026, 11, 5)                    # same frozen cutoff as all earlier India research
MFAPI = "https://api.mfapi.in/mf/{code}"
# AMFI scheme codes (looked up via api.mfapi.in/mf/search on 2026-11-11).
MF_SCHEMES = {
    "UTI_N200M30_DIRECT": 148703,          # UTI Nifty 200 Momentum 30 Index Fund - Direct Plan - Growth
    "UTI_N200M30_REGULAR": 148704,         # same fund, regular plan (higher TER) - sensitivity only
    "NIPPON_LIQUID_GROWTH": 100851,        # Nippon India Liquid Fund - Regular Plan - Growth, cash sleeve
}
YAHOO_NSEI = ("https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?period1={p1}&period2={p2}"
              "&interval=1d&events=div%2Csplit")


def archive_calendar() -> NSECalendar:
    """Bundled verified calendar, plus permissive probing of every day in years it does not cover."""
    bundled = NSECalendar.bundled()
    old_years = [y for y in range(DATA_START.year, END.year + 1) if y not in bundled.covered_years]
    calendar = NSECalendar(dict(bundled.holidays), bundled.covered_years | frozenset(old_years),
                           dict(bundled.special_sessions), bundled.regular, bundled.completion_buffer,
                           dict(bundled.provenance))
    day = date(min(old_years), 1, 1) if old_years else END
    while old_years and day.year <= max(old_years):
        if day.weekday() >= 5:  # probe weekends too (pre-2020 special Saturday/Sunday sessions)
            calendar = calendar.with_special_session(day, bundled.regular.open, bundled.regular.close,
                                                     description="probe: unverified-calendar year")
        day += timedelta(days=1)
    return calendar


def probe_days() -> list[date]:
    bundled = NSECalendar.bundled()
    out, day = [], DATA_START
    while day <= END:
        if day.year in bundled.covered_years:
            if bundled.session_hours(day) is not None:
                out.append(day)
        else:
            out.append(day)
        day += timedelta(days=1)
    return out


class Negatives:
    """Cached "no bhavcopy for this date" answers (404 or wrong embedded date) for unverified years."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, str] = json.loads(path.read_text("utf-8")) if path.exists() else {}

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=0, sort_keys=True), "utf-8")
        tmp.replace(self.path)


def download_bhavcopies(*, progress_every: int = 250) -> dict:
    CACHE.mkdir(parents=True, exist_ok=True)
    store = BarStore(CACHE / "nse_archive.sqlite")
    archive = NseBhavcopyArchive(nse_http(), documents=store, calendars={Market.IN: archive_calendar()})
    negatives = Negatives(CACHE / "archive_negatives.json")
    verified_years = NSECalendar.bundled().covered_years
    days = probe_days()
    found, missing_verified, started = 0, [], time.monotonic()
    try:
        for i, day in enumerate(days, start=1):
            key = day.isoformat()
            if key in negatives.data:
                continue
            try:
                archive.session(day)
                found += 1
            except DataUnavailableError as exc:
                if day.year in verified_years:
                    missing_verified.append({"date": key, "error": str(exc)[:300]})
                else:
                    negatives.data[key] = str(exc)[:300]
            except SchemaError as exc:  # e.g. an HTML page instead of a ZIP: treat as no file, keep evidence
                negatives.data[key] = "schema: " + str(exc)[:280]
            if i % progress_every == 0:
                negatives.save()
                print(f"  {i}/{len(days)} {day} sessions={found} negatives={len(negatives.data)} "
                      f"{time.monotonic() - started:.0f}s", flush=True)
    finally:
        negatives.save()
        store.close()
    return {"probed_days": len(days), "sessions_found_this_run": found,
            "negatives": len(negatives.data), "missing_verified_sessions": missing_verified}


def download_reference() -> dict:
    status = {}
    feed = SymbolChangeFeed(CACHE / "IN", nse_http)
    status["symbol_changes"] = len(feed.changes())
    delisted = NseDelistedFeed(CACHE / "IN", nse_http)
    delisted.refresh()
    status["delisted"] = len(delisted.securities())
    bse = BseCorporateActionFeed(CACHE / "IN" / "bse", bse_http)
    years = range(DATA_START.year, END.year + 1)
    status["bse"] = bse.refresh(years)
    status["bse_missing_years"] = bse.missing_years(years)
    return status


def _plain_http() -> HttpClient:
    return HttpClient(name="research", min_interval=1.0, timeout=60.0, user_agent="Mozilla/5.0")


def _store_json(path: Path, url: str, payload: bytes) -> None:
    envelope = {"url": url, "fetched_at": datetime.now(UTC).isoformat(),
                "sha256": hashlib.sha256(payload).hexdigest(), "payload": json.loads(payload)}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(envelope, fh)
    tmp.replace(path)


def load_json(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def download_funds(*, refresh: bool = False) -> dict:
    http, status = _plain_http(), {}
    for name, code in MF_SCHEMES.items():
        path = CACHE / "amfi" / f"{name}.json.gz"
        if path.exists() and not refresh:
            status[name] = "cached"
            continue
        url = MFAPI.format(code=code)
        response = http.get(url)
        payload = json.loads(response.content)
        if payload.get("status") != "SUCCESS" or not payload.get("data"):
            raise SchemaError(f"mfapi {code}: unexpected payload {str(payload)[:200]}")
        _store_json(path, url, response.content)
        status[name] = {"rows": len(payload["data"]), "scheme": payload.get("meta", {}).get("scheme_name")}
    path = CACHE / "yahoo" / "NSEI.json.gz"
    if refresh or not path.exists():
        p1 = int(datetime(2005, 1, 1, tzinfo=UTC).timestamp())
        p2 = int(datetime(2026, 11, 7, tzinfo=UTC).timestamp())
        url = YAHOO_NSEI.format(p1=p1, p2=p2)
        response = http.get(url)
        _store_json(path, url, response.content)
        status["NSEI"] = "downloaded"
    else:
        status["NSEI"] = "cached"
    return status


def fund_nav(name: str) -> pd.Series:
    """NAV series (date-indexed, float) from the cached AMFI/mfapi payload."""
    envelope = load_json(CACHE / "amfi" / f"{name}.json.gz")
    rows = envelope["payload"]["data"]
    series = pd.Series({pd.to_datetime(r["date"], format="%d-%m-%Y"): float(r["nav"]) for r in rows})
    series = series[series > 0].sort_index()
    return series[~series.index.duplicated(keep="last")]


def yahoo_nsei() -> pd.Series:
    envelope = load_json(CACHE / "yahoo" / "NSEI.json.gz")
    result = envelope["payload"]["chart"]["result"][0]
    stamps = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert("Asia/Kolkata").normalize()
    closes = result["indicators"]["quote"][0]["close"]
    series = pd.Series(closes, index=stamps.tz_localize(None), dtype="float64").dropna()
    return series[~series.index.duplicated(keep="last")].sort_index()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--skip-archive", action="store_true")
    ap.add_argument("--refresh-funds", action="store_true")
    args = ap.parse_args()
    report = {"started": datetime.now(UTC).isoformat()}
    report["funds"] = download_funds(refresh=args.refresh_funds)
    print("funds:", report["funds"], flush=True)
    report["reference"] = download_reference()
    print("reference:", {k: v for k, v in report["reference"].items() if k != "bse"}, flush=True)
    report["official_tri"] = official_tri_attempt()
    print("official TRI:", report["official_tri"], flush=True)
    if not args.skip_archive:
        report["archive"] = download_bhavcopies()
        print("archive:", {k: v for k, v in report["archive"].items() if k != "missing_verified_sessions"},
              "missing verified:", len(report["archive"]["missing_verified_sessions"]), flush=True)
    snapshots = index_history()
    report["index_snapshots"] = {name: len(frame) for name, frame in snapshots["frames"].items()}
    report["index_snapshots_unavailable"] = snapshots["unavailable"]
    print("index snapshots:", report["index_snapshots"], "unavailable:", len(snapshots["unavailable"]), flush=True)
    (CACHE / "download_report.json").write_text(json.dumps(report, indent=2, default=str), "utf-8")
    return 0


INDEX_SNAPSHOT_START = date(2020, 8, 3)       # Nifty200 Momentum 30 launched in August 2020
INDEX_NAMES = ("NIFTY200 MOMENTUM 30", "NIFTY 50")


def index_history(http=None) -> dict:
    """Official NSE daily index snapshots (price + dividend yield) for the Momentum 30 / Nifty 50 references."""
    from trading_system.data.nifty_indices import NseIndexSnapshotArchive
    store = BarStore(CACHE / "index_snapshots.sqlite")
    try:
        archive = NseIndexSnapshotArchive(http or nse_http(), documents=store)
        frames = archive.history(INDEX_NAMES, INDEX_SNAPSHOT_START, END)
        return {"frames": frames, "unavailable": {str(k): v[:200] for k, v in archive.unavailable.items()}}
    finally:
        store.close()


def official_tri_attempt() -> str:
    """One polite attempt at the official niftyindices TRI (redirected to a login page since 2026-11-08)."""
    from trading_system.data.nifty_indices import fetch_official_tri, nifty_http
    try:
        series, _ = fetch_official_tri(nifty_http(), "NIFTY200 MOMENTUM 30", date(2021, 1, 1), date(2021, 2, 1))
        return f"available ({len(series)} rows)"
    except Exception as exc:  # reported, never fatal
        return f"{type(exc).__name__}: {str(exc)[:200]}"



YAHOO_SPLITS = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}.NS?range=max&interval=1mo&events=split"


def yahoo_split_events(symbols, *, http=None, offline: bool = False) -> dict:
    """Yahoo split/bonus events per NSE symbol (cached). ``None`` = Yahoo has no usable history."""
    out, client = {}, None
    for symbol in sorted(set(symbols)):
        path = CACHE / "yahoo_splits" / f"{symbol.replace('&', '_')}.json.gz"
        if not path.exists():
            if offline:
                raise DataUnavailableError(f"Yahoo split events for {symbol} not cached; run --audit first")
            client = client or http or _plain_http()
            url = YAHOO_SPLITS.format(symbol=symbol.replace("&", "%26"))
            try:
                response = client.get(url)
                _store_json(path, url, response.content)
            except DataUnavailableError as exc:
                path.parent.mkdir(parents=True, exist_ok=True)
                _store_json(path, url, json.dumps({"error": str(exc)[:200]}).encode())
        payload = load_json(path)["payload"]
        events = []
        try:
            raw = payload["chart"]["result"][0].get("events", {}).get("splits", {})
            for item in raw.values():
                day = pd.Timestamp(item["date"], unit="s", tz="UTC").tz_convert("Asia/Kolkata").tz_localize(None)
                events.append({"date": day.normalize(), "ratio": item["numerator"] / item["denominator"]})
        except (KeyError, TypeError, IndexError, ZeroDivisionError):
            events = None
        out[symbol] = events
    return out



def repair_two_digit_year(day: date) -> dict:
    """Re-fetch a legacy bhavcopy whose TIMESTAMP uses a 2-digit year and cache a copy with only that field
    rewritten to the 4-digit form (disclosed in the audit; prices untouched)."""
    import io
    import zipfile

    from trading_system.data.nse_archive import legacy_bhavcopy_url, parse_legacy_bhavcopy
    url = legacy_bhavcopy_url(day)
    response = nse_http().get(url)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        (member,) = [i for i in archive.infolist() if i.filename.lower().endswith(".csv")]
        text = archive.read(member).decode("utf-8-sig")
    import re
    short, full = day.strftime("%d-%b-%y"), day.strftime("%d-%b-%Y").upper()
    fixed, count = re.subn("," + re.escape(short) + ",", "," + full + ",", text, flags=re.IGNORECASE)
    if not count:
        raise SchemaError(f"{day}: expected 2-digit-year stamp {short} not found")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr(member.filename, fixed)
    content = buffer.getvalue()
    frame = parse_legacy_bhavcopy(content, day)
    store = BarStore(CACHE / "nse_archive.sqlite")
    try:
        store.put_document(NseBhavcopyArchive.name, f"legacy/{day.isoformat()}", url + "#timestamp-2-digit-year-repaired",
                           content, response.fetched_at)
    finally:
        store.close()
    return {"date": str(day), "rows": len(frame), "original_sha256": hashlib.sha256(response.content).hexdigest(),
            "repair": f"TIMESTAMP {short} -> {full}"}

if __name__ == "__main__":
    raise SystemExit(main())
