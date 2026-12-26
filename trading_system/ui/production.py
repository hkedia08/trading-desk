"""Read-only view models of the production paper system (``var/<env>/state``).

Sources (all opened read-only):

* ``ops.sqlite`` - runs, steps, events, equity series, position snapshots
* ``markets/<M>/oms.sqlite`` - orders, order events, fills, ledger, reconciliations
* ``markets/<M>/paper_broker.sqlite`` - paper account cash, positions, marks, fills with fee items
* ``market_data.sqlite`` - bars (prices for marks and benchmark charts), coverage, fetches
* ``markets/<M>/risk/state.json``, ``audit.jsonl`` - risk engine state and decisions
* ``KILL_SWITCH.json`` / ``KILL`` / ``kill_switch_audit.jsonl``, ``heartbeat.json``, ``maintenance.json``
* ``reports/statements/<M>/eod_*.json`` - end-of-day statements
* ``reference/US/sp500/sp500-current.csv`` - GICS sectors of U.S. holdings (for exposure bars)
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import broker_views, fmt, market_data
from .cache import SnapshotCache, fingerprint
from .config import (
    CALENDAR_TTL_S,
    CURRENCY,
    ETF_LABELS,
    EXCHANGES,
    FINAL_STATUSES,
    MARKET_NAMES,
    OFFICIAL_SOURCES,
    OPEN_STATUSES,
    OPTIONAL_SOURCES,
    ORDER_STATUSES,
    SEVERITY_RANK,
    UiConfig,
    iso_day,
)
from .readonly import Issues, loads, num, query, read_json, read_jsonl, read_text

log = logging.getLogger("trading_system.ui")
_iso_day = iso_day

__all__ = [
    "CALENDAR_TTL_S", "CURRENCY", "ETF_LABELS", "EXCHANGES", "FINAL_STATUSES", "MARKET_NAMES",
    "OFFICIAL_SOURCES", "OPEN_STATUSES", "OPTIONAL_SOURCES", "ORDER_STATUSES", "SEVERITY_RANK",
    "Production", "UiConfig",
]


class Production:
    """Read-only accessors plus page view models. Each call re-reads the files (cheap, local)."""

    def __init__(self, cfg: UiConfig, *, clock: Any = None) -> None:
        self.cfg = cfg
        self._clock = clock or (lambda: datetime.now(UTC))
        self._calendar: tuple[float, Any] | None = None
        self._calendar_lock = threading.Lock()
        self._sessions_cache: dict[str, tuple[Any, dict[str, Any]]] = {}
        self.cache = SnapshotCache()

    def now(self) -> datetime:
        now: datetime = self._clock()
        return now

    # ------------------------------------------------------------------ system status

    def kill_switch(self, issues: Issues) -> dict[str, Any]:
        layout = self.cfg.layout
        path = layout.kill_switch_file
        flag = layout.kill_switch_flag_file
        out: dict[str, Any] = {"active": False, "state": "off", "reason": None, "since": None, "by": None,
                               "source": None, "flag_present": flag.exists(),
                               "path": self.cfg.state_label or str(path)}
        if not path.exists():
            out.update(state="not initialised", reason="no kill-switch state file yet (inactive)")
        else:
            data = read_json(path, issues=issues)
            if not isinstance(data, dict) or not isinstance(data.get("active"), bool):
                out.update(active=True, state="ENGAGED", reason="state file unreadable - the system fails closed")
            elif data["active"]:
                out.update(active=True, state="ENGAGED", reason=data.get("reason"), since=data.get("activated_at"),
                           by=data.get("activated_by"), source=data.get("source"))
            else:
                out.update(reason=data.get("last_reset_reason"), since=data.get("last_reset_at") or
                           data.get("initialized_at"), by=data.get("last_reset_by"))
        if out["flag_present"] and not out["active"]:
            text = read_text(flag, issues=issues, limit=4096) or ""
            out.update(active=True, state="ENGAGED (flag file)",
                       reason=text.strip() or "KILL flag file present; latches on the next check")
        return out

    def kill_switch_audit(self, issues: Issues, limit: int = 50) -> list[dict[str, Any]]:
        rows = read_jsonl(self.cfg.layout.kill_switch_audit_file, issues=issues)
        return list(reversed(rows[-limit:]))

    def heartbeat(self, issues: Issues) -> dict[str, Any]:
        path = self.cfg.heartbeat_file or self.cfg.layout.heartbeat_file
        data = read_json(path, issues=issues)
        if not isinstance(data, dict):
            return {"ok": False, "message": f"no heartbeat at {self.cfg.state_label or path}", "data": {}}
        ref_now = self.cfg.snapshot_at or self.now()
        ts = fmt.parse_ts(data.get("ts"))
        age = (ref_now - ts).total_seconds() if ts else None
        stale = self.cfg.heartbeat_stale_after.total_seconds()
        ok = age is not None and age <= stale and data.get("status") != "failed"
        ago_text = fmt.ago(ts, ref_now) if ts else None
        msg = ("scheduler heartbeat " + ago_text) if ago_text else "heartbeat malformed"
        if age is not None and age > stale:
            msg += f" (stale: older than {int(stale // 60)} min)"
        return {"ok": ok, "message": msg, "age_s": age, "ago": ago_text, "data": data}

    def load_calendar(self) -> Any:
        """Build (or return the fresh cached) exchange trading calendar; blocks while another thread builds it."""
        if self.cfg.settings is None:
            return None
        with self._calendar_lock:
            cached = self._calendar
            if cached and time.monotonic() - cached[0] < CALENDAR_TTL_S:
                return cached[1]
            from trading_system.ops.schedule import trading_calendar

            cal = trading_calendar(self._calendar_settings())
            self._calendar = (time.monotonic(), cal)
            return cal

    def _calendar_settings(self) -> Any:
        """Settings for the calendar build. The synthetic demo must not pick up the paper environment's
        synced calendar snapshots (``var/paper/state/calendars``) or its ``holidays_file`` overrides."""
        settings = self.cfg.settings
        if self.cfg.environment != "demo":
            return settings
        schedules = {m: replace(s, holidays_file=None) for m, s in settings.schedules.items()}
        paths = replace(settings.paths, state_dir=self.cfg.state_dir)
        return replace(settings, paths=paths, schedules=schedules)

    def _load_calendar_quietly(self) -> None:
        try:
            self.load_calendar()
        except Exception:
            log.exception("exchange calendar could not be loaded")

    def calendar_ready(self) -> bool:
        return self._calendar is not None

    def _trading_calendar(self) -> Any:
        """The cached calendar without blocking: a missing or stale one is (re)built in the background, and
        until the first build finishes callers get ``None`` (pages then fall back to the heartbeat)."""
        cached = self._calendar
        if cached and time.monotonic() - cached[0] < CALENDAR_TTL_S:
            return cached[1]
        if self.cfg.settings is None:
            return cached[1] if cached else None
        if not self._calendar_lock.locked():
            threading.Thread(target=self._load_calendar_quietly, name="ui-calendar", daemon=True).start()
        return cached[1] if cached else None

    def market_sessions(self) -> dict[str, dict[str, Any]]:
        """Exchange sessions (open/close as UTC ISO) from yesterday to ten days ahead, per market, from the
        exchange calendars (holidays, special sessions, early closes). Empty when no calendar is available."""
        now = self.now()
        cal = self._trading_calendar()
        exchange_cals = getattr(cal, "calendars", None) or {}
        out: dict[str, dict[str, Any]] = {}
        from trading_system.core.models import Market

        for m in self.cfg.markets:
            name, tz = EXCHANGES.get(m, (m, "UTC"))
            info: dict[str, Any] = {"market": m, "exchange": name, "tz": tz, "sessions": [], "holiday": None,
                                    "source": None}
            try:
                ec = exchange_cals.get(Market(m))
            except ValueError:
                ec = None
            out[m] = info
            if ec is None:
                continue
            key = (m, id(ec), now.astimezone(ec.tz).date().isoformat(), now.astimezone(UTC).strftime("%Y-%m-%dT%H"))
            hit = self._sessions_cache.get(m)
            if hit and hit[0] == key:
                out[m] = hit[1]
                continue
            today = now.astimezone(ec.tz).date()
            for offset in range(-1, 11):
                d = today + timedelta(days=offset)
                try:
                    hours = ec.session_hours(d)
                except Exception:  # year not covered by a verified calendar: show nothing rather than guess
                    log.debug("no verified %s calendar for %s", m, d)
                    continue
                if hours is None:
                    if d == today:
                        holiday = getattr(ec, "holiday_name", None)
                        info["holiday"] = (holiday(d) if callable(holiday) else None) or (
                            "weekend" if d.weekday() >= 5 else "no session")
                    continue
                info["sessions"].append({
                    "date": d.isoformat(), "kind": hours.kind, "description": hours.description,
                    "open": datetime.combine(d, hours.open, tzinfo=ec.tz).astimezone(UTC).isoformat(),
                    "close": datetime.combine(d, hours.close, tzinfo=ec.tz).astimezone(UTC).isoformat()})
            info["source"] = "exchange calendar"
            self._sessions_cache[m] = (key, info)
        return out

    def next_runs(self, issues: Issues, heartbeat: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        now = self.now()
        cal = self._trading_calendar()
        if cal is not None:
            try:
                from trading_system.core.models import Market
                from trading_system.ops.schedule import due_decision, next_run

                for m in self.cfg.markets:
                    sched = self.cfg.settings.schedules[Market(m)]
                    nxt = next_run(sched, cal, now)
                    due = due_decision(sched, cal, now)
                    out[m] = {"session_date": nxt[0].isoformat() if nxt else None,
                              "at": nxt[1].isoformat() if nxt else None,
                              "latest_session": due.session_date.isoformat() if due.session_date else None,
                              "due": due.due, "reason": due.reason, "source": "exchange calendar"}
            except Exception as exc:
                issues.add("schedule", f"could not compute next runs from calendars: {exc}")
                out = {}
        if not out:
            hb = (heartbeat or self.heartbeat(issues)).get("data", {})
            for m, at in (hb.get("next_runs") or {}).items():
                out[m] = {"session_date": None, "at": at, "source": "heartbeat"}
        for info in out.values():
            info["in"] = fmt.ago(info.get("at"), now) if info.get("at") else "—"
        return out

    def maintenance(self, issues: Issues) -> list[dict[str, Any]]:
        data = read_json(self.cfg.layout.maintenance_file, issues=issues)
        if not isinstance(data, dict):
            return []
        out = []
        for name, job in sorted(data.items()):
            if not isinstance(job, dict):
                continue
            out.append({"name": name, "last_attempt": job.get("last_attempt"), "last_success": job.get("last_success"),
                        "last_error": job.get("last_error"), "failures": job.get("failures") or 0,
                        "ok": not job.get("last_error")})
        return out

    # ------------------------------------------------------------------ ops.sqlite

    def runs(self, issues: Issues, limit: int = 200, market: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT run_id, run_key, kind, market, session_date, mode, status, started_at, heartbeat_at, "
               "finished_at, forced, orders_submitted, error, summary FROM runs")
        params: tuple[Any, ...] = ()
        if market:
            sql += " WHERE market = ?"
            params = (market,)
        sql += " ORDER BY started_at DESC LIMIT ?"
        rows = query(self.cfg.ops_db, sql, (*params, limit), issues=issues, source="ops.sqlite")
        attempts = Counter(r["run_key"] for r in rows)
        for r in rows:
            r["summary"] = loads(r.get("summary"), {}) or {}
            start, end = fmt.parse_ts(r["started_at"]), fmt.parse_ts(r.get("finished_at"))
            r["duration_s"] = (end - start).total_seconds() if start and end else None
            r["attempts"] = attempts[r["run_key"]]
            text = f"{r.get('error') or ''} {r['summary'].get('reason', '')}".lower()
            r["data_pending"] = bool(r["summary"].get("data_pending")) or "data_pending" in text \
                or "not published" in text
        return rows

    def steps(self, issues: Issues, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        if not run_ids:
            return {}
        marks = ",".join("?" * len(run_ids))
        # Only "?" placeholders are interpolated; values are bound parameters.
        sql = ("SELECT run_id, seq, name, status, started_at, finished_at, duration_ms, error, output FROM steps "  # noqa: S608
               f"WHERE run_id IN ({marks}) ORDER BY run_id, seq")
        rows = query(self.cfg.ops_db, sql, tuple(run_ids),
                     issues=issues, source="ops.sqlite")
        out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            r["output"] = loads(r.get("output"), r.get("output"))
            out[r["run_id"]].append(r)
        return dict(out)

    def events(self, issues: Issues, *, limit: int = 300, categories: tuple[str, ...] | None = None,
               min_severity: str | None = None, market: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT id, ts, category, severity, market, run_id, message, details FROM events WHERE 1=1"
        params: list[Any] = []
        if categories:
            sql += f" AND category IN ({','.join('?' * len(categories))})"
            params += list(categories)
        if market:
            sql += " AND (market = ? OR market IS NULL)"
            params.append(market)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit * 4 if min_severity else limit)
        rows = query(self.cfg.ops_db, sql, tuple(params), issues=issues, source="ops.sqlite")
        floor = SEVERITY_RANK.get((min_severity or "").upper(), -1)
        out = []
        for r in rows:
            if SEVERITY_RANK.get(str(r["severity"]).upper(), 1) < floor:
                continue
            r["details"] = loads(r.get("details"), {}) or {}
            out.append(r)
        return out[:limit]

    def equity_series(self, issues: Issues, market: str) -> dict[str, list[tuple[str, float]]]:
        rows = query(self.cfg.ops_db, "SELECT series, as_of, value FROM equity WHERE market = ? ORDER BY as_of",
                     (market,), issues=issues, source="ops.sqlite")
        out: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for r in rows:
            v = num(r["value"])
            if v is not None:
                out[r["series"]].append((_iso_day(r["as_of"]), v))
        return dict(out)

    # ------------------------------------------------------------------ market data

    def latest_prices(self, issues: Issues, market: str, symbols: list[str]) -> dict[str, dict[str, Any]]:
        return market_data.latest_prices(self.cfg.market_data_db, issues, market, symbols)

    def price_history(self, issues: Issues, market: str, symbol: str,
                      start: str | None = None) -> list[tuple[str, float]]:
        return market_data.price_history(self.cfg.market_data_db, issues, market, symbol, start)

    def data_coverage(self, issues: Issues, market: str) -> dict[str, Any]:
        return market_data.data_coverage(self.cfg.market_data_db, issues, market)

    @staticmethod
    def source_coverage(runs: list[dict[str, Any]], steps: dict[str, list[dict[str, Any]]],
                        market: str) -> dict[str, Any] | None:
        return market_data.source_coverage(runs, steps, market)

    def optional_sources(self, coverages: list[dict[str, Any] | None]) -> list[dict[str, Any]]:
        return market_data.optional_sources(coverages)

    def action_reviews(self, issues: Issues, market: str) -> dict[str, Any]:
        return market_data.action_reviews(self.cfg.layout.market(market).corporate_action_review, issues)

    # ------------------------------------------------------------------ OMS / broker

    def orders(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        return broker_views.orders(self.cfg.oms_db(market), issues, market)

    def fills(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        return broker_views.fills(self.cfg.oms_db(market), self.cfg.broker_db(market), issues, market)

    def reconciliations(self, issues: Issues, market: str, limit: int = 20) -> list[dict[str, Any]]:
        return broker_views.reconciliations(self.cfg.oms_db(market), issues, market, limit)

    def ledger_meta(self, issues: Issues, market: str) -> dict[str, str]:
        return broker_views.ledger_meta(self.cfg.oms_db(market), issues, market)

    def broker_meta(self, issues: Issues, market: str) -> dict[str, str]:
        return broker_views.broker_meta(self.cfg.broker_db(market), issues, market)

    def broker_positions(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        return broker_views.broker_positions(self.cfg.broker_db(market), issues, market)

    def ledger_positions(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        return broker_views.ledger_positions(self.cfg.oms_db(market), issues, market)

    def statements(self, issues: Issues, market: str, limit: int = 30) -> list[dict[str, Any]]:
        return broker_views.statements(self.cfg.statements_dir(market), issues, limit)

    # ------------------------------------------------------------------ risk

    def risk_state(self, issues: Issues, market: str) -> dict[str, Any]:
        return broker_views.risk_state(self.cfg.layout.market(market).risk_state, issues)

    def risk_audit(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        return broker_views.risk_audit(self.cfg.layout.market(market).risk_audit_log, issues)

    @staticmethod
    def risk_limits(market: str) -> dict[str, Any]:
        return broker_views.risk_limits(market)

    # ------------------------------------------------------------------ derived account view

    def account(self, issues: Issues, market: str) -> dict[str, Any]:
        return broker_views.build_account(self, issues, market)

    def etf_symbols(self, market: str) -> set[str]:
        return broker_views.etf_symbols(market, self.risk_limits(market))

    # ------------------------------------------------------------------ caching / enrichment

    def state_fingerprint(self) -> tuple[Any, ...]:
        """mtime/size of every production state file the pages read (changes whenever a run writes)."""
        layout = self.cfg.layout
        paths = [self.cfg.ops_db, self.cfg.market_data_db, layout.kill_switch_file, layout.kill_switch_flag_file,
                 layout.kill_switch_audit_file, layout.maintenance_file, layout.missed_runs_file,
                 self.cfg.heartbeat_file or layout.heartbeat_file]
        dirs = []
        for m in self.cfg.markets:
            mkt = layout.market(m)
            paths += [self.cfg.oms_db(m), self.cfg.broker_db(m), mkt.corporate_action_review]
            dirs += [self.cfg.risk_dir(m), self.cfg.statements_dir(m)]
        wal = [Path(f"{p}-wal") for p in paths if p.suffix == ".sqlite"]
        return fingerprint([*paths, *wal], dirs)

    def open_dates(self, issues: Issues, market: str) -> dict[str, str]:
        return broker_views.open_dates(self.cfg.oms_db(market), issues, market)

    def sectors(self, issues: Issues, market: str) -> dict[str, str]:
        return market_data.sectors(self.cfg.layout.reference_dir, self.cache, issues, market)

    def exposure_group(self, market: str, symbol: str, kind: str, sectors: dict[str, str]) -> str:
        return broker_views.exposure_group(market, symbol, kind, sectors)

    def freshness(self, issues: Issues, market: str, acct: dict[str, Any],
                  next_run: dict[str, Any] | None = None) -> dict[str, Any]:
        return broker_views.build_freshness(self, market, acct, next_run)

    def summary(self, issues: Issues, market: str) -> dict[str, Any]:
        return broker_views.build_summary(self, issues, market)
