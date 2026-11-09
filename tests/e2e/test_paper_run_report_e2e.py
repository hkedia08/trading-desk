"""Regressions from the first production IN paper run (Muhurat session 2026-11-08):

* the EOD statement said "Orders: none" although 32 MOO orders were pending (run finished after midnight);
* the Muhurat bhavcopy was not published at 19:00 IST: the run failed and the next attempt came hours later;
* the data_quality event listed only the 9 ETFs (new buy targets were not gated by the reconciled gate);
* whole-share skips (POWERINDIA) were only a count, not visible in the report/dashboard.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from trading_system.core.models import Instrument, Market
from trading_system.data.errors import DataNotYetPublishedError, DataUnavailableError
from trading_system.ops.dashboard import build_dashboard
from trading_system.ops.schedule import scheduled_run_at

from .harness import Harness, mid_month_session
from .test_zero_maintenance_e2e import IST, _only, scheduler_for, tick_until


def _first_buy_symbol(tmp_path: Path, session: date) -> str:
    probe = Harness(tmp_path / "probe", Market.IN)
    assert probe.run(session).status == "succeeded"
    stocks = sorted(r.order.instrument.symbol for r in probe.broker().open_orders()
                    if r.order.instrument.symbol.startswith("INS"))
    assert stocks, "fixture should buy momentum stocks on the initial build"
    return stocks[0]


class _Scaled:
    """Provider wrapper: one symbol's prices x1000 (returns, hence the strategy's selection, unchanged)."""

    def __init__(self, inner: Any, symbol: str, factor: float = 1000.0) -> None:
        self.inner, self.symbol, self.factor = inner, symbol, factor

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        frame = self.inner.get_daily_bars(instrument, start, end)
        if instrument.symbol == self.symbol:
            frame = frame.copy()
            for column in ("open", "high", "low", "close", "adj_close"):
                if column in frame:
                    frame[column] = frame[column] * self.factor
        return frame

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class _TargetCheckFails:
    """The reconciled target check (30-day window) fails for one symbol; the strategy scan sees clean data."""

    def __init__(self, inner: Any, symbol: str) -> None:
        self.inner, self.symbol = inner, symbol

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        if instrument.symbol == self.symbol and (end - start).days == 30:
            raise DataUnavailableError(f"reference source disagrees for {self.symbol}")
        return self.inner.get_daily_bars(instrument, start, end)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def test_eod_statement_lists_pending_orders_when_the_run_finishes_after_midnight(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    # 16:30 IST + 562 min = 01:52 IST the next calendar day (as in production)
    out = h.run(d1, minutes_late=562)
    assert out.status == "succeeded", out
    assert h.clock.now.astimezone(IST).date() > d1
    sent = out.summary["orders_sent"]
    assert sent > 0

    statement = h.statement(d1)
    assert statement["orders"] == {"SUBMITTED": sent}
    assert statement["pending_orders"] == sent
    rows = statement["order_details"]
    assert len(rows) == sent and all(r["pending"] and r["status"] == "SUBMITTED" for r in rows)
    assert all(r["plan_date"] == d1.isoformat() and r["est_notional"] for r in rows)
    assert float(statement["pending_buy_notional"]) > 0.5 * float(out.summary["equity"])

    md = (h.settings.paths.report_dir / "statements" / "IN" / f"eod_{d1.isoformat()}_paper.md").read_text("utf-8")
    assert "Orders: none" not in md and f"SUBMITTED {sent}" in md
    assert "## Orders" in md and "Est. notional" in md
    assert all(r["symbol"] in md for r in rows)


def test_skipped_targets_are_reported_in_summary_statement_and_dashboard(tmp_path: Path) -> None:
    d1 = mid_month_session(Market.IN)
    symbol = _first_buy_symbol(tmp_path, d1)

    h = Harness(tmp_path / "main", Market.IN)
    h.wrap_provider = lambda provider: _Scaled(provider, symbol)  # type: ignore[method-assign]
    out = h.run(d1)
    assert out.status == "succeeded", out
    skipped = {r["symbol"]: r for r in out.summary["skipped_targets"]}
    assert symbol in skipped, out.summary
    row = skipped[symbol]
    assert "whole shares only" in row["reason"]
    assert float(row["target_value"]) < float(row["price"])
    assert out.summary["targets_skipped"] == len(skipped)
    assert symbol not in {r.order.instrument.symbol for r in h.broker().open_orders()}

    statement = h.statement(d1)
    assert symbol in {s["symbol"] for s in statement["skipped_target_details"]}
    md = (h.settings.paths.report_dir / "statements" / "IN" / f"eod_{d1.isoformat()}_paper.md").read_text("utf-8")
    assert "## Skipped targets" in md and symbol in md

    html = build_dashboard(h.settings, h.store, now=h.clock.now)
    assert "Skipped targets" in html and symbol in html and "whole shares only" in html

    # a later reconcile-only run regenerates the statement without losing the skipped targets
    h.clock.now += timedelta(hours=1)
    rec = h.orchestrator().reconcile(Market.IN, session_date=d1)
    assert rec.status == "succeeded", rec
    assert symbol in {s["symbol"] for s in h.statement(d1)["skipped_target_details"]}


def test_new_buy_targets_are_quality_gated_and_failures_withheld(tmp_path: Path) -> None:
    d1 = mid_month_session(Market.IN)
    symbol = _first_buy_symbol(tmp_path, d1)

    h = Harness(tmp_path / "main", Market.IN)
    h.wrap_provider = lambda provider: _TargetCheckFails(provider, symbol)  # type: ignore[method-assign]
    out = h.run(d1)
    assert out.status == "succeeded", out
    assert out.summary["targets_quality_withheld"] == 1
    assert out.summary["targets_quality_checked"] >= out.summary["targets"] - 1
    assert symbol not in {r.order.instrument.symbol for r in h.broker().open_orders()}
    reasons = {r["symbol"]: r["reason"] for r in out.summary["skipped_targets"]}
    assert reasons[symbol].startswith("data quality:")

    events = h.store.events(category="data_quality", limit=10)
    target_event = next(e for e in events if e.details.get("scope") == "strategy targets")
    assert symbol in target_event.details["failed"]
    assert len(target_event.details["checked"]) > 10, "momentum stocks are gated, not only the ETFs"
    assert target_event.details["candidates"]["scanned"] > 0
    assert any("target(s) withheld" in m[1] for m in h.notifier.messages)


def test_target_quality_check_is_capped(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    original = h.factory

    def capped(settings: Any, market: Market, session_date: date | None = None) -> Any:
        components = original(settings, market, session_date)
        components.quality_gate.target_check_limit = 5  # type: ignore[union-attr]
        return components

    h.factory = capped  # type: ignore[method-assign]
    out = h.run(mid_month_session(Market.IN))
    assert out.status == "succeeded", out
    event = next(e for e in h.store.events(category="data_quality", limit=10)
                 if e.details.get("scope") == "strategy targets")
    assert len(event.details["checked"]) == 5 and event.details["unchecked"]


class _PendingUniverse:
    """Like NseLiquidityUniverse before NSE publishes the session's bhavcopy."""

    def __init__(self, inner: Any, h: Harness, available_from: datetime) -> None:
        self.inner, self.h, self.available_from = inner, h, available_from
        self.calls = 0

    def __call__(self, as_of: date) -> list[Instrument]:
        self.calls += 1
        if self.h.clock.now < self.available_from:
            raise DataNotYetPublishedError(f"No valid NSE bhavcopy for {as_of}: archive returned the previous "
                                           "session")
        return list(self.inner(as_of))


