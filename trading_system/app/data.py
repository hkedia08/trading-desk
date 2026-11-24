"""Data-side pipeline components: run cache, quality gate, prices, benchmarks, calendar, universes."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from trading_system.core.models import Instrument, Market
from trading_system.ops.components import QualityResult

if TYPE_CHECKING:
    import pandas as pd

log = logging.getLogger("trading_system.app.data")


def _decimal(value: Any) -> Decimal:
    return Decimal(str(round(float(value), 6)))


class RunCachedProvider:
    """Per-run memo over a ``MarketDataProvider``.

    Strategies, the quality gate, the price source and the paper settler all read the same bars;
    the memo makes a run consistent (everyone sees the same frame) and avoids refetching. Data
    errors are memoised too, so a failing instrument fails identically everywhere in the run.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self._bars: dict[tuple[str, str, date, date], Any] = {}
        self._evals: dict[tuple[str, str, date, date], Any] = {}

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        key = (instrument.market.value, instrument.symbol, start, end)
        if key not in self._bars:
            try:
                self._bars[key] = self.inner.get_daily_bars(instrument, start, end)
            except Exception as exc:
                self._bars[key] = exc
        hit = self._bars[key]
        if isinstance(hit, Exception):
            raise hit
        return hit.copy()

    @property
    def can_evaluate(self) -> bool:
        return hasattr(self.inner, "evaluate")

    def evaluate(self, instrument: Instrument, start: date, end: date) -> tuple[pd.DataFrame, Any]:
        """``(frame, QualityReport)`` without raising on quality (only if the inner provider supports it)."""
        key = (instrument.market.value, instrument.symbol, start, end)
        if key not in self._evals:
            try:
                self._evals[key] = self.inner.evaluate(instrument, start, end)
            except Exception as exc:
                self._evals[key] = exc
        hit = self._evals[key]
        if isinstance(hit, Exception):
            raise hit
        frame, report = hit
        return frame.copy(), report

    def is_session_complete(self, market: Market, d: date) -> bool:
        return bool(self.inner.is_session_complete(market, d))

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        return list(self.inner.trading_calendar(market, start, end))


class TieredProvider:
    """Reconciled provider for instruments that matter (held/required), a cheaper single-source
    quality-gated provider for scanning a large candidate universe.

    Every bar still passes the data-quality engine; only the cross-source close reconciliation is
    skipped for scan-only candidates (as in the research scans). Prices used for planning, the
    quality gate and paper settlement always come from the reconciled provider.
    """

    def __init__(self, primary: RunCachedProvider, scan: Any, important: Callable[[], set[str]]) -> None:
        self.primary = primary
        self.scan = scan if isinstance(scan, RunCachedProvider) else RunCachedProvider(scan)
        self._important = important

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        if instrument.symbol in self._important():
            return self.primary.get_daily_bars(instrument, start, end)
        return self.scan.get_daily_bars(instrument, start, end)

    @property
    def can_evaluate(self) -> bool:
        return self.primary.can_evaluate

    def evaluate(self, instrument: Instrument, start: date, end: date) -> tuple[pd.DataFrame, Any]:
        return self.primary.evaluate(instrument, start, end)

    def is_session_complete(self, market: Market, d: date) -> bool:
        return self.primary.is_session_complete(market, d)

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        return self.primary.trading_calendar(market, start, end)


