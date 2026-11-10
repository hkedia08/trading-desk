"""Data acquisition for the SEC-based U.S. research addendum (no strategy is evaluated here).

* ``tiingo``: Tiingo EOD histories for point-in-time S&P 500 members that Yahoo lacks (mostly acquired or
  delisted). Free tier is ~50 requests/hour, so requests are spaced ``TIINGO_SPACING`` seconds apart, cached
  per symbol (also "no data" answers), and a refusal (401/403/429) stops the run without caching. Resumable.
* ``sec``: SEC EDGAR companyfacts (only the tags the research needs) and 8-K Item 2.02 (earnings release)
  acceptance times per CIK, cached as small gzipped subsets. 8 requests/second (SEC limit 10).
* ``cikmap``: historical ticker -> CIK map (current SEC list, plus removed members' names from Wikipedia's
  S&P 500 change log matched to SEC's entity-name list), validated later against filings.

Credentials come from ``trading_system.secrets`` (env or OS keyring); they are never logged or cached.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

from trading_system.data.errors import AccessDeniedError, DataError, TransientSourceError  # noqa: E402

CACHE = ROOT / ".us-strategy-data-cache"
TIINGO_DIR = CACHE / "tiingo"
SEC_DIR = CACHE / "sec"
TIINGO_START, TIINGO_END = date(2005, 1, 1), date(2026, 11, 5)
TIINGO_SPACING = 76.0  # seconds: 47 requests/hour < 50/hour free tier
FACT_TAGS = {
    "us-gaap": ["Assets", "GrossProfit", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax", "CostOfRevenue",
                "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices", "NetIncomeLoss", "ProfitLoss",
                "StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                "Liabilities"],
    "dei": ["EntityCommonStockSharesOutstanding"],
}


def permanent_404(exc: Exception) -> bool:
    """Only a confirmed HTTP 404 is cached as "no data"; anything else is re-raised and retried later."""
    from trading_system.data.errors import DataUnavailableError

    return isinstance(exc, DataUnavailableError) and "HTTP 404" in str(exc)


def _write_gz(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh)
    tmp.replace(path)


def read_gz(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- Tiingo


def tiingo_candidates(path: Path = CACHE / "tiingo_candidates_2010.csv") -> list[str]:
    frame = pd.read_csv(path)
    return sorted(frame.loc[frame["cov_with_1y_history"] > 0, "sym"].astype(str))


def fetch_tiingo(symbols: list[str], spacing: float = TIINGO_SPACING) -> dict:
    from trading_system.data.providers.tiingo import TiingoProvider, tiingo_ticker
    from trading_system.secrets import lookup

    key = lookup("tiingo")
    if not key:
        raise SystemExit("Tiingo key not configured (TS_TIINGO_API_KEY or keyring trading_system/tiingo).")
    provider = TiingoProvider(key, max_requests=10_000)
    status = {"candidates": len(symbols), "cached": 0, "requested": 0, "no_data": 0, "stopped": None}
    for symbol in symbols:
        path = TIINGO_DIR / f"{symbol}.json.gz"
        if path.exists():
            status["cached"] += 1
            continue
        if status["requested"]:
            time.sleep(spacing)
        status["requested"] += 1
        try:
            payload, url, fetched_at = provider.raw_history(tiingo_ticker(symbol), TIINGO_START, TIINGO_END)
            envelope = {"symbol": symbol, "url": url, "fetched_at": fetched_at.isoformat(), "payload": payload,
                        "sha256": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()}
        except (TransientSourceError, AccessDeniedError) as exc:  # refusal or rate limit: stop, cache nothing
            status["stopped"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            break
        except DataError as exc:
            if not permanent_404(exc):
                raise
            envelope = {"symbol": symbol, "fetched_at": datetime.now(UTC).isoformat(), "error": str(exc)[:300]}
            status["no_data"] += 1
        _write_gz(path, envelope)
        print(f"tiingo {status['requested']}: {symbol} {'no data' if 'error' in envelope else 'ok'}", flush=True)
    print(json.dumps(status), flush=True)
    return status


# --------------------------------------------------------------------------- SEC


def sec_client():
    from trading_system.data.sec_edgar import sec_contact, sec_http

    return sec_http(sec_contact())


def company_tickers() -> dict[str, int]:
    raw = read_gz(SEC_DIR / "company_tickers.json.gz") if (SEC_DIR / "company_tickers.json.gz").exists() else None
    if raw is None:
        from trading_system.data.sec_edgar import SEC_TICKERS_URL

        raw = json.loads(sec_client().get(SEC_TICKERS_URL).content)
        _write_gz(SEC_DIR / "company_tickers.json.gz", raw)
    return {str(v["ticker"]).upper().replace(".", "-"): int(v["cik_str"]) for v in raw.values()}


def fetch_facts(ciks: list[int], http=None) -> dict:
    """companyfacts subset per CIK: only FACT_TAGS (keeps the cache small); 404 cached as no data."""
    from trading_system.data.sec_edgar import SEC_FACTS_URL

    http = http or sec_client()
    status = {"ciks": len(ciks), "cached": 0, "fetched": 0, "no_data": 0}
    for i, cik in enumerate(ciks, 1):
        path = SEC_DIR / "facts" / f"{cik}.json.gz"
        if path.exists():
            status["cached"] += 1
            continue
        url = SEC_FACTS_URL.format(cik=cik)
        try:
            response = http.get(url)
            full = json.loads(response.content)
            subset = {"cik": full.get("cik"), "entityName": full.get("entityName"), "url": url,
                      "fetched_at": response.fetched_at.isoformat(),
                      "sha256": hashlib.sha256(response.content).hexdigest(), "facts": {}}
            for taxonomy, tags in FACT_TAGS.items():
                root = (full.get("facts") or {}).get(taxonomy) or {}
                subset["facts"][taxonomy] = {t: root[t] for t in tags if t in root}
            status["fetched"] += 1
        except DataError as exc:
            if not permanent_404(exc):
                raise  # refusal, outage or schema change: never cache it as "no data"
            subset = {"cik": cik, "url": url, "error": str(exc)[:300]}
            status["no_data"] += 1
        _write_gz(path, subset)
        if i % 100 == 0:
            print(f"sec facts {i}/{len(ciks)} {status}", flush=True)
    return status


def _submission_rows(block: dict) -> list[dict]:
    keys = ("accessionNumber", "filingDate", "acceptanceDateTime", "form", "items")
    columns = [block.get(k, []) for k in keys]
    return [dict(zip(keys, values, strict=False)) for values in zip(*columns, strict=False)]


def fetch_earnings_events(ciks: list[int], http=None) -> dict:
    """Every 8-K/8-K/A with Item 2.02 (results of operations) per CIK, incl. older submission pages."""
    from trading_system.data.sec_edgar import SEC_SUBMISSIONS_URL

    http = http or sec_client()
    status = {"ciks": len(ciks), "cached": 0, "fetched": 0, "no_data": 0, "pages": 0}
    for i, cik in enumerate(ciks, 1):
        path = SEC_DIR / "events" / f"{cik}.json.gz"
        if path.exists():
            status["cached"] += 1
            continue
        url = SEC_SUBMISSIONS_URL.format(cik=cik)
        try:
            response = http.get(url)
            main = json.loads(response.content)
            rows = _submission_rows(main.get("filings", {}).get("recent", {}))
            for extra in main.get("filings", {}).get("files", []):
                page = json.loads(http.get(f"https://data.sec.gov/submissions/{extra['name']}").content)
                rows.extend(_submission_rows(page))
                status["pages"] += 1
            events = [r for r in rows if str(r.get("form", "")).startswith("8-K") and "2.02" in str(r.get("items"))]
            annual = [r for r in rows if r.get("form") in ("10-K", "10-K/A", "10-KT", "20-F", "40-F")]
            payload = {"cik": cik, "name": main.get("name"), "tickers": main.get("tickers"),
                       "formerNames": main.get("formerNames"), "url": url,
                       "fetched_at": response.fetched_at.isoformat(), "earnings_8k": events,
                       "annual_filings": [{"form": r["form"], "filingDate": r["filingDate"]} for r in annual]}
            status["fetched"] += 1
        except DataError as exc:
            if not permanent_404(exc):
                raise  # refusal, outage or schema change: never cache it as "no data"
            payload = {"cik": cik, "url": url, "error": str(exc)[:300]}
            status["no_data"] += 1
        _write_gz(path, payload)
        if i % 100 == 0:
            print(f"sec events {i}/{len(ciks)} {status}", flush=True)
    return status


# --------------------------------------------------------------------------- historical ticker -> CIK

_SUFFIXES = r"\b(the|inc|incorporated|corp|corporation|co|company|companies|ltd|limited|plc|lp|llc|sa|nv|ag|" \
            r"holdings?|group|cos|trust|new|del|de|international|intl)\b"


def normalize_name(name: str) -> str:
    text = str(name).lower().replace("&", " and ")
    text = re.sub(r"\(.*?\)|/[a-z]{2,3}/?$", " ", text)
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    text = re.sub(_SUFFIXES, " ", text)
    return re.sub(r"\s+", " ", text).strip()


def wikipedia_removed_names() -> pd.DataFrame:
    """Removed tickers and security names from Wikipedia's 'List of S&P 500 companies' change table."""
    path = CACHE / "wikipedia_sp500.html.gz"
    if path.exists():
        html = gzip.decompress(path.read_bytes()).decode("utf-8")
    else:
        import urllib.request

        url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
        req = urllib.request.Request(url, headers={"User-Agent": "paper-trading-research/0.1 (research)"})
        html = urllib.request.urlopen(req, timeout=60).read().decode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(html.encode("utf-8")))
    from io import StringIO

    tables = pd.read_html(StringIO(html))
    changes = next(t for t in tables if isinstance(t.columns, pd.MultiIndex) and "Removed" in t.columns.get_level_values(0))
    changes.columns = ["_".join(str(c) for c in col).strip() for col in changes.columns]
    date_col = next(c for c in changes.columns if c.lower().startswith("effective date") or "date" in c.lower())
    out = pd.DataFrame({"date": pd.to_datetime(changes[date_col], errors="coerce"),
                        "ticker": changes[[c for c in changes.columns if c.startswith("Removed") and "Ticker" in c][0]],
                        "name": changes[[c for c in changes.columns if c.startswith("Removed") and "Security" in c][0]]})
    out = out.dropna(subset=["ticker", "name"])
    out["ticker"] = out["ticker"].astype(str).str.upper().str.replace(".", "-", regex=False).str.strip()
    return out


