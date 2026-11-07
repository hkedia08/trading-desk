"""Cache official NSE index reports using the official BSE session calendar."""

import csv
import hashlib
import io
import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
OUTPUT = ROOT / "all-index-ml"
SOURCE = OUTPUT / "source"
SENSEX = SOURCE / "sensex_bse_2019_2026.csv"
OLD_MANIFEST = PROJECT / "all-index-month" / "source_manifest.json"
ENDPOINT = "https://archives.nseindia.com/content/indices/ind_close_all_{date}.csv"
HEADERS = {"User-Agent": "Mozilla/5.0"}
INTERVAL_SECONDS = 0.15
lock = threading.Lock()
last_request = 0.0
blocked = threading.Event()


def verify_report(content, day):
    rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))
    expected_columns = {
        "Index Name", "Index Date", "Open Index Value", "High Index Value",
        "Low Index Value", "Closing Index Value",
    }
    if not rows or not expected_columns.issubset(rows[0]):
        raise ValueError(f"{day}: invalid NSE report schema")
    if len(rows) < 20:
        raise ValueError(f"{day}: suspiciously few indexes")
    names = [row["Index Name"].strip().casefold() for row in rows]
    date_values = {row["Index Date"] for row in rows}
    if len(set(names)) != len(names) or len(date_values) != 1 or "nifty 50" not in names:
        raise ValueError(f"{day}: duplicate indexes, inconsistent dates, or missing Nifty 50")
    raw_date = next(iter(date_values))
    for date_format in ("%d-%m-%Y", "%m-%d-%Y"):
        try:
            parsed = datetime.strptime(raw_date, date_format).date().isoformat()
        except ValueError:
            continue
        if parsed == day:
            return len(rows), date_format
    raise ValueError(f"{day}: embedded date {raw_date!r} does not match the requested report")


def fetch(day):
    global last_request
    date = datetime.strptime(day, "%Y-%m-%d")
    url = ENDPOINT.format(date=date.strftime("%d%m%Y"))
    path = SOURCE / f"nse_indices_{day}.csv"
    if path.exists():
        content = path.read_bytes()
        rows, date_format = verify_report(content, day)
    else:
        content = None
        last_error = None
        for attempt in range(3):
            if blocked.is_set():
                raise RuntimeError("Collection stopped after an access or rate-limit failure")
            with lock:
                wait = INTERVAL_SECONDS - (time.monotonic() - last_request)
                if wait > 0:
                    time.sleep(wait)
                last_request = time.monotonic()
            try:
                request = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(request, timeout=30) as response:
                    content = response.read()
                rows, date_format = verify_report(content, day)
                break
            except urllib.error.HTTPError as error:
                if error.code in (403, 429):
                    blocked.set()
                    raise RuntimeError(f"{day}: NSE returned HTTP {error.code}; stopping") from error
                if error.code == 404:
                    raise RuntimeError(f"{day}: NSE report was not found") from error
                last_error = error
            except (urllib.error.URLError, TimeoutError) as error:
                last_error = error
            time.sleep(2 * (attempt + 1))
        if content is None:
            raise RuntimeError(f"{day}: download failed after retries: {last_error}")
        temporary = path.with_suffix(".part")
        temporary.write_bytes(content)
        temporary.replace(path)
    return {
        "date": day,
        "path": str(path.relative_to(PROJECT)),
        "url": url,
        "sha256": hashlib.sha256(content).hexdigest(),
        "rows": rows,
        "embedded_date_format": date_format,
    }


def main():
    SOURCE.mkdir(parents=True, exist_ok=True)
    bse_rows = list(csv.DictReader(io.StringIO(SENSEX.read_text(encoding="utf-8-sig"))))
    sessions = sorted(datetime.strptime(row["Date"], "%d-%B-%Y").date().isoformat() for row in bse_rows)
    if len(sessions) < 1500 or len(sessions) != len(set(sessions)) or sessions[-1] != "2026-11-05":
        raise ValueError("The official Sensex calendar is missing data, duplicated, or incomplete")

    previous = json.loads(OLD_MANIFEST.read_text(encoding="utf-8"))
    cached = {}
    for entry in previous["sources"]:
        if entry["provider"] != "NSE":
            continue
        path = PROJECT / entry["path"]
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError(f"Existing NSE report checksum changed: {path}")
        _, date_format = verify_report(content, entry["date"])
        cached[entry["date"]] = {key: entry[key] for key in ("date", "path", "url", "sha256", "rows")}
        cached[entry["date"]]["embedded_date_format"] = date_format

    completed = {day: cached[day] for day in sessions if day in cached}
    pending = [day for day in sessions if day not in completed]
    failures = []
    print(f"Collecting {len(pending)} NSE reports; reusing {len(completed)} verified reports.", flush=True)
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(fetch, day): day for day in pending}
        for number, future in enumerate(as_completed(futures), 1):
            day = futures[future]
            try:
                completed[day] = future.result()
            except (ValueError, RuntimeError, OSError, UnicodeError, csv.Error) as error:
                failures.append({"date": day, "error": str(error)})
                if len(failures) <= 10:
                    print(f"FAILED {day}: {error}", flush=True)
            if number % 100 == 0 or number == len(pending):
                print(f"Processed {number}/{len(pending)}; failures={len(failures)}.", flush=True)

    manifest = {
        "source": "NSE daily index reports and BSE Sensex OHLC",
        "calendar": "Dates in BSE Sensex history; no filling of missing reports.",
        "sensex_url": "https://api.bseindia.com/BseIndiaAPI/api/ProduceCSVForDate/w?strIndex=SENSEX&dtFromDate=01%2F01%2F2019&dtToDate=05%2F11%2F2026&period=D",
        "sensex_path": str(SENSEX.relative_to(PROJECT)),
        "sensex_sha256": hashlib.sha256(SENSEX.read_bytes()).hexdigest(),
        "requested_sessions": len(sessions),
        "completed_sessions": len(completed),
        "sources": [completed[day] for day in sorted(completed)],
        "failures": sorted(failures, key=lambda x: x["date"]),
    }
    (OUTPUT / "source_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if failures:
        raise SystemExit(f"Official NSE data incomplete: {len(failures)} reports failed.")
    print(f"Complete: {len(completed)} official NSE reports.", flush=True)


if __name__ == "__main__":
    main()