@dataclass
class QualityGate:
    """Blocks the run (no orders) unless every *required* instrument has tradeable, current data.

    Required = the benchmark, every ETF the sleeves may hold, and every current holding. Candidate
    stocks are not required: a failing candidate is excluded from ranking by the strategy (and
    recorded), never silently replaced by fabricated data.

    With a ``guard`` (:class:`~trading_system.app.corporate_actions.HoldingsGuard`), held *stocks* are
    handled without stopping the run: a holding renamed on/before the session is checked under its new
    symbol (settle migrates it), and a holding whose data fails or that left the official listings is
    frozen (alerted; valued at its last mark; never traded) instead of blocking every future run. It
    unfreezes once its data is clean and current again. Core instruments still fail closed.
    """

    provider: Any
    required: Callable[[], Sequence[Instrument]]
    lookback_days: int = 450
    last: dict[str, Any] = field(default_factory=dict)
    guard: Any | None = None
    target_check_limit: int = 100
    target_lookback_days: int = 30

    def _problem(self, inst: Instrument, start: date, session_date: date, details: dict[str, Any]) -> str | None:
        try:
            if getattr(self.provider, "can_evaluate", hasattr(self.provider, "evaluate")):
                frame, report = self.provider.evaluate(inst, start, session_date)
                if not report.tradeable:
                    failures = "; ".join(f"{c.name}: {c.message}" for c in report.failures) or report.status
                    return f"{inst.symbol}: untradeable data ({failures})"
                if report.warnings:
                    details["warnings"][inst.symbol] = [f"{c.name}: {c.message}" for c in report.warnings]
            else:
                frame = self.provider.get_daily_bars(inst, start, session_date)
        except Exception as exc:
            return f"{inst.symbol}: {type(exc).__name__}: {exc}"
        if len(frame) == 0:
            return f"{inst.symbol}: no bars"
        last = frame.index[-1].date()
        if last != session_date:
            # Only "one session behind" can be a publication delay; anything older is a real data failure.
            if last == self._previous_session(inst.market, session_date):
                return f"{inst.symbol}: last bar {last} != session {session_date} (stale; not yet published)"
            return f"{inst.symbol}: last bar {last} != session {session_date} (stale)"
        if self.guard is not None and inst.symbol in self.guard.held():
            from .corporate_actions import frame_actions

            if frame_actions(frame) is None:
                # A split cannot be ruled out: a freezable holding is frozen at its last mark (released once a
                # source with events serves it again); a core holding blocks the run (fail closed).
                source = (frame.attrs.get("provenance") or {}).get("source", "the serving source")
                return (f"{inst.symbol}: corporate actions unknown ({source} has no corporate-action feed; "
                        "a split/dividend cannot be ruled out)")
        return None

    def _previous_session(self, market: Market, session_date: date) -> date | None:
        try:
            sessions = list(self.provider.trading_calendar(market, session_date - timedelta(days=20),
                                                           session_date - timedelta(days=1)))
        except Exception:
            log.debug("previous session of %s %s unknown", market.value, session_date, exc_info=True)
            return None
        return max((d if isinstance(d, date) else d.date() for d in sessions), default=None)

    def evaluate(self, market: Market, session_date: date) -> QualityResult:
        issues: list[str] = []
        details: dict[str, Any] = {"checked": [], "warnings": {}}
        if session_date not in set(self.provider.trading_calendar(market, session_date, session_date)):
            return QualityResult(False, (f"{session_date} is not a {market.value} trading session",), details)
        if not self.provider.is_session_complete(market, session_date):
            details["data_pending"] = True
            return QualityResult(False, (f"{market.value} session {session_date} is not complete yet",), details)
        start = session_date - timedelta(days=self.lookback_days)
        guard = self.guard
        freezable = guard.freezable() if guard is not None else set()
        # Core (never-freezable) instruments first: if *their* session data is not published yet, a stale
        # holding is the same publication delay, not a dead stock, so it must not be frozen (and alerted).
        core_pending = False
        for inst in sorted(self.required(), key=lambda i: i.symbol in freezable):
            details["checked"].append(inst.symbol)
            target = inst
            if guard is not None:
                renamed = guard.pending_rename(inst, session_date)
                if renamed is not None:
                    details.setdefault("renamed", {})[inst.symbol] = renamed.symbol
                    target = renamed
                delisted = guard.listing_problem(inst.symbol)
                if delisted and guard.freeze(inst.symbol, delisted, kind="delisted", session_date=session_date):
                    details.setdefault("frozen", {})[inst.symbol] = delisted
                    continue
                under_review = guard.corporate_action_problem(inst.symbol)
                if under_review and guard.freeze(inst.symbol, under_review, kind="corporate_action",
                                                 session_date=session_date):
                    details.setdefault("frozen", {})[inst.symbol] = under_review
                    continue
            problem = self._problem(target, start, session_date, details)
            if problem is None:
                if guard is not None and guard.release(inst.symbol, session_date):
                    details.setdefault("unfrozen", []).append(inst.symbol)
                continue
            pending = is_pending_issue(problem)
            if inst.symbol not in freezable and pending:
                core_pending = True
            if guard is not None and not (core_pending and pending) \
                    and guard.freeze(inst.symbol, problem, kind="data", session_date=session_date):
                details.setdefault("frozen", {})[inst.symbol] = problem
                continue
            issues.append(problem)
        if guard is not None:
            pruned = guard.registry.prune(guard.held())
            if pruned:
                details["frozen_pruned"] = pruned
        if issues and all(is_pending_issue(i) for i in issues):
            details["data_pending"] = True
        self.last = {"issues": issues, **details}
        return QualityResult(not issues, tuple(issues), details)

    def evaluate_targets(self, market: Market, session_date: date, instruments: Sequence[Instrument],
                         ) -> dict[str, Any]:
        """Gate the strategy's *new* buy targets with the same reconciled checks as required symbols.

        Candidates are already quality-checked one by one while the strategy scans them (single source;
        failures are excluded from ranking). The few that end up as targets are re-checked here against
        the reconciled provider before any order is planned. Bounded for speed: at most
        ``target_check_limit`` symbols (largest weights first, chosen by the caller's ordering) over the
        last ``target_lookback_days``; symbols beyond the cap are reported as ``unchecked``.
        """
        checked_before = set(self.last.get("checked", []))
        todo = [i for i in instruments if i.symbol not in checked_before]
        limit = max(0, int(self.target_check_limit))
        start = session_date - timedelta(days=self.target_lookback_days)
        details: dict[str, Any] = {"warnings": {}}
        failed: dict[str, str] = {}
        for inst in todo[:limit]:
            problem = self._problem(inst, start, session_date, details)
            if problem is not None:
                failed[inst.symbol] = problem
        return {"checked": [i.symbol for i in todo[:limit]], "failed": failed,
                "unchecked": [i.symbol for i in todo[limit:]], "warnings": details["warnings"],
                "already_checked": sorted(checked_before & {i.symbol for i in instruments})}


