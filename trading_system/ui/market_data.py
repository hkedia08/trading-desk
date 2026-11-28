"""Read-only market-data, coverage, review-queue and sector accessors for the dashboard."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from .cache import SnapshotCache, fingerprint
from .config import OFFICIAL_SOURCES, OPTIONAL_SOURCES
from .readonly import Issues, loads, num, query, read_csv, read_json


def latest_prices(db: Path, issues: Issues, market: str, symbols: list[str]) -> dict[str, dict[str, Any]]:
    if not symbols:
        return {}
    marks = ",".join("?" * len(symbols))
    sql = ("SELECT symbol, source, MAX(date) AS date, close FROM bars WHERE market = ? "  # noqa: S608 - placeholders
           f"AND symbol IN ({marks}) AND close IS NOT NULL GROUP BY symbol, source")
    rows = query(db, sql, (market, *symbols), issues=issues, source="market_data.sqlite")
    best: dict[str, dict[str, Any]] = {}
    for r in rows:
        cur = best.get(r["symbol"])
        key = (r["date"], r["source"] in OFFICIAL_SOURCES)
        if cur is None or key > (cur["date"], cur["source"] in OFFICIAL_SOURCES):
            best[r["symbol"]] = {"price": num(r["close"]), "date": r["date"], "source": r["source"]}
    return best


def price_history(db: Path, issues: Issues, market: str, symbol: str,
                  start: str | None = None) -> list[tuple[str, float]]:
    rows = query(db,
                 "SELECT date, source, close FROM bars WHERE market = ? AND symbol = ? AND date >= ? "
                 "AND close IS NOT NULL ORDER BY date", (market, symbol, start or "0000"), issues=issues,
                 source="market_data.sqlite")
    by_day: dict[str, tuple[bool, float]] = {}
    for r in rows:
        v = num(r["close"])
        if v is None:
            continue
        official = r["source"] in OFFICIAL_SOURCES
        cur = by_day.get(r["date"])
        if cur is None or (official and not cur[0]):
            by_day[r["date"]] = (official, v)
    return [(d, v) for d, (_, v) in sorted(by_day.items())]


def data_coverage(db: Path, issues: Issues, market: str) -> dict[str, Any]:
    rows = query(db,
                 "SELECT source, COUNT(DISTINCT symbol) AS symbols, MIN(start) AS first, MAX(end) AS last, "
                 "MAX(updated_at) AS updated FROM coverage WHERE market = ? GROUP BY source", (market,),
                 issues=issues, source="market_data.sqlite")
    fetches = query(db,
                    "SELECT symbol, source, fetched_at, rows, inserted, updated, basis, meta_json FROM fetches "
                    "WHERE market = ? ORDER BY fetch_id DESC LIMIT 400", (market,), issues=issues,
                    source="market_data.sqlite")
    notes = []
    for f in fetches:
        meta = loads(f.get("meta_json"), {}) or {}
        for n in meta.get("notes") or []:
            if "unavailable" in n or "missing" in n or "rejected" in n:
                notes.append({"symbol": f["symbol"], "source": f["source"], "at": f["fetched_at"], "note": n})
        rejected = meta.get("rejected_non_session_dates") or []
        if rejected:
            notes.append({"symbol": f["symbol"], "source": f["source"], "at": f["fetched_at"],
                          "note": f"rejected non-session dates: {', '.join(map(str, rejected[:5]))}"})
    revisions = query(db,
                      "SELECT symbol, source, field, rows, first_date, last_date, max_rel_change FROM revisions "
                      "WHERE market = ? ORDER BY fetch_id DESC LIMIT 50", (market,), issues=issues,
                      source="market_data.sqlite")
    return {"sources": rows, "notes": notes[:60], "revisions": revisions,
            "fetches": len(fetches), "last_fetch": fetches[0]["fetched_at"] if fetches else None}


def source_coverage(runs: list[dict[str, Any]], steps: dict[str, list[dict[str, Any]]],
                    market: str) -> dict[str, Any] | None:
    """``sources`` from the market's latest ``data_refresh`` step: provider per instrument, fallbacks,
    cross-check mismatches and optional-source configuration (recorded by the run)."""
    for r in runs:
        if r.get("market") != market:
            continue
        for st in steps.get(r["run_id"], []):
            out = st.get("output")
            if st.get("name") == "data_refresh" and isinstance(out, dict) and isinstance(out.get("sources"), dict):
                src = dict(out["sources"])
                instruments = src.get("instruments") or {}
                return {"run_id": r["run_id"], "session": r.get("session_date"), "at": st.get("started_at"),
                        "by_source": src.get("by_source") or {},
                        "cross_check_issues": src.get("cross_check_issues") or {},
                        "secondary_checks": src.get("secondary_checks") or {},
                        "fallbacks": src.get("fallbacks") or {},
                        "configured": src.get("configured") or {},
                        "failed": out.get("failed") or {},
                        "references": dict(Counter(str(v.get("reference")) for v in instruments.values()
                                                   if isinstance(v, dict) and v.get("reference")))}
    return None


def optional_sources(coverages: list[dict[str, Any] | None]) -> list[dict[str, Any]]:
    """Configured / not configured per optional source, as recorded by the latest runs."""
    recorded: dict[str, str] = {}
    when: str | None = None
    for cov in coverages:
        if cov and isinstance(cov.get("configured"), dict) and "error" not in cov["configured"] \
                and (when is None or str(cov.get("at")) > when):
            recorded, when = {str(k): str(v) for k, v in cov["configured"].items()}, str(cov.get("at"))
    return [{"name": name, "label": label, "state": recorded.get(name, "unknown (no run recorded it yet)"),
             "configured": recorded.get(name) == "configured", "as_of": when}
            for name, label in OPTIONAL_SOURCES.items()]


def action_reviews(review_file: Path, issues: Issues) -> dict[str, Any]:
    """The corporate-action review queue (``markets/<M>/corporate_action_review.json``), read only."""
    data = read_json(review_file, issues=issues)
    items = data.get("items") if isinstance(data, dict) else None
    rows = [{"key": k, **v} for k, v in sorted(items.items()) if isinstance(v, dict)] \
        if isinstance(items, dict) else []
    pending = [r for r in rows if r.get("status") == "pending"]
    pending.sort(key=lambda r: (r.get("action") != "freeze", str(r.get("symbol"))))
    resolved = sorted((r for r in rows if r.get("status") == "resolved"),
                      key=lambda r: str(r.get("resolved_at") or ""), reverse=True)
    return {"pending": pending, "resolved": resolved[:20],
            "frozen": sum(1 for r in pending if r.get("action") == "freeze")}


def sectors(reference_dir: Path, cache: SnapshotCache, issues: Issues, market: str) -> dict[str, str]:
    """GICS sector per U.S. symbol from the cached S&P 500 constituents file (none for India: NSE's
    industry list is not cached by the data layer)."""
    if market != "US":
        return {}
    path = reference_dir / "US" / "sp500" / "sp500-current.csv"

    def compute(iss: Issues) -> dict[str, str]:
        out: dict[str, str] = {}
        for r in read_csv(path, issues=iss):
            sym, sector = str(r.get("Symbol") or "").strip().upper(), str(r.get("GICS Sector") or "").strip()
            if sym and sector:
                out[sym] = out[sym.replace(".", "-")] = out[sym.replace(".", "")] = sector
        return out

    return cache.get(("sectors", market), fingerprint([path]), compute, issues, ttl=86400)
