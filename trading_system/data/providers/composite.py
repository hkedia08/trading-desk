"""Provider composition: ordered fallback across sources, and store-backed incremental caching."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from typing import Any, Protocol

import numpy as np
import pandas as pd

from trading_system.core.models import Instrument

from ..calendars import CalendarMixin, CalendarRegistry, default_calendars
from ..corporate_actions import CorporateAction
from ..errors import AccessDeniedError, DataError, DataUnavailableError, SchemaError, TransientSourceError
from ..frames import BASIS_TOTAL_RETURN, Provenance, attach_provenance, frame_sha256, slice_dates
from ..store import BarStore
from .base import BaseProvider, utc_now

FALLBACK_ERRORS = (DataUnavailableError, TransientSourceError, AccessDeniedError, SchemaError)


class BarSource(Protocol):
    """Structural interface ``FallbackProvider`` needs (``BaseProvider``, ``StoreBackedProvider``, ...)."""

    @property
    def name(self) -> str: ...

    def supports(self, market: Any) -> bool: ...

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame: ...

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]: ...


class FallbackProvider(CalendarMixin):
    """Try providers in order; the first that serves the market and succeeds wins.

    Every attempt is recorded in ``attrs["fallback_attempts"]``. Quality errors are
    *not* swallowed here - only source failures trigger the next provider.
    """

    name = "fallback"

    def __init__(self, providers: Sequence[BarSource], *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now) -> None:
        if not providers:
            raise ValueError("FallbackProvider needs at least one provider.")
        self.providers = list(providers)
        self.calendars = calendars if calendars is not None else default_calendars()
        self.now_fn = now_fn

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        attempts: list[dict[str, str]] = []
        for provider in self.providers:
            if not provider.supports(instrument.market):
                continue
            try:
                frame = provider.get_daily_bars(instrument, start, end)
            except FALLBACK_ERRORS as exc:
                attempts.append({"source": provider.name, "error": f"{type(exc).__name__}: {exc}"})
                continue
            attempts.append({"source": provider.name, "error": ""})
            frame.attrs["fallback_attempts"] = attempts
            return frame
        detail = "; ".join(f"{a['source']}: {a['error']}" for a in attempts) or "no provider serves this market"
        raise DataUnavailableError(f"All sources failed for {instrument.market.value}:{instrument.symbol} ({detail}).")

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]:
        for provider in self.providers:
            if provider.supports(instrument.market):
                try:
                    actions = provider.get_corporate_actions(instrument, start, end)
                except FALLBACK_ERRORS:
                    continue
                if actions:
                    return actions
        return []


class MarketRouter(CalendarMixin):
    """Route each market to its own provider (e.g. IN -> NSE bhavcopy, US -> Nasdaq)."""

    def __init__(self, routes: dict[Any, Any], *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now, name: str = "router") -> None:
        self.routes = dict(routes)
        self.calendars = calendars if calendars is not None else default_calendars()
        self.now_fn = now_fn
        self.name = "+".join(getattr(p, "name", "?") for p in self.routes.values()) or name

    def supports(self, market: Any) -> bool:
        return market in self.routes

    def _route(self, instrument: Instrument) -> Any:
        try:
            return self.routes[instrument.market]
        except KeyError as exc:
            raise DataUnavailableError(f"No provider routed for {instrument.market.value}.") from exc

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        return self._route(instrument).get_daily_bars(instrument, start, end)

    def reference_for(self, instrument: Instrument, primary_source: str | None) -> Any | None:
        """The cross-check provider for bars served by ``primary_source`` (see :class:`SourceAwareReference`)."""
        route = self._route(instrument)
        pick = getattr(route, "reference_for", None)
        return pick(instrument, primary_source) if callable(pick) else route

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]:
        return self._route(instrument).get_corporate_actions(instrument, start, end)


class SourceAwareReference(CalendarMixin):
    """Reconciliation reference that depends on which source served the primary bars.

    A source is never reconciled against itself: e.g. India bars from ``nse_official`` are cross-checked
    against Yahoo, and Yahoo bars (official source unavailable) against the raw NSE bhavcopy. ``None`` in
    ``by_primary`` means "no independent reference for this source".
    """

    def __init__(self, default: Any, by_primary: dict[str, Any | None], *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now) -> None:
        self.default = default
        self.by_primary = dict(by_primary)
        self.calendars = calendars if calendars is not None else default.calendars
        self.now_fn = now_fn
        self.name = getattr(default, "name", "reference")

    def supports(self, market: Any) -> bool:
        return bool(self.default.supports(market))

    def reference_for(self, instrument: Instrument, primary_source: str | None) -> Any | None:
        if primary_source is not None and primary_source in self.by_primary:
            return self.by_primary[primary_source]
        return self.default

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        return self.default.get_daily_bars(instrument, start, end)

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]:
        return self.default.get_corporate_actions(instrument, start, end)


class StoreBackedProvider(CalendarMixin):
    """Serve bars from a ``BarStore`` and fetch only what is missing (idempotent, incremental).

    * Coverage per (market, symbol, source) records the date span already
      requested from the upstream, so pre-listing gaps are not re-fetched.
    * New sessions are fetched with ``overlap_sessions`` of overlap. If the
      overlap disagrees with stored values (a new split/dividend back-adjusted
      history, or a raw revision), the whole covered span is re-fetched and the
      per-field revision summary is written to the store.
    """

    def __init__(self, upstream: BaseProvider, store: BarStore, *, overlap_sessions: int = 5,
                 revision_tolerance: float = 1e-6, now_fn: Callable[[], datetime] | None = None) -> None:
        self.upstream = upstream
        self.store = store
        self.overlap_sessions = overlap_sessions
        self.revision_tolerance = revision_tolerance
        self.calendars = upstream.calendars
        self.now_fn = now_fn or upstream.now_fn
        self.name = upstream.name

    def supports(self, market: Any) -> bool:
        return self.upstream.supports(market)

    def _write(self, instrument: Instrument, frame: pd.DataFrame, reason: str) -> None:
        provenance = frame.attrs.get("provenance", {})
        self.store.write_bars(
            instrument.market, instrument.symbol, self.name, frame,
            url=provenance.get("url", ""), fetched_at=datetime.fromisoformat(provenance["fetched_at"])
            if provenance.get("fetched_at") else self.now_fn(),
            basis=provenance.get("basis", "unknown"),
            meta={"reason": reason, "notes": provenance.get("notes", []),
                  "rejected_non_session_dates": frame.attrs.get("rejected_non_session_dates", []),
                  "dropped_unfinished": frame.attrs.get("dropped_unfinished", [])},
        )
        actions = frame.attrs.get("corporate_actions") or []
        if actions:
            self.store.write_corporate_actions(instrument.market, actions)

    def _fetch(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame | None:
        try:
            return self.upstream.get_daily_bars(instrument, start, end)
        except DataUnavailableError:
            return None

    def _overlap_disagrees(self, instrument: Instrument, fresh: pd.DataFrame) -> bool:
        stored = self.store.read_bars(instrument.market, instrument.symbol, self.name,
                                      fresh.index[0].date(), fresh.index[-1].date())
        common = stored.index.intersection(fresh.index)
        if common.empty:
            return False
        for column in ("close", "adj_close"):
            a = stored.loc[common, column].to_numpy()
            b = fresh.loc[common, column].to_numpy()
            both = np.isfinite(a) & np.isfinite(b) & (a != 0)
            if both.any() and np.max(np.abs(b[both] / a[both] - 1)) > self.revision_tolerance:
                return True
        return False

    @staticmethod
    def _last_complete_date(frame: pd.DataFrame) -> date | None:
        if "close" not in frame.columns or frame.empty:
            return None
        close = pd.to_numeric(frame["close"], errors="coerce")
        valid = close.notna() & np.isfinite(close.to_numpy(dtype=float, na_value=np.nan))
        complete = frame.index[valid]
        return complete[-1].date() if len(complete) else None

    def update(self, instrument: Instrument, start: date, end: date) -> list[str]:
        """Bring the store up to date for ``[start, end]``; returns a log of actions taken."""
        market, symbol = instrument.market, instrument.symbol
        calendar = self.calendar(market)
        end = min(end, calendar.last_completed_session(self.now_fn()))
        log: list[str] = []
        if end < start:
            return log
        coverage = self.store.coverage(market, symbol, self.name)
        if coverage is None:
            frame = self._fetch(instrument, start, end)
            if frame is None:
                raise DataUnavailableError(f"{self.name}: no data for {symbol} in [{start}, {end}].")
            self._write(instrument, frame, "initial")
            last_complete = self._last_complete_date(frame)
            if last_complete is not None:
                self.store.set_coverage(market, symbol, self.name, start, last_complete)
            return [f"initial fetch {start}..{end} ({len(frame)} bars)"]
        cov_start, cov_end = coverage.start, coverage.end
        if start < cov_start:
            frame = self._fetch(instrument, start, cov_start - timedelta(days=1))
            if frame is not None:
                self._write(instrument, frame, "backfill")
            log.append(f"backfill {start}..{cov_start} ({0 if frame is None else len(frame)} bars)")
            cov_start = start
        if end > cov_end:
            overlap_from = cov_end
            for _ in range(self.overlap_sessions):
                try:
                    overlap_from = calendar.previous_session(overlap_from)
                except DataError:
                    break
            overlap_from = max(overlap_from, cov_start)
            frame = self._fetch(instrument, overlap_from, end)
            if frame is not None and self._overlap_disagrees(instrument, frame):
                full = self._fetch(instrument, cov_start, end)
                if full is not None:
                    self._write(instrument, full, "history revised; full refetch")
                    log.append(f"history revised; refetched {cov_start}..{end} ({len(full)} bars)")
                    last_complete = self._last_complete_date(full)
                    if last_complete is not None:
                        cov_end = max(cov_end, last_complete)
            elif frame is not None:
                self._write(instrument, frame, "incremental")
                log.append(f"incremental {overlap_from}..{end} ({len(frame)} bars)")
                last_complete = self._last_complete_date(frame)
                if last_complete is not None:
                    cov_end = max(cov_end, last_complete)
            else:
                log.append(f"no new bars {overlap_from}..{end}")
                if cov_end < end:
                    self.store.set_coverage(market, symbol, self.name, cov_start, cov_end)
                    raise DataUnavailableError(
                        f"{self.name}: no bars after {cov_end} for {symbol} (wanted through {end}); "
                        "refusing to serve stale cached data as current."
                    )
        self.store.set_coverage(market, symbol, self.name, cov_start, cov_end)
        return log

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        log = self.update(instrument, start, end)
        frame = self.store.read_bars(instrument.market, instrument.symbol, self.name, start, end)
        if frame.empty:
            raise DataUnavailableError(f"{self.name}: no stored bars for {instrument.symbol} in [{start}, {end}].")
        frame = slice_dates(frame, start, end)
        provenance = frame.attrs.get("provenance", {})
        basis = provenance.get("basis", "unknown")
        # Only this source's own events: several sources (Yahoo, Tiingo) share the actions table, and mixing
        # them would double every dividend/split.
        actions: list[CorporateAction] | None = self.store.read_corporate_actions(
            instrument.market, instrument.symbol, source=self.name)
        if not actions and basis != BASIS_TOTAL_RETURN:
            actions = None  # source has no corporate-action feed; don't pretend "none happened"
        attach_provenance(frame, Provenance(
            source=self.name,
            fetched_at=datetime.fromisoformat(provenance["fetched_at"]) if provenance else self.now_fn(),
            sha256=frame_sha256(frame), url=provenance.get("url", ""), basis=basis,
            extra={**provenance.get("extra", {}), "update_log": log},
        ), symbol=instrument.symbol, market=instrument.market.value, corporate_actions=actions)
        return frame

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]:
        return self.store.read_corporate_actions(instrument.market, instrument.symbol, start, end, source=self.name)