def sec_entity_names() -> pd.DataFrame:
    """SEC's full entity list (current and former names) -> CIK."""
    path = SEC_DIR / "cik-lookup-data.txt.gz"
    if not path.exists():
        raw = sec_client().get("https://www.sec.gov/Archives/edgar/cik-lookup-data.txt").content
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(raw))
    rows = []
    for line in gzip.decompress(path.read_bytes()).decode("latin-1").splitlines():
        name, _, rest = line.rpartition(":")
        name, _, cik = name.rpartition(":") if not rest.strip() else (line.rsplit(":", 2)[0], None, line.rsplit(":", 2)[1])
        try:
            rows.append((name, int(cik)))
        except (TypeError, ValueError):
            continue
    frame = pd.DataFrame(rows, columns=["name", "cik"])
    frame["norm"] = frame["name"].map(normalize_name)
    return frame


def wikipedia_member_ciks() -> dict[str, int]:
    """Symbol -> CIK from the member table of the same dated Wikipedia revision."""
    from io import StringIO

    html = gzip.decompress((CACHE / "wikipedia_sp500.html.gz").read_bytes()).decode("utf-8")
    table = next(t for t in pd.read_html(StringIO(html)) if "CIK" in t.columns and "Symbol" in t.columns)
    return {str(s).upper().replace(".", "-"): int(c) for s, c in zip(table["Symbol"], table["CIK"], strict=True)
            if pd.notna(c)}


