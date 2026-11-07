"""Offline E2E: automatic holdings maintenance through the real pipeline (paper broker, OMS, risk, reconcile).

Scenarios on a held NSE stock between sessions: an official symbol change, a 1:2 split (Yahoo-style
back-adjusted history + split event), a cash dividend and a delisting (bars stop). No network.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from trading_system.core.models import Instrument, Market
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import DataUnavailableError
from trading_system.data.symbol_changes import StaticSymbolChanges, SymbolChange
from trading_system.risk.state import RiskStateStore

from .harness import Harness, mid_month_session, month_end_session, sf

MARKET = Market.IN


@dataclass
class Scenario:
    """Per-symbol overrides applied to requests whose ``end`` is on/after ``start``."""

    transforms: list[tuple[str, date, Callable[[pd.DataFrame], pd.DataFrame]]] = field(default_factory=list)
    actions: list[CorporateAction] = field(default_factory=list)
    aliases: dict[str, tuple[str, date]] = field(default_factory=dict)  # new -> (old, listed from)
    truncate: dict[str, date] = field(default_factory=dict)  # symbol -> no bars on/after this date


class ScenarioProvider:
    def __init__(self, inner: Any, scenario: Scenario) -> None:
        self.inner, self.scenario = inner, scenario

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        symbol = instrument.symbol
        if symbol in self.inner.failures:
            raise self.inner.failures[symbol]
        source = symbol
        if symbol in self.scenario.aliases:
            source, listed_from = self.scenario.aliases[symbol]
            if end < listed_from:
                raise DataUnavailableError(f"{symbol} is not listed before {listed_from}")
        frame = self.inner.frames.get(source)
        if frame is None:
            raise DataUnavailableError(f"no bars for {symbol}")
        frame = frame.copy()
        for target, effective, transform in self.scenario.transforms:
            if target == symbol and end >= effective:
                frame = transform(frame)
        cut = self.scenario.truncate.get(symbol)
        if cut is not None and end >= cut:
            frame = frame.loc[frame.index < pd.Timestamp(cut)]
        out = frame.loc[(frame.index >= pd.Timestamp(start)) & (frame.index <= pd.Timestamp(end))].copy()
        actions = [a for a in self.scenario.actions if a.symbol == symbol and a.ex_date <= end]
        if actions:
            out.attrs["corporate_actions"] = actions
        return out

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        return list(self.inner.trading_calendar(market, start, end))

    def is_session_complete(self, market: Market, d: date) -> bool:
        return True


class ScenarioHarness(Harness):
    scenario: Scenario
    renamed_universe: dict[str, tuple[str, date]]

    def __post_init__(self) -> None:
        super().__post_init__()
        self.scenario = Scenario()
        self.renamed_universe = {}

    def wrap_provider(self, provider: Any) -> Any:
        return ScenarioProvider(provider, self.scenario)

    def universe(self) -> Any:
        stocks = list(self.fx.stocks)
        renames = dict(self.renamed_universe)

        def members(day: date) -> list[Instrument]:
            out = []
            for inst in stocks:
                new = renames.get(inst.symbol)
                if new is not None and day >= new[1]:
                    inst = Instrument(new[0], inst.market, inst.exchange, inst.currency, inst.isin, inst.lot_size,
                                      inst.tick_size)
                out.append(inst)
            return out

        return members


def _build(h: Harness) -> tuple[date, date, date]:
    d1 = mid_month_session(MARKET)
    d2, d3 = h.sessions_after(d1, 2)
    assert h.run(d1).status == "succeeded"
    out = h.run(d2)
    assert out.status == "succeeded" and out.summary["settled_fills"] > 0
    return d1, d2, d3


def _held_stock(h: Harness) -> tuple[str, int, Decimal]:
    broker = h.broker()
    try:
        for p in broker.get_account().positions:
            if p.instrument.symbol.startswith("INS") and p.instrument.symbol not in sf.IN_SPECIAL:
                return p.instrument.symbol, p.quantity, p.avg_cost
    finally:
        broker.close()
    raise AssertionError("no plain stock held after the initial build")


def _account(h: Harness) -> tuple[Decimal, Decimal, dict[str, tuple[int, Decimal]]]:
    broker = h.broker()
    try:
        account = broker.get_account()
        return account.cash, account.equity, {p.instrument.symbol: (p.quantity, p.avg_cost) for p in account.positions}
    finally:
        broker.close()


def _ledger(h: Harness) -> tuple[Decimal, dict[str, int]]:
    store = h.oms_store()
    try:
        return store.ledger_cash(), {p.instrument.symbol: p.quantity for p in store.ledger_positions()}
    finally:
        store.close()


def _titles(h: Harness, level: str | None = None) -> list[str]:
    return [m[1] for m in h.notifier.messages if level is None or m[0] == level]


@pytest.fixture(scope="module")
def control(tmp_path_factory: pytest.TempPathFactory) -> dict[date, tuple[Decimal, Decimal, dict[str, Any]]]:
    """The same sessions without any corporate action (reference for continuity checks)."""
    h = Harness(tmp_path_factory.mktemp("control"), MARKET)
    _, d2, d3 = _build(h)
    out = {d2: _account(h)}
    for day in (d3, *h.sessions_after(d3, 1)):
        assert h.run(day).status == "succeeded"
        out[day] = _account(h)
    return out


def test_symbol_rename_of_held_stock_migrates_position(tmp_path: Path) -> None:
    h = ScenarioHarness(tmp_path, MARKET)
    _, _, d3 = _build(h)
    old, qty, avg = _held_stock(h)
    new = "NEW" + old
    h.scenario.aliases[new] = (old, d3)
    h.scenario.truncate[old] = d3  # the old ticker stops printing on the effective date
    h.renamed_universe[old] = (new, d3)
    h.symbol_changes = StaticSymbolChanges([SymbolChange(old, new, d3, "Renamed Industries Ltd")])

    out = h.run(d3)
    assert out.status == "succeeded", out
    assert out.summary["reconcile"] == "ok"
    _, _, positions = _account(h)
    assert old not in positions and positions[new] == (qty, avg)
    _, ledger = _ledger(h)
    assert old not in ledger and ledger[new] == qty
    assert any(f"Symbol change applied: {old} -> {new}" in t for t in _titles(h, "INFO"))
    assert not any("frozen" in t for t in _titles(h))
    books = RiskStateStore(h.paths.risk_dir / "state.json").load().accounts
    keys = {k for acct in books.values() for book in acct.strategy_books.values() for k in book}
    assert f"IN:{new}" in keys and f"IN:{old}" not in keys

    # idempotent: a forced re-run of the same session changes nothing
    again = h.run(d3, force=True, minutes_late=30)
    assert again.status == "succeeded" and _account(h)[2][new] == (qty, avg)

    # the next rebalance (month end) trades the new symbol only, and the run after reconciles
    me = month_end_session(MARKET, d3.year, d3.month)
    rebalance = h.run(me)
    assert rebalance.status == "succeeded", rebalance
    assert rebalance.summary["targets"] > 0
    store = h.oms_store()
    symbols_after = {o.order.instrument.symbol for o in store.orders() if o.order.created_at.date() >= d3}
    store.close()
    assert old not in symbols_after
    nxt = h.sessions_after(me, 1)[0]
    final = h.run(nxt)
    assert final.status == "succeeded" and final.summary["reconcile"] == "ok"
    assert old not in _account(h)[2]


def test_split_of_held_stock_keeps_equity_continuous(tmp_path: Path, control: dict[date, Any]) -> None:
    h = ScenarioHarness(tmp_path, MARKET)
    _, _, d3 = _build(h)
    symbol, qty, avg = _held_stock(h)

    def adjust(frame: pd.DataFrame) -> pd.DataFrame:  # Yahoo back-adjusts the whole history
        frame[["open", "high", "low", "close", "adj_close"]] /= 2
        frame["volume"] *= 2
        return frame

    h.scenario.transforms.append((symbol, d3, adjust))
    h.scenario.actions.append(CorporateAction(symbol, d3, SPLIT, 2.0, "yahoo"))

    out = h.run(d3)
    assert out.status == "succeeded", out
    assert out.summary["reconcile"] == "ok"
    cash, equity, positions = _account(h)
    assert positions[symbol][0] == 2 * qty
    assert positions[symbol][1] == (avg / 2).quantize(Decimal("0.000001"))
    c_cash, c_equity, _ = control[d3]
    assert cash == c_cash  # 2x a whole number of shares: no cash-in-lieu
    assert abs(equity - c_equity) <= Decimal("0.05"), (equity, c_equity)
    assert not h.kill_switch.is_active()
    assert _ledger(h)[1][symbol] == 2 * qty
    assert any(f"Split/bonus applied: {symbol}" in t for t in _titles(h, "INFO"))

    nxt = h.sessions_after(d3, 1)[0]
    later = h.run(nxt)
    assert later.status == "succeeded" and later.summary["reconcile"] == "ok"
    assert _account(h)[2][symbol][0] == 2 * qty  # applied exactly once
    assert abs(_account(h)[1] - control[nxt][1]) <= Decimal("0.05")
    assert not h.kill_switch.is_active()


def test_cash_dividend_is_credited_once(tmp_path: Path, control: dict[date, Any]) -> None:
    h = ScenarioHarness(tmp_path, MARKET)
    _, _, d3 = _build(h)
    symbol, qty, _ = _held_stock(h)
    h.scenario.actions.append(CorporateAction(symbol, d3, DIVIDEND, 7.5, "yahoo"))
    credit = (Decimal(qty) * Decimal("7.5")).quantize(Decimal("0.01"))

    assert h.run(d3).status == "succeeded"
    assert _account(h)[0] - control[d3][0] == credit
    assert h.run(d3, force=True, minutes_late=30).status == "succeeded"
    nxt = h.sessions_after(d3, 1)[0]
    out = h.run(nxt)
    assert out.status == "succeeded" and out.summary["reconcile"] == "ok"
    cash, _, _ = _account(h)
    assert cash - control[nxt][0] == credit
    ledger_cash, _ = _ledger(h)
    assert ledger_cash == cash
    assert sum(f"Dividend credited: {symbol}" in t for t in _titles(h, "INFO")) == 1


def test_delisted_holding_is_frozen_not_fatal_and_never_traded(tmp_path: Path) -> None:
    h = ScenarioHarness(tmp_path, MARKET)
    _, _, d3 = _build(h)
    symbol, qty, _ = _held_stock(h)
    h.scenario.truncate[symbol] = d3  # bars stop (suspended / delisted)
    broker = h.broker()
    mark = broker.marks()[symbol]
    broker.close()

    out = h.run(d3)
    assert out.status == "succeeded", out
    assert out.summary["data_quality"] == "passed"
    frozen = (h.paths.root / "frozen.json").read_text(encoding="utf-8")
    assert symbol in frozen
    assert sum(f"Holding {symbol} frozen" in t for t in _titles(h, "WARNING")) == 1

    me = month_end_session(MARKET, d3.year, d3.month)
    rebalance = h.run(me)
    assert rebalance.status == "succeeded", rebalance
    assert rebalance.summary["targets"] > 0 and rebalance.summary["reconcile"] == "ok"
    store = h.oms_store()
    assert not [o for o in store.orders()
                if o.order.instrument.symbol == symbol and o.order.created_at.date() >= d3]
    store.close()
    assert "frozen holding, not traded" in h.paths.audit_log.read_text(encoding="utf-8")
    _, _, positions = _account(h)
    assert positions[symbol][0] == qty  # still held, valued at its last mark
    broker = h.broker()
    assert broker.marks()[symbol] == mark
    broker.close()
    assert sum(f"Holding {symbol} frozen" in t for t in _titles(h, "WARNING")) == 1  # alerted once

    # trading resumes with clean data: unfrozen automatically
    del h.scenario.truncate[symbol]
    nxt = h.sessions_after(me, 1)[0]
    resumed = h.run(nxt)
    assert resumed.status == "succeeded" and resumed.summary["reconcile"] == "ok"
    assert symbol not in (h.paths.root / "frozen.json").read_text(encoding="utf-8")
    assert any(f"Holding {symbol} unfrozen" in t for t in _titles(h, "INFO"))

def test_held_core_etf_data_failure_still_blocks(tmp_path: Path) -> None:
    h = ScenarioHarness(tmp_path, MARKET)
    _, _, d3 = _build(h)
    _, _, positions = _account(h)
    etf = next(s for s in positions if not s.startswith("INS"))
    h.failures[etf] = sf.quality_error(etf, MARKET)
    out = h.run(d3)
    assert out.status == "blocked" and out.summary["failed_step"] == "quality_gate"
    assert not (h.paths.root / "frozen.json").exists() or etf not in (h.paths.root / "frozen.json").read_text()
