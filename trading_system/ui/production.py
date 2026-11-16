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
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

from . import fmt
from .cache import SnapshotCache, fingerprint
from .readonly import Issues, loads, num, query, read_csv, read_json, read_jsonl, read_text

log = logging.getLogger("trading_system.ui")
OPEN_STATUSES = ("NEW", "SUBMITTED", "PARTIALLY_FILLED")
FINAL_STATUSES = ("FILLED", "CANCELLED", "REJECTED", "EXPIRED")
ORDER_STATUSES = OPEN_STATUSES + FINAL_STATUSES
SEVERITY_RANK = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}
CURRENCY = {"IN": "INR", "US": "USD"}
CALENDAR_TTL_S = 6 * 3600
EXCHANGES = {"IN": ("NSE", "Asia/Kolkata"), "US": ("NYSE", "America/New_York")}
# What each ETF the strategies can hold tracks (fund names, used only as exposure-bar labels).
ETF_LABELS = {
    "NIFTYBEES": "Nifty 50", "BANKBEES": "Nifty Bank", "JUNIORBEES": "Nifty Next 50", "ITBEES": "Nifty IT",
    "PSUBNKBEES": "Nifty PSU Bank", "PHARMABEES": "Nifty Pharma", "MON100": "Nasdaq-100 (INR)",
    "GOLDBEES": "Gold", "LIQUIDBEES": "Liquid (overnight)",
    "SPY": "S&P 500", "QQQ": "Nasdaq-100", "IWM": "Russell 2000", "RSP": "S&P 500 equal weight",
    "XLB": "Materials", "XLC": "Communication services", "XLE": "Energy", "XLF": "Financials", "XLI": "Industrials",
    "XLK": "Information technology", "XLP": "Consumer staples", "XLRE": "Real estate", "XLU": "Utilities",
    "XLV": "Health care", "XLY": "Consumer discretionary", "IEF": "7-10y Treasuries", "TLT": "20y+ Treasuries",
    "BIL": "1-3m T-bills",
}
OFFICIAL_SOURCES = ("nse_bhavcopy", "nse_official", "nasdaq", "official")
# Optional signup-based sources (presence of a key only; values are never read by the dashboard).
OPTIONAL_SOURCES = {"tiingo": "Tiingo U.S. EOD (incl. delisted)", "alpaca_data": "Alpaca market data (paper keys)",
                    "sec_edgar": "SEC EDGAR (contact e-mail)"}
MARKET_NAMES = {"IN": "India · NSE", "US": "United States · NYSE/Nasdaq"}


@dataclass(frozen=True)
class UiConfig:
    """Where to read from. Built from ops ``Settings`` (or directly in tests)."""

    environment: str
    mode: str
    state_dir: Path
    report_dir: Path
    research_dir: Path
    markets: tuple[str, ...] = ("IN", "US")
    benchmarks: dict[str, str] = field(default_factory=lambda: {"IN": "NIFTYBEES", "US": "SPY"})
    heartbeat_file: Path | None = None
    heartbeat_stale_after: timedelta = timedelta(minutes=30)
    refresh_seconds: int = 60
    settings: Any = None  # ops Settings, used for exchange-calendar based next-run times
    # IBKR paper (sandbox) vs simulator (paper) state dirs for the U.S. comparison (ui.compare); None = hidden.
    compare: Any = None

    @classmethod
    def from_settings(cls, settings: Any, *, research_dir: Path | None = None, refresh_seconds: int = 60) -> UiConfig:
        from .compare import compare_sources

        try:
            compare = compare_sources(settings) if "US" in {m.value for m in settings.markets} else None
        except Exception:  # the comparison is optional; never block the dashboard
            log.warning("IBKR comparison sources unavailable", exc_info=True)
            compare = None
        return cls(
            environment=settings.environment,
            mode=settings.mode.value,
            state_dir=Path(settings.paths.state_dir).resolve(),
            report_dir=Path(settings.paths.report_dir).resolve(),
            research_dir=(research_dir or settings.paths.research_dir).resolve(),
            markets=tuple(m.value for m in settings.markets),
            benchmarks=dict(settings.benchmarks),
            heartbeat_file=Path(settings.heartbeat_file).resolve(),
            heartbeat_stale_after=settings.heartbeat_stale_after,
            refresh_seconds=refresh_seconds,
            settings=settings,
            compare=compare,
        )

    @property
    def ops_db(self) -> Path:
        return self.state_dir / "ops.sqlite"

    @property
    def market_data_db(self) -> Path:
        return self.state_dir / "market_data.sqlite"

    def market_dir(self, market: str) -> Path:
        return self.state_dir / "markets" / market

    def oms_db(self, market: str) -> Path:
        return self.market_dir(market) / "oms.sqlite"

    def broker_db(self, market: str) -> Path:
        return self.market_dir(market) / "paper_broker.sqlite"

    def risk_dir(self, market: str) -> Path:
        return self.market_dir(market) / "risk"

    def statements_dir(self, market: str) -> Path:
        return self.report_dir / "statements" / market


