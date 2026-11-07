"""Cache official daily reports for the previously explored Indian indexes."""

import csv
import hashlib
import io
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "all-index-month"
SOURCE = OUTPUT / "source"
IST = timezone(timedelta(minutes=330))
BSE_URL = (
    "https://api.bseindia.com/BseIndiaAPI/api/ProduceCSVForDate/w?"
    "strIndex=SENSEX&dtFromDate=01%2F09%2F2026&dtToDate=05%2F11%2F2026&period=D"
)


def download(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bseindia.com/"},
    )
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt:
                raise
            print(f"Retrying {url}: {error}", flush=True)
            time.sleep(2)
    raise AssertionError("Unreachable retry state.")


def main():
    SOURCE.mkdir(parents=True, exist_ok=True)
    payload = json.loads(
        (ROOT / "nifty_yahoo_2025-11-01_to_2026-11-05.json").read_text(encoding="utf-8")
    )
    result = payload["chart"]["result"][0]
    sessions = sorted(
        {
            datetime.fromtimestamp(timestamp, IST).date().isoformat()
            for timestamp in result["timestamp"]
            if "2026-09-01"
            <= datetime.fromtimestamp(timestamp, IST).date().isoformat()
            <= "2026-11-05"
        }
    )
    if sessions[0] != "2026-09-01" or sessions[-1] != "2026-11-05":
        raise ValueError("The reference trading-session calendar has incomplete endpoints.")

    manifest = []
    for number, day in enumerate(sessions, 1):
        date = datetime.strptime(day, "%Y-%m-%d")
        filename = f"nse_indices_{day}.csv"
        previous = ROOT / filename
        path = previous if previous.exists() else SOURCE / filename
        url = f"https://archives.nseindia.com/content/indices/ind_close_all_{date:%d%m%Y}.csv"
        if not path.exists():
            path.write_bytes(download(url))
            time.sleep(0.15)
        content = path.read_bytes()
        rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))
        if len(rows) < 24 or len({row["Index Name"] for row in rows}) != len(rows):
            raise ValueError(f"Invalid or duplicate index records in {filename}.")
        dates = {
            datetime.strptime(row["Index Date"], "%d-%m-%Y").date().isoformat()
            for row in rows
        }
        if dates != {day}:
            raise ValueError(f"Unexpected embedded dates in {filename}: {dates}.")
        manifest.append(
            {
                "provider": "NSE",
                "date": day,
                "path": str(path.relative_to(ROOT)),
                "url": url,
                "sha256": hashlib.sha256(content).hexdigest(),
                "rows": len(rows),
            }
        )
        if number % 10 == 0 or number == len(sessions):
            print(f"Validated {number}/{len(sessions)} NSE sessions.", flush=True)

    sensex_path = SOURCE / "sensex_bse_2026-09-01_to_2026-11-05.csv"
    if not sensex_path.exists():
        sensex_path.write_bytes(download(BSE_URL))
    content = sensex_path.read_bytes()
    rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))
    actual_dates = sorted(
        datetime.strptime(row["Date"], "%d-%B-%Y").date().isoformat() for row in rows
    )
    if actual_dates != sessions:
        raise ValueError("BSE and NSE session dates differ; investigate before comparison.")
    manifest.append(
        {
            "provider": "BSE",
            "date": "2026-09-01 through 2026-11-05",
            "path": str(sensex_path.relative_to(ROOT)),
            "url": BSE_URL,
            "sha256": hashlib.sha256(content).hexdigest(),
            "rows": len(rows),
        }
    )
    (OUTPUT / "source_manifest.json").write_text(
        json.dumps({"sessions": sessions, "sources": manifest}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Complete: {len(sessions)} NSE reports and matching BSE Sensex history.")


if __name__ == "__main__":
    main()
