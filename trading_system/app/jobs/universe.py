"""``universe_refresh`` (monthly): official listings + symbol changes, snapshots with provenance, diffs.

For each market the job downloads the official lists (NSE ``EQUITY_L.csv`` + ``eq_etfseclist.csv``;
Nasdaq Trader ``nasdaqlisted.txt`` + ``otherlisted.txt``) and, for India, the official NSE symbol-change
list, then:

* stores a dated listing snapshot (+ ``latest.json``) with source URLs, sha256 and fetch time under
  ``<state_dir>/universe/<M>/`` and the symbol-change file under ``<state_dir>/universe/IN/``;
* reports counts and the diff against the previous snapshot (new listings, removed, renamed);
* updates ``removed.json`` (symbols that left the official listings), which the daily pipeline's
  holdings guard uses to freeze delisted holdings;
* alerts (WARNING) on held symbols that disappeared from the listings without an official rename.
  Renamed NSE holdings are migrated automatically by the daily settle step.

It never trades. The daily strategies still fetch fresh official lists on rebalance days; this job is
the independent monthly audit trail. A failed market is retried on the next scheduler tick.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.layout import StateLayout
from trading_system.core.models import Market
from trading_system.data.symbol_changes import ListingSnapshot, ListingStore, SymbolChangeFeed, atomic_write_json
from trading_system.data.universe import (
    build_nse_etf_universe,
    build_nse_universe,
    build_us_universe,
    fetch_listing_documents,
    listed_nse_symbols,
    listed_us_symbols,
)
from trading_system.ops.maintenance import JobContext, MaintenanceJob, register

log = logging.getLogger("trading_system.app.jobs.universe")

INTERVAL = timedelta(days=30)
FIRST_RUN_RENAME_WINDOW = timedelta(days=35)


def make_http(market: Market) -> Any:
    if market is Market.IN:
        from trading_system.data.providers.nse import nse_http

        return nse_http()
    from trading_system.data.providers.nasdaq import nasdaq_http

    return nasdaq_http()


def held_symbols(state_db: Path, market: Market) -> set[str]:
    """Holdings recorded by the daily report step (broker-agnostic); empty before the first run."""
    from trading_system.ops.state import StateStore

    if not Path(state_db).exists():
        return set()
    try:
        _, rows = StateStore(state_db, read_only=True).latest_positions(market.value)
    except Exception as exc:
        log.warning("could not read holdings from %s: %s", state_db, exc)
        return set()
    return {str(r["symbol"]) for r in rows if float(r.get("quantity") or 0)}


def delisting_evidence(state_dir: Path, market: Market, symbol: str) -> dict[str, Any] | None:
    """Official delisting record cached by ``reference_data_refresh`` (NSE delisted list / SEC Form 25)."""
    try:
        from trading_system.app.jobs.reference_data import nse_delisting_evidence, sec_delisting_evidence

        if market is Market.IN:
            record = nse_delisting_evidence(state_dir, symbol)
            if record:
                return {**record, "summary": f"NSE delisted list: {record['reason'] or 'delisted'} on "
                                             f"{record['delisted_on']}"}
            return None
        sec = sec_delisting_evidence(state_dir, symbol)
        if sec and sec["form25_filings"]:
            last = sec["form25_filings"][-1]
            return {**sec, "summary": f"SEC Form {last['form']} filed {last['filed']} (CIK {sec['cik']})"}
        if sec:
            return {**sec, "summary": f"no SEC Form 25 in the cached quarters for CIK {sec['cik']} "
                                      "(a rename is possible)"}
    except Exception as exc:  # evidence is best-effort; never blocks the refresh
        log.warning("delisting evidence lookup failed for %s: %s", symbol, exc)
    return None


def refresh_market(state_dir: Path, market: Market, *, now: datetime, http: Any,
                   held: Iterable[str]) -> tuple[dict[str, Any], list[tuple[str, str, str, dict[str, Any]]]]:
    """Fetch, snapshot and diff one market. Returns ``(summary, alerts)``."""
    directory = StateLayout(state_dir).universe_dir(market)
    store = ListingStore(directory)
    previous = store.latest()
    texts, docs = fetch_listing_documents(http, market)
    if market is Market.IN:
        listed = listed_nse_symbols(texts["EQUITY_L.csv"], texts["eq_etfseclist.csv"])
        nse = build_nse_universe(texts["EQUITY_L.csv"], texts["eq_etfseclist.csv"])
        counts = dict(nse.counts)
        # ISINs for mapping BSE corporate actions to NSE holdings (corporate_action_watch).
        members = list(nse.members) + list(build_nse_etf_universe(texts["eq_etfseclist.csv"]).members)
        atomic_write_json(directory / "isins.json", {
            "fetched_at": now.isoformat(), "sources": [{"name": d.name, "url": d.url, "sha256": d.sha256}
                                                       for d in docs],
            "isins": dict(sorted({m.symbol: [m.isin] for m in members if m.isin}.items()))})
    else:
        listed = listed_us_symbols(texts["nasdaqlisted.txt"], texts["otherlisted.txt"])
        counts = dict(build_us_universe(texts["nasdaqlisted.txt"], texts["otherlisted.txt"]).counts)
    counts["listed_symbols"] = len(listed)
    renamed: dict[str, str] = {}
    changes_status: dict[str, Any] = {}
    if market is Market.IN:
        feed = SymbolChangeFeed(directory, lambda: http, clock=lambda: now)
        changes_status = feed.refresh(force=True)
        since = (previous.fetched_at.date() if previous is not None else (now - FIRST_RUN_RENAME_WINDOW).date())
        for change in feed.cached():
            if since < change.effective <= now.date():
                renamed[change.old] = change.new
    snapshot = ListingSnapshot(market, now, frozenset(listed), tuple(
        {"name": d.name, "url": d.url, "sha256": d.sha256,
         "fetched_at": d.fetched_at.isoformat() if d.fetched_at else None} for d in docs), counts)
    diff = store.save(snapshot, renamed=renamed)
    held_set = {s.upper() for s in held}
    missing = sorted(held_set - listed)
    renamed_held = {s: renamed[s] for s in missing if s in renamed}
    vanished = [s for s in missing if s not in renamed]
    summary: dict[str, Any] = {
        "listed": len(listed), "common_equity": counts.get("common_equity_candidates",
                                                           counts.get("common_stock_candidates")),
        "added": len(diff["added"]), "removed": len(diff["removed"]), "renamed": renamed,
        "previous_snapshot": diff["previous"], "held": len(held_set), "held_missing": vanished,
        "held_renamed": renamed_held, "symbol_changes": changes_status,
        "sample_added": diff["added"][:20], "sample_removed": diff["removed"][:20]}
    alerts: list[tuple[str, str, str, dict[str, Any]]] = []
    for symbol in vanished:
        hint = ("" if market is Market.IN else
                " The U.S. has no free official rename feed; check whether it was renamed or acquired.")
        evidence = delisting_evidence(state_dir, market, symbol)
        if evidence:
            hint += f" Official delisting evidence: {evidence['summary']}."
        alerts.append(("WARNING", f"Held {symbol} absent from official {market.value} listings",
                       f"{symbol} is held but no longer on the official listings ({', '.join(d.name for d in docs)}). "
                       f"The daily run freezes it (no trading, valued at its last mark).{hint}",
                       {"symbol": symbol, **({"delisting_evidence": evidence} if evidence else {})}))
    for old, new in renamed_held.items():
        alerts.append(("INFO", f"Held {old} renamed to {new}",
                       "Official NSE symbol change; the daily settle step migrates the holding automatically.",
                       {"old": old, "new": new}))
    alerts.append(("INFO", f"Universe refreshed ({market.value})",
                   f"{len(listed)} listed symbols, {summary['common_equity']} common equities; "
                   f"{len(diff['added'])} new, {len(diff['removed'])} removed, {len(renamed)} renamed since "
                   f"{diff['previous'] or 'first snapshot'}.", {k: v for k, v in summary.items()
                                                                 if k not in ("sample_added", "sample_removed")}))
    return summary, alerts


def run_universe_refresh(state_dir: Path, now: datetime, *, alerts: Any, held: Callable[[Market], set[str]],
                         http_factory: Callable[[Market], Any] = make_http,
                         markets: Iterable[Market] = (Market.IN, Market.US)) -> dict[str, Any]:
    out: dict[str, Any] = {}
    failed: list[str] = []
    for market in markets:
        try:
            summary, messages = refresh_market(state_dir, market, now=now, http=http_factory(market),
                                               held=held(market))
        except Exception as exc:
            log.exception("universe refresh failed for %s", market.value)
            out[market.value] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            failed.append(f"{market.value}: {type(exc).__name__}: {exc}")
            continue
        out[market.value] = {"ok": True, **summary}
        for level, title, body, details in messages:
            try:
                alerts.maintenance(level, title, body, market=market.value, details=details)
            except Exception:
                log.exception("could not alert %r", title)
    if failed:
        raise RuntimeError("universe refresh incomplete (retried next tick): " + "; ".join(failed))
    return out


def universe_refresh(ctx: JobContext) -> dict[str, Any]:
    state_db = Path(ctx.settings.paths.state_db)
    return run_universe_refresh(Path(ctx.state_dir), ctx.now, alerts=ctx.alerts,
                                held=lambda market: held_symbols(state_db, market))


register(MaintenanceJob(
    "universe_refresh", INTERVAL, universe_refresh,
    "Monthly: official NSE/Nasdaq listings + NSE symbol changes -> snapshots, diffs, held-symbol alerts"))