def _iso_day(value: Any) -> str:
    return str(value or "")[:10]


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
        path = self.cfg.state_dir / "KILL_SWITCH.json"
        flag = self.cfg.state_dir / "KILL"
        out: dict[str, Any] = {"active": False, "state": "off", "reason": None, "since": None, "by": None,
                               "source": None, "flag_present": flag.exists(), "path": str(path)}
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
        rows = read_jsonl(self.cfg.state_dir / "kill_switch_audit.jsonl", issues=issues)
        return list(reversed(rows[-limit:]))

    def heartbeat(self, issues: Issues) -> dict[str, Any]:
        path = self.cfg.heartbeat_file or self.cfg.state_dir / "heartbeat.json"
        data = read_json(path, issues=issues)
        if not isinstance(data, dict):
            return {"ok": False, "message": f"no heartbeat at {path}", "data": {}}
        ts = fmt.parse_ts(data.get("ts"))
        age = (self.now() - ts).total_seconds() if ts else None
        stale = self.cfg.heartbeat_stale_after.total_seconds()
        ok = age is not None and age <= stale and data.get("status") != "failed"
        msg = ("scheduler heartbeat " + fmt.ago(ts, self.now())) if ts else "heartbeat malformed"
        if age is not None and age > stale:
            msg += f" (stale: older than {int(stale // 60)} min)"
        return {"ok": ok, "message": msg, "age_s": age, "data": data}

    def load_calendar(self) -> Any:
        """Build (or return the fresh cached) exchange trading calendar; blocks while another thread builds it."""
        if self.cfg.settings is None:
            return None
        with self._calendar_lock:
            cached = self._calendar
            if cached and time.monotonic() - cached[0] < CALENDAR_TTL_S:
                return cached[1]
            from trading_system.ops.schedule import trading_calendar

            cal = trading_calendar(self.cfg.settings)
            self._calendar = (time.monotonic(), cal)
            return cal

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
        data = read_json(self.cfg.state_dir / "maintenance.json", issues=issues)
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
        if not symbols:
            return {}
        marks = ",".join("?" * len(symbols))
        sql = ("SELECT symbol, source, MAX(date) AS date, close FROM bars WHERE market = ? "  # noqa: S608 - placeholders
               f"AND symbol IN ({marks}) AND close IS NOT NULL GROUP BY symbol, source")
        rows = query(self.cfg.market_data_db, sql, (market, *symbols), issues=issues, source="market_data.sqlite")
        best: dict[str, dict[str, Any]] = {}
        for r in rows:
            cur = best.get(r["symbol"])
            key = (r["date"], r["source"] in OFFICIAL_SOURCES)
            if cur is None or key > (cur["date"], cur["source"] in OFFICIAL_SOURCES):
                best[r["symbol"]] = {"price": num(r["close"]), "date": r["date"], "source": r["source"]}
        return best

    def price_history(self, issues: Issues, market: str, symbol: str,
                      start: str | None = None) -> list[tuple[str, float]]:
        rows = query(self.cfg.market_data_db,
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

    def data_coverage(self, issues: Issues, market: str) -> dict[str, Any]:
        rows = query(self.cfg.market_data_db,
                     "SELECT source, COUNT(DISTINCT symbol) AS symbols, MIN(start) AS first, MAX(end) AS last, "
                     "MAX(updated_at) AS updated FROM coverage WHERE market = ? GROUP BY source", (market,),
                     issues=issues, source="market_data.sqlite")
        fetches = query(self.cfg.market_data_db,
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
        revisions = query(self.cfg.market_data_db,
                          "SELECT symbol, source, field, rows, first_date, last_date, max_rel_change FROM revisions "
                          "WHERE market = ? ORDER BY fetch_id DESC LIMIT 50", (market,), issues=issues,
                          source="market_data.sqlite")
        return {"sources": rows, "notes": notes[:60], "revisions": revisions,
                "fetches": len(fetches), "last_fetch": fetches[0]["fetched_at"] if fetches else None}

    @staticmethod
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

    def optional_sources(self, coverages: list[dict[str, Any] | None]) -> list[dict[str, Any]]:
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

    def action_reviews(self, issues: Issues, market: str) -> dict[str, Any]:
        """The corporate-action review queue (``markets/<M>/corporate_action_review.json``), read only."""
        data = read_json(self.cfg.market_dir(market) / "corporate_action_review.json", issues=issues)
        items = data.get("items") if isinstance(data, dict) else None
        rows = [{"key": k, **v} for k, v in sorted(items.items()) if isinstance(v, dict)] \
            if isinstance(items, dict) else []
        pending = [r for r in rows if r.get("status") == "pending"]
        pending.sort(key=lambda r: (r.get("action") != "freeze", str(r.get("symbol"))))
        resolved = sorted((r for r in rows if r.get("status") == "resolved"),
                          key=lambda r: str(r.get("resolved_at") or ""), reverse=True)
        return {"pending": pending, "resolved": resolved[:20],
                "frozen": sum(1 for r in pending if r.get("action") == "freeze")}

    # ------------------------------------------------------------------ OMS / broker

    def orders(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        db = self.cfg.oms_db(market)
        src = f"{market}/oms.sqlite"
        rows = query(db, "SELECT seq, client_order_id, strategy_id, symbol, order_json, status, broker_order_id, "
                     "filled_qty, avg_fill_price, attempts, last_error, reasons_json, created_at, updated_at "
                     "FROM orders ORDER BY seq DESC", issues=issues, source=src)
        events = query(db, "SELECT seq, client_order_id, from_status, to_status, at, detail FROM order_events "
                       "ORDER BY seq", issues=issues, source=src)
        by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in events:
            by_order[e["client_order_id"]].append(e)
        for r in rows:
            o = loads(r.pop("order_json"), {}) or {}
            r["market"] = market
            r["currency"] = (o.get("instrument") or {}).get("currency") or CURRENCY.get(market, "")
            r["side"] = o.get("side")
            q = o.get("quantity")
            r["quantity"] = num(q) if isinstance(q, str) else q  # fractional shares are JSON strings
            r["order_type"] = o.get("order_type")
            r["limit_price"] = o.get("limit_price")
            r["order_created_at"] = o.get("created_at") or r["created_at"]
            r["reasons"] = loads(r.pop("reasons_json"), []) or []
            r["events"] = by_order.get(r["client_order_id"], [])
            r["is_open"] = r["status"] in OPEN_STATUSES
            r["avg_fill_price"] = num(r.get("avg_fill_price"))
        return rows

    def fills(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        src = f"{market}/oms.sqlite"
        rows = query(self.cfg.oms_db(market),
                     "SELECT f.seq, f.client_order_id, f.broker_order_id, f.instrument_json, f.side, f.quantity, "
                     "f.price, f.fees, f.filled_at, f.realized_pnl, o.strategy_id FROM fills f LEFT JOIN orders o "
                     "ON o.client_order_id = f.client_order_id ORDER BY f.filled_at DESC, f.seq DESC",
                     issues=issues, source=src)
        broker = query(self.cfg.broker_db(market), "SELECT client_order_id, quantity, price, fee_items, filled_at "
                       "FROM fills", issues=issues, source=f"{market}/paper_broker.sqlite")
        fee_items: dict[tuple[str, str], Any] = {}
        for b in broker:
            fee_items[(b["client_order_id"], str(b["quantity"]))] = loads(b.get("fee_items"), {})
        for r in rows:
            inst = loads(r.pop("instrument_json"), {}) or {}
            r["market"] = market
            r["symbol"] = inst.get("symbol", "?")
            r["currency"] = inst.get("currency") or CURRENCY.get(market, "")
            r["price"] = num(r["price"], 0.0)
            r["fees"] = num(r["fees"], 0.0)
            r["realized_pnl"] = num(r["realized_pnl"], 0.0)
            r["notional"] = (r["price"] or 0.0) * (r["quantity"] or 0)
            r["fee_items"] = fee_items.get((r["client_order_id"], str(r["quantity"]))) or {}
        return rows

    def reconciliations(self, issues: Issues, market: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = query(self.cfg.oms_db(market), "SELECT seq, at, ok, report_json FROM reconciliations "
                     "ORDER BY seq DESC LIMIT ?", (limit,), issues=issues, source=f"{market}/oms.sqlite")
        for r in rows:
            r["report"] = loads(r.pop("report_json"), {}) or {}
        return rows

    def ledger_meta(self, issues: Issues, market: str) -> dict[str, str]:
        rows = query(self.cfg.oms_db(market), "SELECT key, value FROM ledger_meta", issues=issues,
                     source=f"{market}/oms.sqlite")
        return {r["key"]: r["value"] for r in rows}

    def broker_meta(self, issues: Issues, market: str) -> dict[str, str]:
        rows = query(self.cfg.broker_db(market), "SELECT key, value FROM meta", issues=issues,
                     source=f"{market}/paper_broker.sqlite")
        return {r["key"]: r["value"] for r in rows}

    def broker_positions(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        src = f"{market}/paper_broker.sqlite"
        rows = query(self.cfg.broker_db(market), "SELECT symbol, instrument_json, quantity, avg_cost, realized_pnl "
                     "FROM positions ORDER BY symbol", issues=issues, source=src)
        marks = {r["symbol"]: r for r in query(self.cfg.broker_db(market), "SELECT symbol, price, as_of FROM marks",
                                               issues=issues, source=src)}
        for r in rows:
            r["instrument"] = loads(r.pop("instrument_json"), {}) or {}
            r["avg_cost"] = num(r["avg_cost"], 0.0)
            r["realized_pnl"] = num(r["realized_pnl"], 0.0)
            m = marks.get(r["symbol"])
            r["mark"] = num(m["price"]) if m else None
            r["mark_as_of"] = m["as_of"] if m else None
        return rows

    def statements(self, issues: Issues, market: str, limit: int = 30) -> list[dict[str, Any]]:
        folder = self.cfg.statements_dir(market)
        if not folder.is_dir():
            return []
        out = []
        for p in sorted(folder.glob("eod_*.json"), reverse=True)[:limit]:
            data = read_json(p, issues=issues)
            if isinstance(data, dict):
                data["_file"] = p.name
                out.append(data)
        return out

    # ------------------------------------------------------------------ risk

    def risk_state(self, issues: Issues, market: str) -> dict[str, Any]:
        data = read_json(self.cfg.risk_dir(market) / "state.json", issues=issues)
        if not isinstance(data, dict):
            return {}
        accounts = data.get("accounts") or {}
        return next(iter(accounts.values()), {}) if isinstance(accounts, dict) else {}

    def risk_audit(self, issues: Issues, market: str) -> list[dict[str, Any]]:
        return read_jsonl(self.cfg.risk_dir(market) / "audit.jsonl", issues=issues)

    @staticmethod
    @lru_cache(maxsize=8)
    def risk_limits(market: str) -> dict[str, Any]:
        name = {"IN": "risk_in.toml", "US": "risk_us.toml"}.get(market)
        if not name:
            return {}
        try:
            text = resources.files("trading_system.app").joinpath("config", name).read_text(encoding="utf-8")
            return tomllib.loads(text)
        except (OSError, ValueError, ModuleNotFoundError):
            return {}

    # ------------------------------------------------------------------ derived account view

    def account(self, issues: Issues, market: str) -> dict[str, Any]:
        """Paper account now: cash + positions marked at the latest known price."""
        currency = CURRENCY.get(market, "")
        meta = self.broker_meta(issues, market)
        ledger = self.ledger_meta(issues, market)
        positions = self.broker_positions(issues, market)
        currency = meta.get("currency") or ledger.get("currency") or currency
        exists = bool(meta) or bool(ledger)
        initial = num(meta.get("initial_cash"))
        cash = num(meta.get("cash"), num(ledger.get("cash")))
        etfs = self.etf_symbols(market)
        orders = self.orders(issues, market) if exists else []
        strategy_of: dict[str, str] = {}
        for o in reversed(orders):  # oldest first, so the latest order wins
            strategy_of[o["symbol"]] = o["strategy_id"]
        prices = self.latest_prices(issues, market, [p["symbol"] for p in positions])
        opened = self.open_dates(issues, market) if exists and positions else {}
        sectors = self.sectors(issues, market) if positions else {}
        today = date.fromisoformat(fmt.fmt_day_iso(self.now()))
        rows = []
        for p in positions:
            qty = p["quantity"] or 0
            if not qty:
                continue
            bar = prices.get(p["symbol"])
            last, as_of, src = p["mark"], p["mark_as_of"], "broker mark"
            if bar and bar["price"] is not None and (last is None or _iso_day(bar["date"]) >= _iso_day(as_of)):
                last, as_of, src = bar["price"], bar["date"], bar["source"]
            if last is None:
                last, src = p["avg_cost"], "avg cost (no price)"
            mv = qty * last
            kind = "ETF" if p["symbol"] in etfs else "Stock"
            since = opened.get(p["symbol"])
            try:
                held_days = (today - date.fromisoformat(since)).days if since else None
            except ValueError:
                held_days = None
            rows.append({
                "symbol": p["symbol"], "quantity": qty, "avg_cost": p["avg_cost"], "last": last, "last_as_of": as_of,
                "price_source": src, "market_value": mv, "cost_value": qty * p["avg_cost"],
                "unrealized": (last - p["avg_cost"]) * qty,
                "unrealized_pct": (last / p["avg_cost"] - 1) if p["avg_cost"] else None,
                "realized": p["realized_pnl"], "strategy": strategy_of.get(p["symbol"], "—"),
                "kind": kind, "group": self.exposure_group(market, p["symbol"], kind, sectors),
                "isin": p["instrument"].get("isin"), "opened": since, "days_held": held_days,
            })
        mv_total = sum(r["market_value"] for r in rows)
        equity = (cash or 0.0) + mv_total if (cash is not None or rows) else None
        for r in rows:
            r["weight"] = r["market_value"] / equity if equity else None
        rows.sort(key=lambda r: -r["market_value"])
        open_orders = [o for o in orders if o["is_open"]]
        return {
            "market": market, "name": MARKET_NAMES.get(market, market), "currency": currency, "exists": exists,
            "account_id": meta.get("account_id") or ledger.get("account_id"), "initial": initial, "cash": cash,
            "equity": equity, "market_value": mv_total, "positions": rows, "orders": orders,
            "open_orders": open_orders, "seeded_at": ledger.get("seeded_at"),
            "settled_through": ledger.get("paper_settled_through"),
            "gross": mv_total / equity if equity else None, "cash_weight": (cash or 0) / equity if equity else None,
            "unrealized": sum(r["unrealized"] for r in rows),
            "realized": sum(p["realized_pnl"] or 0 for p in positions),
        }

    def etf_symbols(self, market: str) -> set[str]:
        limits = self.risk_limits(market)
        over = (limits.get("limits") or {}).get("position_weight_overrides") or {}
        out = {k.split(":", 1)[-1] for k in over}
        out |= {"NIFTYBEES", "BANKBEES", "JUNIORBEES", "ITBEES", "PSUBNKBEES", "PHARMABEES", "MON100", "GOLDBEES",
                "LIQUIDBEES"} if market == "IN" else {"SPY", "QQQ", "IWM", "XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
                                                      "XLP", "XLRE", "XLU", "XLV", "XLY", "IEF", "TLT", "BIL"}
        return out

    # ------------------------------------------------------------------ caching / enrichment

    def state_fingerprint(self) -> tuple[Any, ...]:
        """mtime/size of every production state file the pages read (changes whenever a run writes)."""
        s = self.cfg.state_dir
        paths = [self.cfg.ops_db, self.cfg.market_data_db, s / "KILL_SWITCH.json", s / "KILL",
                 s / "kill_switch_audit.jsonl", s / "maintenance.json", s / "missed_runs.json",
                 self.cfg.heartbeat_file or s / "heartbeat.json"]
        dirs = []
        for m in self.cfg.markets:
            paths += [self.cfg.oms_db(m), self.cfg.broker_db(m),
                      self.cfg.market_dir(m) / "corporate_action_review.json"]
            dirs += [self.cfg.risk_dir(m), self.cfg.statements_dir(m)]
        wal = [Path(f"{p}-wal") for p in paths if p.suffix == ".sqlite"]
        return fingerprint([*paths, *wal], dirs)

    def open_dates(self, issues: Issues, market: str) -> dict[str, str]:
        """IST day each current position was opened (its quantity last rose from zero), from the OMS fills."""
        rows = query(self.cfg.oms_db(market), "SELECT instrument_json, side, quantity, filled_at FROM fills "
                     "ORDER BY filled_at, seq", issues=issues, source=f"{market}/oms.sqlite")
        held: dict[str, float] = defaultdict(float)
        opened: dict[str, str] = {}
        for r in rows:
            sym = (loads(r.get("instrument_json"), {}) or {}).get("symbol")
            q = num(r.get("quantity")) or 0.0
            if not sym or not q:
                continue
            before = held[sym]
            held[sym] = before + (q if str(r.get("side")).upper() == "BUY" else -q)
            if before <= 1e-9 < held[sym]:
                opened[sym] = fmt.fmt_day_iso(r.get("filled_at"))
            elif held[sym] <= 1e-9:
                opened.pop(sym, None)
        return opened

    def sectors(self, issues: Issues, market: str) -> dict[str, str]:
        """GICS sector per U.S. symbol from the cached S&P 500 constituents file (none for India: NSE's
        industry list is not cached by the data layer)."""
        if market != "US":
            return {}
        path = self.cfg.state_dir / "reference" / "US" / "sp500" / "sp500-current.csv"

        def compute(iss: Issues) -> dict[str, str]:
            out: dict[str, str] = {}
            for r in read_csv(path, issues=iss):
                sym, sector = str(r.get("Symbol") or "").strip().upper(), str(r.get("GICS Sector") or "").strip()
                if sym and sector:
                    out[sym] = out[sym.replace(".", "-")] = out[sym.replace(".", "")] = sector
            return out

        return self.cache.get(("sectors", market), fingerprint([path]), compute, issues, ttl=86400)

    def exposure_group(self, market: str, symbol: str, kind: str, sectors: dict[str, str]) -> str:
        if kind == "ETF":
            return f"{symbol} · {ETF_LABELS.get(symbol, 'ETF')}"
        if market == "US":
            return sectors.get(symbol.upper(), "Stocks · sector n/a")
        return "Stocks · industry n/a"

    def freshness(self, issues: Issues, market: str, acct: dict[str, Any],
                  next_run: dict[str, Any] | None = None) -> dict[str, Any]:
        """How current the prices behind the account are, against the exchange's latest completed session."""
        cal = self._trading_calendar()
        latest = None
        ec = None
        try:
            from trading_system.core.models import Market

            ec = (getattr(cal, "calendars", None) or {}).get(Market(market))
            latest = ec.last_completed_session(self.now()).isoformat() if ec is not None else None
        except Exception:
            latest = None
        positions = acct.get("positions") or []
        days = sorted(str(p.get("last_as_of") or "")[:10] for p in positions if p.get("last_as_of"))
        no_price = [p["symbol"] for p in positions if str(p.get("price_source", "")).startswith("avg cost")]
        oldest = days[0] if days else None
        behind = None
        if latest and oldest and ec is not None:
            try:
                behind = len([d for d in ec.sessions(date.fromisoformat(oldest), date.fromisoformat(latest))
                              if d.isoformat() > oldest])
            except Exception:
                behind = None
        awaiting = bool(next_run and latest and next_run.get("session_date") == latest)
        if no_price or (behind is not None and behind >= 3):
            level = "bad"
        elif latest is None or (days and behind is None):
            level = "unknown"  # no verified exchange calendar (yet): staleness was not measured
        elif behind and not (behind == 1 and awaiting):
            level = "warn"
        else:
            level = "ok"
        stale = [p["symbol"] for p in positions if latest and str(p.get("last_as_of") or "")[:10] < latest]
        return {"latest_session": latest, "oldest_price": oldest, "newest_price": days[-1] if days else None,
                "sessions_behind": behind, "awaiting_run": awaiting, "stale": stale, "no_price": no_price,
                "priced": len(days), "positions": len(positions), "level": level}

    def summary(self, issues: Issues, market: str) -> dict[str, Any]:
        """Account + performance KPIs for one market."""
        acct = self.account(issues, market)
        series = self.equity_series(issues, market)
        portfolio = next((v for k, v in series.items() if k.startswith("portfolio")), [])
        bench_sym = self.cfg.benchmarks.get(market)
        bench_series = series.get(f"benchmark:{bench_sym}", [])
        equity = acct["equity"]
        values = [v for _, v in portfolio]
        if equity is not None:
            values.append(equity)
        hwm = max(values) if values else None
        risk = self.risk_state(issues, market)
        sod = num(risk.get("sod_equity"))
        day_pnl, day_basis = None, None
        if equity is not None and sod:
            day_pnl, day_basis = equity - sod, f"vs start-of-day equity ({fmt.day(risk.get('sod_day'))})"
        elif len(portfolio) >= 2:
            day_pnl, day_basis = portfolio[-1][1] - portfolio[-2][1], f"last session ({fmt.day(portfolio[-1][0])})"
        start_day = portfolio[0][0] if portfolio else _iso_day(acct.get("seeded_at")) or None
        bench_ret = bench_last = bench_last_day = None
        if bench_sym:
            hist = self.price_history(issues, market, bench_sym, start_day) if start_day else []
            first = bench_series[0][1] if bench_series else (hist[0][1] if hist else None)
            if hist:
                bench_last, bench_last_day = hist[-1][1], hist[-1][0]
            elif bench_series:
                bench_last, bench_last_day = bench_series[-1][1], bench_series[-1][0]
            if first and bench_last:
                bench_ret = bench_last / first - 1
        initial = acct["initial"] or (portfolio[0][1] if portfolio else None)
        ret = equity / initial - 1 if equity is not None and initial else None
        max_dd = 0.0
        peak = None
        for v in values:
            peak = v if peak is None else max(peak, v)
            if peak:
                max_dd = min(max_dd, v / peak - 1)
        return {
            **acct, "benchmark": bench_sym, "benchmark_return": bench_ret, "benchmark_last": bench_last,
            "benchmark_last_day": bench_last_day, "return": ret, "excess": (ret - bench_ret)
            if ret is not None and bench_ret is not None else None, "day_pnl": day_pnl, "day_basis": day_basis,
            "day_pct": day_pnl / sod if day_pnl is not None and sod else None, "hwm": hwm,
            "drawdown": (equity / hwm - 1) if equity is not None and hwm else None, "max_drawdown": max_dd,
            "start_day": start_day, "series": series, "risk": risk, "benchmark_history": hist if bench_sym else [],
            "last_equity_day": portfolio[-1][0] if portfolio else None,
        }