MAX_NAME_CANDIDATES = 25


def build_cik_candidates(symbols: list[str]) -> pd.DataFrame:
    """Every candidate CIK per symbol, tiered: 1 = SEC current ticker or Wikipedia member-table CIK,
    2 = exact normalized match of a Wikipedia removed-security name in SEC's entity list, 3 = word-prefix
    match of that name (at most ``MAX_NAME_CANDIDATES``). Selection/validation happens in the research
    loader by the pre-registered filing rule; nothing here decides identity."""
    current = company_tickers()
    member_table = wikipedia_member_ciks()
    removed = wikipedia_removed_names()
    names = sec_entity_names()
    by_norm = names.groupby("norm")["cik"].agg(lambda s: sorted(set(s)))
    norms = sorted(by_norm.index)
    rows = []
    for symbol in symbols:
        before = len(rows)
        if symbol in current:
            rows.append({"symbol": symbol, "cik": current[symbol], "tier": 1, "method": "sec_current_ticker"})
        if symbol in member_table and member_table[symbol] != current.get(symbol):
            rows.append({"symbol": symbol, "cik": member_table[symbol], "tier": 1, "method": "wikipedia_member_cik"})
        for name in removed.loc[removed["ticker"] == symbol, "name"].drop_duplicates():
            target = normalize_name(name)
            if not target:
                continue
            for cik in by_norm.get(target, []):
                rows.append({"symbol": symbol, "cik": cik, "tier": 2, "method": "name_exact", "name": name})
            prefix = [n for n in norms if n != target and n.startswith(target + " ")]
            prefix_ciks = sorted({c for n in prefix for c in by_norm[n]})
            if len(prefix_ciks) <= MAX_NAME_CANDIDATES:
                rows.extend({"symbol": symbol, "cik": c, "tier": 3, "method": "name_prefix", "name": name}
                            for c in prefix_ciks)
        if len(rows) == before:
            rows.append({"symbol": symbol, "cik": None, "tier": None, "method": "unmapped"})
    out = pd.DataFrame(rows).drop_duplicates(subset=["symbol", "cik"], keep="first")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("what", choices=("tiingo", "cikmap", "sec"))
    parser.add_argument("--symbols-file", type=Path)
    args = parser.parse_args(argv)
    if args.what == "tiingo":
        fetch_tiingo(tiingo_candidates())
    elif args.what == "cikmap":
        symbols = pd.read_csv(args.symbols_file)["symbol"].astype(str).tolist()
        build_cik_candidates(symbols).to_csv(CACHE / "cik_candidates.csv", index=False)
    else:
        frame = pd.read_csv(CACHE / "cik_candidates.csv").dropna(subset=["cik"])
        ciks = sorted({int(c) for c in frame["cik"]})
        print(fetch_facts(ciks), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
