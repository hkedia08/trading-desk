"""``corporate_action_watch`` (daily tick): complex corporate actions on holdings -> review queue + alerts.

India: cached BSE corporate actions (refreshed by ``reference_data_refresh``) mapped to held NSE symbols by
ISIN (official ``EQUITY_L.csv``/``eq_etfseclist.csv``, cached weekly in ``universe/IN/isins.json``) or by
identical symbol. U.S.: each held company's SEC EDGAR filing history (needs ``TS_SEC_CONTACT``; at most
``SEC_MAX_COMPANIES`` requests per day at the SEC's 8/s spacing). Findings go to the per-market review queue
(:mod:`trading_system.app.action_review`); the next daily run freezes holdings with pending ``freeze``
items. Never trades, never books anything; every source is optional and a failure keeps the queue as is.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.app.action_review import FREEZE, ReviewStore, india_findings, sec_findings
from trading_system.app.jobs.universe import held_symbols
from trading_system.core.layout import StateLayout
from trading_system.core.models import Market
from trading_system.data.symbol_changes import atomic_write_json, read_json
from trading_system.ops.maintenance import JobContext, MaintenanceJob, register

log = logging.getLogger("trading_system.app.jobs.action_watch")

TICK = timedelta(days=1)
ISIN_MAX_AGE = timedelta(days=7)
SEC_MAX_COMPANIES = 120


def isin_map(state_dir: Path, now: datetime, http_factory: Callable[[], Any] | None) -> dict[str, list[str]]:
    """NSE symbol -> [ISIN] from the official lists (cached; refreshed weekly; stale copy kept on failure)."""
    path = StateLayout(state_dir).universe_dir(Market.IN) / "isins.json"
    cached = read_json(path, {})
    cached = cached if isinstance(cached, dict) else {}
    try:
        fresh = now - datetime.fromisoformat(str(cached.get("fetched_at"))) < ISIN_MAX_AGE
    except ValueError:
        fresh = False
    if fresh or http_factory is None:
        return {k: list(v) for k, v in (cached.get("isins") or {}).items()}
    try:
        from trading_system.data.universe import build_nse_etf_universe, build_nse_universe, fetch_listing_documents

        texts, docs = fetch_listing_documents(http_factory(), Market.IN)
        members = list(build_nse_universe(texts["EQUITY_L.csv"], texts["eq_etfseclist.csv"]).members)
        members += list(build_nse_etf_universe(texts["eq_etfseclist.csv"]).members)
        isins = {m.symbol: [m.isin] for m in members if m.isin}
        write_isins(path, isins, now, [{"name": d.name, "url": d.url, "sha256": d.sha256} for d in docs])
        return isins
    except Exception as exc:
        log.warning("NSE ISIN list refresh failed (cached copy used): %s", exc)
        return {k: list(v) for k, v in (cached.get("isins") or {}).items()}


def write_isins(path: Path, isins: Mapping[str, list[str]], now: datetime, sources: list[dict[str, Any]]) -> None:
    atomic_write_json(path, {"fetched_at": now.isoformat(), "sources": sources, "isins": dict(sorted(isins.items()))})


def _alert(alerts: Any, market: Market, item: Mapping[str, Any]) -> None:
    level = "WARNING" if item["action"] == FREEZE else "INFO"
    what = ("The next daily run freezes it (no trading, valued at its last mark) until you resolve it"
            if item["action"] == FREEZE else "Listed for review only (no freeze)")
    try:
        alerts.maintenance(level, f"Corporate action on held {item['symbol']}: {item['kind']}",
                           f"{item['symbol']}: {item['summary']} ({item['source']}, {item.get('date')}). {what}: "
                           f"python -m trading_system review-actions resolve --market {market.value} --symbol "
                           f"{item['symbol']} --reason \"...\". Terms are never guessed or booked automatically.",
                           market=market.value, details=dict(item))
    except Exception:
        log.exception("could not alert corporate action %s", item.get("key"))


def watch_india(state_dir: Path, now: datetime, held: set[str], *, alerts: Any,
                http_factory: Callable[[], Any] | None) -> dict[str, Any]:
    from trading_system.data.bse import BseCorporateActionFeed

    if not held:
        return {"held": 0, "skipped": "no holdings"}
    feed = BseCorporateActionFeed(StateLayout(state_dir).reference_dir / "IN" / "bse")
    years = [now.year - 1, now.year]
    actions = feed.actions(years)
    if not actions:
        return {"held": len(held), "skipped": "no cached BSE corporate actions yet (reference_data_refresh)"}
    findings = india_findings(actions, feed.scrips(), isin_map(state_dir, now, http_factory), held, now.date())
    store = ReviewStore.for_state_dir(state_dir, Market.IN)
    new = store.upsert(findings, now=now)
    for item in new:
        _alert(alerts, Market.IN, item)
    return {"held": len(held), "bse_actions": len(actions), "findings": len(findings), "new": len(new),
            "pending": len(store.pending())}


def watch_us(state_dir: Path, now: datetime, held: set[str], *, alerts: Any, environ: Mapping[str, str] | None,
             client_factory: Callable[[str, Any], Any] | None) -> dict[str, Any]:
    from trading_system.data.sec_edgar import SecConfigError, SecEdgarClient, sec_contact

    if not held:
        return {"held": 0, "skipped": "no holdings"}
    try:
        contact = sec_contact(environ=environ)
    except SecConfigError:
        return {"held": len(held), "skipped": "SEC contact not configured (TS_SEC_CONTACT or keyring sec_contact)"}
    from trading_system.data.store import BarStore

    layout = StateLayout(state_dir)
    db = layout.reference_db
    db.parent.mkdir(parents=True, exist_ok=True)
    documents = BarStore(db)
    try:
        client = (client_factory or (lambda c, d: SecEdgarClient(c, documents=d, clock=lambda: now)))(contact,
                                                                                                    documents)
        tickers = client.company_tickers()
        history = read_json(layout.reference_dir / "US" / "sec" / "cik_history.json", {})
        history = history if isinstance(history, dict) else {}
        findings: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        unknown: list[str] = []
        for symbol in sorted(held)[:SEC_MAX_COMPANIES]:
            key = symbol.upper().replace(".", "-")
            cik = tickers.get(key) or (history.get(key) or {}).get("cik")
            if not cik:
                unknown.append(symbol)
                continue
            try:
                findings.extend(sec_findings(client.submissions(int(cik)), symbol, int(cik), now.date()))
            except Exception as exc:
                errors[symbol] = f"{type(exc).__name__}: {exc}"[:200]
                if "AccessDenied" in type(exc).__name__:
                    break
    finally:
        documents.close()
    store = ReviewStore.for_state_dir(state_dir, Market.US)
    new = store.upsert(findings, now=now)
    for item in new:
        _alert(alerts, Market.US, item)
    return {"held": len(held), "findings": len(findings), "new": len(new), "pending": len(store.pending()),
            "no_cik": unknown, "errors": errors}


def run_action_watch(state_dir: Path, now: datetime, *, alerts: Any, held: Callable[[Market], set[str]],
                     nse_http_factory: Callable[[], Any] | None = None, environ: Mapping[str, str] | None = None,
                     sec_client_factory: Callable[[str, Any], Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if nse_http_factory is None:
        from trading_system.data.providers.nse import nse_http

        nse_http_factory = nse_http
    for market, fn in ((Market.IN, lambda h: watch_india(state_dir, now, h, alerts=alerts,
                                                           http_factory=nse_http_factory)),
                       (Market.US, lambda h: watch_us(state_dir, now, h, alerts=alerts, environ=environ,
                                                      client_factory=sec_client_factory))):
        try:
            out[market.value] = fn(held(market))
        except Exception as exc:  # each market independent; queue untouched on failure
            log.exception("corporate-action watch failed for %s", market.value)
            out[market.value] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return out


def corporate_action_watch(ctx: JobContext) -> dict[str, Any]:
    state_db = Path(ctx.settings.paths.state_db)
    return run_action_watch(Path(ctx.state_dir), ctx.now, alerts=ctx.alerts,
                            held=lambda market: held_symbols(state_db, market))


register(MaintenanceJob(
    "corporate_action_watch", TICK, corporate_action_watch,
    "Daily: complex corporate actions on holdings (BSE mergers/demergers/rights/buy-backs; SEC Form 25, "
    "8-K 3.01/5.01, merger proxies, tender offers) -> review queue; frozen until resolved, never booked"))
