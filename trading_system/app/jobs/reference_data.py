"""``reference_data_refresh`` (daily tick, per-source cadence): free reference data for survivorship and
corporate actions. Never trades; every source is independent and a failure keeps the cached copy.

| Source | Cadence | Stored under ``<state_dir>/reference/`` |
|---|---|---|
| NSE ``delisted.xlsx`` | 30 days | ``IN/delisted.xlsx`` (+ meta) |
| BSE corporate actions (current + previous year) and scrip master | 7 / 30 days | ``IN/bse/`` |
| NSE index snapshots -> Nifty 50/200/200 Momentum 30 TRI | daily | ``reference.sqlite``, ``IN/tri/*.json`` |
| S&P 500 point-in-time membership (fja05680/sp500) | 30 days | ``US/sp500/`` (vendored snapshot is the floor) |
| SEC ticker->CIK history and Form 25/25-NSE filings (needs ``TS_SEC_CONTACT``) | 7 days | ``US/sec/`` |

The official niftyindices TRI download is attempted weekly (it currently demands a login).

After a failure a source is not retried for a back-off period (1 day; 3 days after an access denial) so a
refusing publisher is never hammered. A source whose cached copy is older than twice its cadence raises
one WARNING alert per day; a missing ``TS_SEC_CONTACT`` is reported once (INFO).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from trading_system.core.layout import StateLayout
from trading_system.data.bse import BseCorporateActionFeed, bse_http
from trading_system.data.errors import AccessDeniedError
from trading_system.data.nifty_indices import (
    BENCHMARK_INDICES,
    NseIndexSnapshotArchive,
    TotalReturnIndexSource,
    nifty_http,
)
from trading_system.data.nse_archive import NseDelistedFeed
from trading_system.data.providers.nse import nse_http
from trading_system.data.sec_edgar import (
    SecConfigError,
    SecEdgarClient,
    quarters_between,
    sec_contact,
)
from trading_system.data.sp500 import Sp500Membership, refresh_sp500
from trading_system.data.symbol_changes import atomic_write_json, read_json
from trading_system.ops.maintenance import JobContext, MaintenanceJob, register

log = logging.getLogger("trading_system.app.jobs.reference_data")

TICK = timedelta(days=1)
CADENCE = {"nse_delisted": timedelta(days=30), "bse_corporate_actions": timedelta(days=7),
           "nifty_tri": timedelta(days=1), "sp500_membership": timedelta(days=30), "sec": timedelta(days=7)}
BACKOFF = timedelta(days=1)
DENIED_BACKOFF = timedelta(days=3)
TRI_BACKFILL = timedelta(days=370)
OFFICIAL_TRI_EVERY = timedelta(days=7)


def reference_dir(state_dir: Path) -> Path:
    return StateLayout(state_dir).reference_dir


def _http_factory(name: str) -> Callable[[], Any]:
    from trading_system.data.sp500 import github_http

    return {"nse": nse_http, "bse": bse_http, "nifty": nifty_http, "github": github_http}[name]


def _documents(state_dir: Path) -> Any:
    from trading_system.data.store import BarStore

    path = StateLayout(state_dir).reference_db
    path.parent.mkdir(parents=True, exist_ok=True)
    return BarStore(path)


# --------------------------------------------------------------------------- individual sources


def refresh_nse_delisted(state_dir: Path, now: datetime, http_factory: Callable[[], Any]) -> dict[str, Any]:
    feed = NseDelistedFeed(reference_dir(state_dir) / "IN", http_factory, clock=lambda: now)
    status = feed.refresh(force=True)
    if not status.get("refreshed"):
        raise RuntimeError(f"NSE delisted list not refreshed: {status}")
    return status


def refresh_bse(state_dir: Path, now: datetime, http_factory: Callable[[], Any]) -> dict[str, Any]:
    feed = BseCorporateActionFeed(reference_dir(state_dir) / "IN" / "bse", http_factory, clock=lambda: now)
    status = feed.refresh([now.year - 1, now.year])
    if "error" in status:
        if "AccessDenied" in status["error"]:
            raise AccessDeniedError(status["error"])
        raise RuntimeError(status["error"])
    return status


def refresh_tri(state_dir: Path, now: datetime, http_factory: Callable[[], Any], *, try_official: bool,
                official_factory: Callable[[], Any] | None = None) -> dict[str, Any]:
    documents = _documents(state_dir)
    directory = reference_dir(state_dir) / "IN" / "tri"
    missing_path = directory / "missing_snapshots.json"
    try:
        archive = NseIndexSnapshotArchive(http_factory(), documents=documents, now_fn=lambda: now)
        known_missing = read_json(missing_path, {})
        if isinstance(known_missing, dict):  # sessions confirmed missing (404 on every mirror) are not re-requested
            confirmed = {date.fromisoformat(k): str(v) for k, v in known_missing.items()}
            archive.unavailable.update(confirmed)
            archive.confirmed_missing.update(confirmed)
        source = TotalReturnIndexSource(archive, (official_factory or nifty_http)() if try_official else None)
        end = now.date()
        results = source.get_many(BENCHMARK_INDICES, end - TRI_BACKFILL, end)
        out: dict[str, Any] = {}
        for index, (series, provenance) in results.items():
            payload = {"index": index, "provenance": provenance, "generated_at": now.isoformat(),
                       "series": {str(pd.Timestamp(k).date()): round(float(v), 6) for k, v in series.items()}}
            atomic_write_json(directory / f"{index.lower().replace(' ', '_')}.json", payload)
            out[index] = {"basis": provenance["basis"], "sessions": len(series),
                          "last": str(pd.Timestamp(series.index[-1]).date()) if len(series) else None}
        settled = end - timedelta(days=3)
        atomic_write_json(missing_path, {d.isoformat(): msg[:300] for d, msg in archive.confirmed_missing.items()
                                         if end - TRI_BACKFILL <= d <= settled})
        return out
    finally:
        documents.close()


def refresh_sp500_membership(state_dir: Path, now: datetime, http_factory: Callable[[], Any]) -> dict[str, Any]:
    directory = reference_dir(state_dir) / "US" / "sp500"
    status = refresh_sp500(http_factory(), directory, force=True, clock=lambda: now)
    if not status.get("refreshed"):
        raise RuntimeError(f"S&P 500 membership not refreshed: {status}")
    membership = Sp500Membership.load(directory)
    status.update(origin=membership.provenance.get("origin"), active_last_date=membership.last_date.isoformat())
    return status


def refresh_sec(state_dir: Path, now: datetime, contact: str,
                client_factory: Callable[[str, Any], SecEdgarClient] | None = None) -> dict[str, Any]:
    directory = reference_dir(state_dir) / "US" / "sec"
    documents = _documents(state_dir)
    try:
        client = (client_factory or (lambda c, d: SecEdgarClient(c, documents=d, clock=lambda: now)))(contact,
                                                                                                    documents)
        tickers = client.company_tickers()
        history_path = directory / "cik_history.json"
        history = read_json(history_path, {})
        history = dict(history) if isinstance(history, dict) else {}
        today = now.date().isoformat()
        for ticker, cik in tickers.items():
            entry = history.get(ticker)
            if not isinstance(entry, dict) or entry.get("cik") != cik:
                history[ticker] = {"cik": cik, "first_seen": today, "last_seen": today}
            else:
                entry["last_seen"] = today
        atomic_write_json(history_path, history)
        filings = []
        for year, quarter in quarters_between(now.date() - timedelta(days=200), now.date()):
            filings.extend(client.form_index(year, quarter))
        atomic_write_json(directory / "delistings.json", {
            "generated_at": now.isoformat(), "forms": sorted({f.form for f in filings}),
            "filings": [f.to_dict() for f in sorted(filings, key=lambda f: (f.filed, f.cik))]})
        return {"tickers": len(tickers), "cik_history": len(history), "delisting_filings": len(filings)}
    finally:
        documents.close()


# --------------------------------------------------------------------------- evidence helpers (used by alerts)


def nse_delisting_evidence(state_dir: Path, symbol: str) -> dict[str, Any] | None:
    feed = NseDelistedFeed(reference_dir(state_dir) / "IN")
    matches = [s for s in feed.securities() if s.symbol == symbol.upper()]
    if not matches:
        return None
    best = max(matches, key=lambda s: (s.sheet.lower() == "delisted", s.delisted_on or date.min))
    return best.to_dict()


def sec_delisting_evidence(state_dir: Path, symbol: str) -> dict[str, Any] | None:
    directory = reference_dir(state_dir) / "US" / "sec"
    history = read_json(directory / "cik_history.json", {})
    entry = history.get(symbol.upper()) if isinstance(history, dict) else None
    if not isinstance(entry, dict):
        return None
    filings = read_json(directory / "delistings.json", {}).get("filings", [])
    hits = [f for f in filings if isinstance(f, dict) and f.get("cik") == entry.get("cik")]
    return {"cik": entry.get("cik"), "ticker_last_seen_in_sec_list": entry.get("last_seen"), "form25_filings": hits}


# --------------------------------------------------------------------------- job


def _stale(meta_fetched: str | None, now: datetime, cadence: timedelta) -> bool:
    if not meta_fetched:
        return True
    try:
        return now - datetime.fromisoformat(meta_fetched) > 2 * cadence
    except ValueError:
        return True


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _safe_alert(alerts: Any, level: str, title: str, body: str, details: Mapping[str, Any]) -> None:
    try:
        alerts.maintenance(level, title, body, details=dict(details))
    except Exception:
        log.exception("could not alert %r", title)


def run_reference_refresh(state_dir: Path, now: datetime, *, alerts: Any,
                          http_factories: Mapping[str, Callable[[], Any]] | None = None,
                          environ: Mapping[str, str] | None = None,
                          sec_client_factory: Callable[[str, Any], SecEdgarClient] | None = None) -> dict[str, Any]:
    factories = {name: (http_factories or {}).get(name) or _http_factory(name)
                 for name in ("nse", "bse", "nifty", "github")}
    state_path = reference_dir(state_dir) / "job_state.json"
    state = read_json(state_path, {})
    state = dict(state) if isinstance(state, dict) else {}
    out: dict[str, Any] = {}

    def due(name: str) -> bool:
        entry = state.get(name) or {}
        blocked_until = _when(entry.get("next_attempt"))
        if blocked_until is not None and now < blocked_until:
            return False
        last = _when(entry.get("last_success"))
        return last is None or now - last >= CADENCE[name]

    def attempt(name: str, fn: Callable[[], dict[str, Any]]) -> None:
        entry = dict(state.get(name) or {})
        if not due(name):
            out[name] = {"skipped": "not due", "last_success": entry.get("last_success"),
                         "next_attempt": entry.get("next_attempt")}
        else:
            try:
                result = fn()
            except Exception as exc:
                denied = isinstance(exc, AccessDeniedError)
                entry.update(last_error=f"{type(exc).__name__}: {exc}", last_failure=now.isoformat(),
                             next_attempt=(now + (DENIED_BACKOFF if denied else BACKOFF)).isoformat())
                out[name] = {"ok": False, "error": entry["last_error"], "denied": denied}
                log.warning("reference source %s failed: %s", name, exc)
            else:
                entry.update(last_success=now.isoformat(), last_error=None, next_attempt=None, last_result=result)
                out[name] = {"ok": True, **result}
        if _stale(entry.get("last_success"), now, CADENCE[name]):
            last_alert = _when(entry.get("stale_alerted"))
            if last_alert is None or now - last_alert >= timedelta(days=1):
                _safe_alert(alerts, "WARNING", f"Reference data stale: {name}",
                            f"{name} has not refreshed since {entry.get('last_success') or 'never'}; "
                            f"last error: {entry.get('last_error')}. Cached copies (if any) are still used.",
                            {"source": name, **{k: v for k, v in entry.items() if k != "last_result"}})
                entry["stale_alerted"] = now.isoformat()
        state[name] = entry

    try:
        attempt("nse_delisted", lambda: refresh_nse_delisted(state_dir, now, factories["nse"]))
        attempt("bse_corporate_actions", lambda: refresh_bse(state_dir, now, factories["bse"]))
        official_last = _when((state.get("nifty_tri") or {}).get("official_attempted"))
        try_official = official_last is None or now - official_last >= OFFICIAL_TRI_EVERY
        if try_official and due("nifty_tri"):
            state.setdefault("nifty_tri", {})["official_attempted"] = now.isoformat()
        attempt("nifty_tri", lambda: refresh_tri(state_dir, now, factories["nse"], try_official=try_official,
                                                 official_factory=factories["nifty"]))
        attempt("sp500_membership", lambda: refresh_sp500_membership(state_dir, now, factories["github"]))
        try:
            contact = sec_contact(environ=environ)
        except SecConfigError as exc:
            entry = dict(state.get("sec") or {})
            out["sec"] = {"skipped": str(exc)}
            if not entry.get("contact_missing_reported"):
                _safe_alert(alerts, "INFO", "SEC EDGAR reference data disabled",
                            f"{exc} Until then U.S. delisting cross-checks use the Nasdaq Trader lists only.",
                            {"source": "sec"})
                entry["contact_missing_reported"] = now.isoformat()
            state["sec"] = entry
        else:
            state.setdefault("sec", {}).pop("contact_missing_reported", None)
            attempt("sec", lambda: refresh_sec(state_dir, now, contact, sec_client_factory))
    finally:
        atomic_write_json(state_path, state)
    return out


def reference_data_refresh(ctx: JobContext) -> dict[str, Any]:
    result = run_reference_refresh(Path(ctx.state_dir), ctx.now, alerts=ctx.alerts)
    (reference_dir(Path(ctx.state_dir)) / "last_run.json").write_text(
        json.dumps({"at": ctx.now.isoformat(), "result": result}, indent=2, default=str), encoding="utf-8")
    return result


register(MaintenanceJob(
    "reference_data_refresh", TICK, reference_data_refresh,
    "Daily tick: NSE delisted list, BSE corporate actions, Nifty TRI (official or estimated), "
    "S&P 500 PIT membership, SEC CIK/Form 25 delistings - each on its own cadence, never trades"))
