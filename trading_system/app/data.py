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
        return None

    def _previous_session(self, market: Market, session_date: date) -> date | None:
        try:
            sessions = [d for d in self.provider.trading_calendar(market, session_date - timedelta(days=20),
                                                                   session_date - timedelta(days=1))]
        except Exception:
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
    """Warms the bar store for required instruments and reports what was fetched."""

    def __init__(self, provider: Any, required: Callable[[], Sequence[Instrument]], lookback_days: int) -> None:
        self.provider, self.required, self.lookback_days = provider, required, lookback_days

    def refresh(self, market: Market, session_date: date) -> dict[str, Any]:
        ok, failed = [], {}
        start = session_date - timedelta(days=self.lookback_days)
        for inst in self.required():
            try:
                can = getattr(self.provider, "can_evaluate", True)
                fetch = getattr(self.provider, "evaluate", None) if can else None
                if fetch is not None:
                    fetch(inst, start, session_date)
                else:
                    self.provider.get_daily_bars(inst, start, session_date)
                ok.append(inst.symbol)
            except Exception as exc:
                failed[inst.symbol] = f"{type(exc).__name__}: {exc}"
        return {"refreshed": len(ok), "failed": failed}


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

    def __call__(self, as_of: date) -> list[Instrument]:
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
        return [members[s].to_instrument() for s in ranked.index]


SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks"


class NasdaqScreenerUniverse:
    """Candidate pool for U.S. stocks: Nasdaq Trader common-stock listings intersected with the Nasdaq
    screener, top ``pool_size`` by market cap with last price >= ``min_price``."""

    def __init__(self, listings_http: Any, screener_http: Any, *, pool_size: int = 700,
                 min_price: float = 10.0) -> None:
        self.listings_http, self.screener_http = listings_http, screener_http
        self.pool_size, self.min_price = pool_size, min_price
        self.diagnostics: dict[str, Any] = {}

    @staticmethod
    def _num(text: Any) -> float | None:
        try:
            value = float(str(text).replace("$", "").replace(",", "").strip())
        except ValueError:
            return None
        return value

    def __call__(self, as_of: date) -> list[Instrument]:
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
        return pool


# --------------------------------------------------------------------------- production stack


@dataclass
class DataStack:
    calendars: Any
    reconciled: Any
    scan: Any
    nse: Any
    nse_http: Any
    nasdaq_http: Any


def build_data_stack(store_path: Path, now_fn: Callable[[], datetime] | None = None) -> DataStack:
    """Production free-data stack (no credentials): Yahoo primary, NSE bhavcopy / Nasdaq references.

    Calendars are the bundled ones overlaid with the automatically synced official snapshots under
    ``<state_dir>/calendars`` (``store_path`` is ``<state_dir>/market_data.sqlite``).
    """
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
    from trading_system.data.http import utc_now
    from trading_system.data.providers.nasdaq import nasdaq_http
    from trading_system.data.providers.nse import nse_http

    now = now_fn or utc_now
    calendars = load_calendars(Path(store_path).parent)
    store = BarStore(store_path)
    common: dict[str, Any] = {"calendars": calendars, "now_fn": now}
    n_http, q_http = nse_http(), nasdaq_http()
    yahoo = StoreBackedProvider(YahooProvider(**common), store)
    nasdaq = StoreBackedProvider(NasdaqProvider(q_http, **common), store)
    nse_raw = NseBhavcopyProvider(n_http, documents=store, **common)
    primary = FallbackProvider([yahoo, nasdaq], **common)
    reference = MarketRouter({Market.IN: StoreBackedProvider(nse_raw, store), Market.US: nasdaq}, **common)
    reconciled = QualityGatedProvider(primary, reference=reference, calendars=calendars, now_fn=now)
    scan = QualityGatedProvider(yahoo, calendars=calendars, now_fn=now)
    return DataStack(calendars, reconciled, scan, nse_raw, n_http, q_http)