PENDING_MARKERS = ("(stale; not yet published)", "is not complete yet", "DataNotYetPublishedError")


def is_pending_issue(issue: str) -> bool:
    """Quality issues that mean "the session's data is not published yet" (retry soon), not "bad data"."""
    return any(marker in issue for marker in PENDING_MARKERS)


class SafePriceSource:
    """Close of ``session_date`` per instrument; instruments without a valid current close are omitted
    (the planner then skips them and the risk engine blocks buys while a holding is unpriced)."""

    def __init__(self, provider: Any, lookback_days: int = 14) -> None:
        self.provider, self.lookback_days = provider, lookback_days
        self.missing: dict[str, str] = {}

    def prices(self, market: Market, session_date: date, instruments: Sequence[Instrument]) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for inst in instruments:
            try:
                frame = self.provider.get_daily_bars(inst, session_date - timedelta(days=self.lookback_days),
                                                     session_date)
            except Exception as exc:
                self.missing[inst.symbol] = f"{type(exc).__name__}: {exc}"
                continue
            if len(frame) == 0 or frame.index[-1].date() != session_date:
                self.missing[inst.symbol] = "no bar for the session"
                continue
            close = float(frame["close"].iloc[-1])
            if not close > 0:
                self.missing[inst.symbol] = "non-positive close"
                continue
            out[inst.symbol] = _decimal(close)
        if self.missing:
            log.warning("prices unavailable for %d instruments: %s", len(self.missing), sorted(self.missing))
        return out


class BenchmarkSource:
    """Adjusted close of the market benchmark (dashboard rebases it to 100)."""

    def __init__(self, provider: Any, instrument: Instrument) -> None:
        self.provider, self.instrument = provider, instrument

    def benchmark_values(self, market: Market, session_date: date) -> dict[str, float]:
        try:
            frame = self.provider.get_daily_bars(self.instrument, session_date - timedelta(days=14), session_date)
        except Exception as exc:
            log.warning("benchmark %s unavailable: %s", self.instrument.symbol, exc)
            return {}
        if len(frame) == 0 or frame.index[-1].date() != session_date:
            return {}
        return {self.instrument.symbol: float(frame["adj_close"].iloc[-1])}