def test_unpublished_official_data_is_retried_every_30_minutes_and_alerted_once(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    h.settings = _only(h, Market.IN)
    d1 = mid_month_session(Market.IN)
    run_at = scheduled_run_at(h.settings.schedules[Market.IN], d1)
    universe = _PendingUniverse(h.fx.universe(), h, available_from=run_at + timedelta(minutes=55))
    h.universe = lambda: universe  # type: ignore[method-assign]
    sched = scheduler_for(h)

    tick_until(h, sched, run_at, run_at + timedelta(hours=2), timedelta(minutes=15))
    attempts = h.store.session_attempts("daily", "IN", d1, "PAPER")
    started = [a.started_at.astimezone(IST).strftime("%H:%M") for a in attempts]
    assert started == ["19:00", "19:30", "20:00"], started
    assert [a.status for a in attempts] == ["blocked", "blocked", "succeeded"]
    assert all(a.summary.get("data_pending") for a in attempts[:2])
    assert attempts[-1].summary["orders_sent"] > 0

    titles = [m[1] for m in h.notifier.messages]
    assert sum("Waiting for official data" in t for t in titles) == 1, titles
    assert not any("Run failed" in t for t in titles), titles
    assert sum("Daily summary" in t for t in titles) == 1


def test_target_quality_never_withholds_a_holding_so_it_is_not_liquidated(tmp_path: Path) -> None:
    """Review finding: a stock filled in settle then failing the target check must not be sold."""
    from .harness import month_end_session

    me = month_end_session(Market.IN, 2026, 3)
    before = max(s for s in Harness(tmp_path / "probe", Market.IN).fx.sessions if s < me)
    h = Harness(tmp_path / "main", Market.IN)
    assert h.run(before).status == "succeeded"  # initial build: orders fill at the month-end open (settle)
    pending = h.broker().open_orders()
    symbol = sorted(r.order.instrument.symbol for r in pending if r.order.instrument.symbol.startswith("INS"))[0]
    h.wrap_provider = lambda provider: _TargetCheckFails(provider, symbol)  # type: ignore[method-assign]
    out = h.run(me)
    assert out.status == "succeeded", out
    held = {p.instrument.symbol: p.quantity for p in h.broker().get_account().positions}
    assert held.get(symbol, 0) > 0
    sells = [r for r in h.broker().open_orders()
             if r.order.instrument.symbol == symbol and r.order.side.value == "SELL"]
    assert sells == [] or sum(r.order.quantity for r in sells) < held[symbol], "holding must not be liquidated"
    assert out.summary.get("targets_quality_withheld", 0) == 0
    event = next(e for e in h.store.events(category="data_quality", limit=10)
                 if e.details.get("scope") == "strategy targets" and e.run_id == out.run_id)
    assert symbol in event.details["held_not_rechecked"]


def test_long_stale_core_data_is_a_quality_failure_not_pending(tmp_path: Path) -> None:
    """Review finding: only "one session behind" may be treated as a publication delay."""
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    cutoff = h.fx.sessions[h.fx.sessions.index(d1) - 3]

    class _Frozen:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
            frame = self.inner.get_daily_bars(instrument, start, end)
            if instrument.symbol == "NIFTYBEES":
                frame = frame.loc[frame.index <= pd.Timestamp(cutoff)]
            return frame

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    h.wrap_provider = lambda provider: _Frozen(provider)  # type: ignore[method-assign]
    out = h.run(d1)
    assert out.status == "blocked" and out.summary["data_quality"] == "FAILED", out.summary
    assert not out.summary.get("data_pending")
    assert any("Data quality gate FAILED" in m[1] for m in h.notifier.messages)


def test_quality_gate_stale_session_is_pending_and_holdings_are_not_frozen(tmp_path: Path) -> None:
    """Before the source publishes the session bar, every symbol looks stale: retry, don't freeze holdings."""
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    d2 = h.sessions_after(d1)[0]
    assert h.run(d1).status == "succeeded"
    assert h.run(d2).status == "succeeded"  # initial build filled: stocks are now held
    d3 = h.sessions_after(d2)[0]

    class _NotYet:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
            frame = self.inner.get_daily_bars(instrument, start, end)
            return frame.loc[frame.index < pd.Timestamp(d3)]

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    h.wrap_provider = lambda provider: _NotYet(provider)  # type: ignore[method-assign]
    out = h.run(d3)
    assert out.status == "blocked" and out.summary["data_quality"] == "pending", out.summary
    assert out.summary["data_pending"]
    assert not h.paths.frozen_registry.exists() or "INS" not in h.paths.frozen_registry.read_text("utf-8")
    assert not any("frozen" in m[1] for m in h.notifier.messages)
    assert not any("Data quality gate FAILED" in m[1] for m in h.notifier.messages)