class DataCalendar:
    """``ops`` TradingCalendar backed by the verified exchange calendars of the data layer."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider

    def is_trading_day(self, market: Market, d: date) -> bool:
        return d in set(self.provider.trading_calendar(market, d, d))


class DataRefresher:
    """Warms the bar store for required instruments and reports what was fetched and from where.

    ``sources`` in the output (shown on the dashboard's Runs and Risk & data-quality pages) says which
    provider served each instrument, which fallbacks were used, and the cross-check results (blocking
    reconciliation against the independent reference + optional non-blocking Tiingo/Alpaca checks).
    """

    def __init__(self, provider: Any, required: Callable[[], Sequence[Instrument]], lookback_days: int,
                 configured: Callable[[], dict[str, Any]] | None = None) -> None:
        self.provider, self.required, self.lookback_days = provider, required, lookback_days
        self.configured = configured

    def refresh(self, market: Market, session_date: date) -> dict[str, Any]:
        ok, failed = [], {}
        start = session_date - timedelta(days=self.lookback_days)
        coverage = SourceCoverage()
        for inst in self.required():
            try:
                can = getattr(self.provider, "can_evaluate", True)
                fetch = getattr(self.provider, "evaluate", None) if can else None
                if fetch is not None:
                    frame, report = fetch(inst, start, session_date)
                    coverage.add(inst.symbol, frame, report)
                else:
                    frame = self.provider.get_daily_bars(inst, start, session_date)
                    coverage.add(inst.symbol, frame, None)
                ok.append(inst.symbol)
            except Exception as exc:
                failed[inst.symbol] = f"{type(exc).__name__}: {exc}"
                coverage.failed(inst.symbol, failed[inst.symbol])
        sources = coverage.summary()
        if self.configured is not None:
            try:
                sources["configured"] = self.configured()
            except Exception as exc:  # presence check only; never fatal
                sources["configured"] = {"error": f"{type(exc).__name__}"}
        return {"refreshed": len(ok), "failed": failed, "sources": sources}


class SourceCoverage:
    """Per-run record of which data source served each instrument and how the cross-checks went."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def add(self, symbol: str, frame: Any, report: Any | None) -> None:
        attrs = getattr(frame, "attrs", {}) or {}
        prov = attrs.get("provenance") or {}
        row: dict[str, Any] = {"source": prov.get("source", "unknown"), "basis": prov.get("basis")}
        attempts = attrs.get("fallback_attempts") or []
        skipped = [f"{a['source']}: {a['error']}"[:240] for a in attempts if a.get("error")]
        if skipped:
            row["fallback_from"] = skipped
        if report is not None:
            for check in getattr(report, "checks", ()):
                if check.name == "reconciliation":
                    row["reference"] = check.details.get("reference_source") or check.message.split(" ")[0]
                    row["reconciliation"] = check.severity.name
                    mism = check.details.get("mismatches") or []
                    if mism or check.severity.name != "PASS":
                        row["reconciliation_note"] = check.message[:240]
                elif check.name.startswith("cross_check:"):
                    row.setdefault("cross_checks", {})[check.name.split(":", 1)[1]] = {
                        "status": "skipped" if check.details.get("skipped") else check.severity.name,
                        "note": check.message[:200]}
        extra = prov.get("extra") or {}
        if isinstance(extra.get("cross_check"), dict):
            gap = extra["cross_check"].get("adj_close_max_rel_gap")
            if gap is not None:
                row["adj_close_gap_vs_actions_source"] = round(float(gap), 8)
        self.rows[symbol] = row

    def failed(self, symbol: str, error: str) -> None:
        self.rows[symbol] = {"source": None, "error": error[:300]}

    def summary(self) -> dict[str, Any]:
        by_source: dict[str, int] = {}
        mismatches: dict[str, str] = {}
        secondary: dict[str, dict[str, int]] = {}
        fallbacks: dict[str, list[str]] = {}
        for symbol, row in self.rows.items():
            key = str(row.get("source") or "failed")
            by_source[key] = by_source.get(key, 0) + 1
            if row.get("reconciliation") in ("WARN", "FAIL") and row.get("reconciliation_note"):
                mismatches[symbol] = f"{row['reconciliation']}: {row['reconciliation_note']}"
            for name, result in (row.get("cross_checks") or {}).items():
                counts = secondary.setdefault(name, {})
                counts[result["status"]] = counts.get(result["status"], 0) + 1
                if result["status"] == "WARN":
                    mismatches[f"{symbol} vs {name}"] = result["note"]
            if row.get("fallback_from"):
                fallbacks[symbol] = row["fallback_from"]
        return {"by_source": dict(sorted(by_source.items())), "cross_check_issues": mismatches,
                "secondary_checks": secondary, "fallbacks": fallbacks, "instruments": self.rows}


# --------------------------------------------------------------------------- universes


class StaticUniverse:
    """Fixed candidate list (tests, or a user-maintained list)."""

    def __init__(self, instruments: Sequence[Instrument]) -> None:
        self.instruments = list(instruments)

    def __call__(self, as_of: date) -> list[Instrument]:
        return list(self.instruments)


class NseLiquidityUniverse:
    """Candidate pool from official NSE data: EQ/BE common equities ranked by mean traded value over the
    last ``sessions`` bhavcopies with last close >= ``min_price``. Called only on rebalance days."""

    def __init__(self, nse: Any, universe_http: Any, *, pool_size: int = 300, sessions: int = 63,
                 min_price: float = 50.0) -> None:
        self.nse, self.http = nse, universe_http
        self.pool_size, self.sessions, self.min_price = pool_size, sessions, min_price
        self.diagnostics: dict[str, Any] = {}
        self._cache: dict[date, list[Instrument]] = {}

    def __call__(self, as_of: date) -> list[Instrument]:
        if as_of in self._cache:
            return list(self._cache[as_of])
        import pandas as pd

        from trading_system.data import fetch_nse_universe

        members = {m.symbol: m for m in fetch_nse_universe(self.http, include_industry=False).members}
        snaps = self.nse.recent_snapshots(self.sessions, as_of=as_of)
        values = pd.DataFrame({d: s["traded_value"] for d, s in snaps.items()})
        latest = snaps[max(snaps)]
        mean_value = values.reindex(list(members)).mean(axis=1, skipna=False).dropna()
        price = latest["close"].reindex(mean_value.index)
        eligible = mean_value.loc[price.ge(self.min_price).fillna(False)]
        ranked = eligible.sort_values(ascending=False, kind="stable").head(self.pool_size)
        self.diagnostics = {"listed": len(members), "with_full_history": len(mean_value),
                            "price_ok": len(eligible), "pool": len(ranked),
                            "sessions": [str(min(snaps)), str(max(snaps))]}
        pool = [members[s].to_instrument() for s in ranked.index]
        self._cache[as_of] = pool
        return list(pool)


SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks"


class NasdaqScreenerUniverse:
    """Candidate pool for U.S. stocks: Nasdaq Trader common-stock listings intersected with the Nasdaq
    screener, top ``pool_size`` by market cap with last price >= ``min_price``."""

    def __init__(self, listings_http: Any, screener_http: Any, *, pool_size: int = 700,
                 min_price: float = 10.0) -> None:
        self.listings_http, self.screener_http = listings_http, screener_http
        self.pool_size, self.min_price = pool_size, min_price
        self.diagnostics: dict[str, Any] = {}
        self._cache: dict[date, list[Instrument]] = {}

    @staticmethod
    def _num(text: Any) -> float | None:
        try:
            value = float(str(text).replace("$", "").replace(",", "").strip())
        except ValueError:
            return None
        return value

    def __call__(self, as_of: date) -> list[Instrument]:
        if as_of in self._cache:
            return list(self._cache[as_of])
        import json

        from trading_system.data import fetch_us_universe
        from trading_system.data.errors import SchemaError

        members = {m.symbol: m for m in fetch_us_universe(self.listings_http).members}
        response = self.screener_http.get(SCREENER_URL, params={"tableonly": "true", "limit": "25000",
                                                                 "download": "true"})
        try:
            rows = json.loads(response.text)["data"]["rows"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SchemaError(f"unexpected Nasdaq screener payload: {exc}") from exc
        caps: list[tuple[float, str]] = []
        for row in rows:
            symbol = str(row.get("symbol", "")).strip().upper()
            price, cap = self._num(row.get("lastsale")), self._num(row.get("marketCap"))
            if symbol in members and price is not None and price >= self.min_price and cap:
                caps.append((cap, symbol))
        caps.sort(key=lambda item: (-item[0], item[1]))
        pool = [members[s].to_instrument() for _, s in caps[: self.pool_size]]
        self.diagnostics = {"listed_common": len(members), "screener_rows": len(rows), "eligible": len(caps),
                            "pool": len(pool)}
        self._cache[as_of] = pool
        return list(pool)


# --------------------------------------------------------------------------- production stack


@dataclass
class DataStack:
    calendars: Any
    reconciled: Any
    scan: Any
    nse: Any
    nse_http: Any
    nasdaq_http: Any
    optional: dict[str, Any] = field(default_factory=dict)
    configured: dict[str, Any] = field(default_factory=dict)


def optional_source_status(environ: Any = None) -> dict[str, Any]:
    """Which optional signup-based sources are configured (presence only, never values)."""
    from trading_system.secrets import status

    def ok(name: str) -> bool:
        return bool(status(name, environ=environ, use_keyring=environ is None)["configured"])

    return {"tiingo": "configured" if ok("tiingo") else "not configured",
            "alpaca_data": "configured" if ok("alpaca_key_id") and ok("alpaca_secret_key") else "not configured",
            "sec_edgar": "configured" if ok("sec_contact") else "not configured"}


def optional_us_sources(store: Any, common: dict[str, Any], environ: Any = None) -> dict[str, Any]:
    """Store-backed Tiingo / Alpaca market-data providers for the keys that are configured (else empty)."""
    from trading_system.data import StoreBackedProvider
    from trading_system.secrets import lookup

    use_keyring = environ is None
    out: dict[str, Any] = {}
    token = lookup("tiingo", environ=environ, use_keyring=use_keyring)
    if token:
        from trading_system.data.providers.tiingo import TiingoProvider

        out["tiingo"] = StoreBackedProvider(TiingoProvider(token, **common), store)
    key_id = lookup("alpaca_key_id", environ=environ, use_keyring=use_keyring)
    secret = lookup("alpaca_secret_key", environ=environ, use_keyring=use_keyring)
    if key_id and secret:
        from trading_system.data.providers.alpaca import AlpacaDataProvider

        out["alpaca_data"] = StoreBackedProvider(AlpacaDataProvider(key_id, secret, **common), store)
    return out


def build_data_stack(store_path: Path, now_fn: Callable[[], datetime] | None = None, *,
                     environ: Any = None) -> DataStack:
    """Production data stack. India is official-first, the U.S. keeps Yahoo first.

    * IN primary: ``nse_official`` (NSE bhavcopy, CM-archive fallback, adjusted with corporate actions
      verified against official prices) -> Yahoo ``.NS``. Cross-check: Yahoo for official bars, the raw
      bhavcopy for Yahoo bars (a source is never reconciled against itself).
    * US primary: Yahoo -> Tiingo (if a key is configured) -> Alpaca data API (if paper keys are configured)
      -> Nasdaq. Cross-check: Nasdaq; Tiingo/Alpaca add non-blocking cross-checks when configured.
    * Candidate scans (rebalance days): IN official -> Yahoo, US Yahoo only (the optional keyed sources are
      reserved for the instruments that matter; Tiingo's free tier allows 50 requests/hour).

    Calendars are the bundled ones overlaid with the automatically synced official snapshots under
    ``<state_dir>/calendars`` (``store_path`` is ``<state_dir>/market_data.sqlite``). Optional keys come
    from the environment or the OS keyring (``environ`` given = environment only, for tests).
    """
    from trading_system.core.clock import utc_now
    from trading_system.data import (
        BarStore,
        FallbackProvider,
        MarketRouter,
        NasdaqProvider,
        NseBhavcopyProvider,
        QualityGatedProvider,
        StoreBackedProvider,
        YahooProvider,
    )
    from trading_system.data.calendar_sync import load_calendars
    from trading_system.data.nse_archive import NseBhavcopyArchive
    from trading_system.data.providers.composite import SourceAwareReference
    from trading_system.data.providers.nasdaq import nasdaq_http
    from trading_system.data.providers.nse import nse_http
    from trading_system.data.providers.official import OfficialAdjustedProvider

    now = now_fn or utc_now
    calendars = load_calendars(Path(store_path).parent)
    store = BarStore(store_path)
    common: dict[str, Any] = {"calendars": calendars, "now_fn": now}
    n_http, q_http = nse_http(), nasdaq_http()
    yahoo = StoreBackedProvider(YahooProvider(**common), store)
    nasdaq = StoreBackedProvider(NasdaqProvider(q_http, **common), store)
    archive = NseBhavcopyArchive(n_http, documents=store, calendars=calendars, now_fn=now)
    nse_raw = NseBhavcopyProvider(n_http, documents=store, archive=archive, **common)
    nse_store = StoreBackedProvider(nse_raw, store)
    official = OfficialAdjustedProvider(nse_store, yahoo, calendars=calendars, now_fn=now)
    optional = optional_us_sources(store, common, environ)
    keyed = list(optional.values())
    primary = FallbackProvider([official, yahoo, *keyed, nasdaq], **common)
    reference = MarketRouter({
        Market.IN: SourceAwareReference(nse_store, {"nse_official": yahoo}, **common),
        Market.US: SourceAwareReference(nasdaq, {"nasdaq": keyed[0] if keyed else None}, **common),
    }, **common)
    reconciled = QualityGatedProvider(primary, reference=reference, calendars=calendars, now_fn=now,
                                      cross_checks=keyed)
    scan = QualityGatedProvider(FallbackProvider([official, yahoo], **common), calendars=calendars, now_fn=now)
    return DataStack(calendars, reconciled, scan, nse_raw, n_http, q_http, optional,
                     optional_source_status(environ))
