"""Fractional U.S. shares, end to end (the first production U.S. run, 2026-11-09/10):

The 0.2%-weight momentum names that cost more than their ~$200 target were skipped under whole shares.
After switching the U.S. planner to fractional shares the next run (strategy not due) must buy exactly
those skipped names, fractionally, without touching anything else; India stays whole-share.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from trading_system.core.models import Market, OrderStatus, Side

from .harness import Harness, mid_month_session
from .test_paper_run_report_e2e import _Scaled

WHOLE_SHARES = "[US.planner]\nfractional_shares = false\n"


class _ScaledMany(_Scaled):
    def __init__(self, inner: object, symbols: set[str], factor: float = 1000.0) -> None:
        super().__init__(inner, "", factor)
        self.symbols = symbols

    def get_daily_bars(self, instrument, start, end):  # type: ignore[no-untyped-def]
        frame = self.inner.get_daily_bars(instrument, start, end)
        if instrument.symbol in self.symbols:
            frame = frame.copy()
            for column in ("open", "high", "low", "close", "adj_close"):
                if column in frame:
                    frame[column] = frame[column] * self.factor
        return frame


def _momentum_buys(tmp_path: Path, session: date) -> list[str]:
    probe = Harness(tmp_path / "probe", Market.US)
    assert probe.run(session).status == "succeeded"
    return sorted(r.order.instrument.symbol for r in probe.broker().open_orders()
                  if r.order.instrument.symbol.startswith("USS"))


def test_skipped_whole_share_targets_are_completed_fractionally_next_session(tmp_path: Path) -> None:
    d1 = mid_month_session(Market.US)
    expensive = set(_momentum_buys(tmp_path, d1)[:3])
    assert len(expensive) == 3

    overlay = tmp_path / "whole.toml"
    overlay.write_text(WHOLE_SHARES, encoding="utf-8")
    h = Harness(tmp_path / "main", Market.US, app_overlay=overlay)
    h.wrap_provider = lambda provider: _ScaledMany(provider, expensive)  # type: ignore[method-assign]

    # Day 1: whole shares (as in production on 2026-11-09): the expensive names are skipped.
    out1 = h.run(d1)
    assert out1.status == "succeeded", out1
    skipped = {r["symbol"] for r in out1.summary["skipped_targets"] if "whole shares only" in r["reason"]}
    assert expensive <= skipped
    first = {r.order.client_order_id: r for r in h.broker().open_orders()}
    assert first and all(isinstance(r.order.quantity, int) for r in first.values())
    assert not expensive & {r.order.instrument.symbol for r in first.values()}

    # Day 2: fractional shares on (packaged default). Day-1 orders fill at the open; the strategy is not
    # due; only the previously skipped names are bought, fractionally, and nothing is sold.
    h.app_overlay = None
    d2 = h.sessions_after(d1)[0]
    out2 = h.run(d2)
    assert out2.status == "succeeded", out2
    broker = h.broker()
    assert all(broker.get_order_status(cid) is OrderStatus.FILLED for cid in first)
    pending = broker.open_orders()
    assert {r.order.instrument.symbol for r in pending} == skipped
    assert all(r.order.side is Side.BUY and r.order.instrument.fractionable for r in pending)
    assert all(not isinstance(r.order.quantity, int) for r in pending if r.order.instrument.symbol in expensive)
    weights = {r["symbol"]: Decimal(r["target_weight"]) for r in out1.summary["skipped_targets"]}
    equity = Decimal(str(out2.summary["equity"]))
    est = {r["symbol"]: Decimal(r["est_notional"]) for r in h.statement(d2)["order_details"] if r["pending"]}
    for r in pending:
        notional = est[r.order.instrument.symbol]  # quantity x day-2 close
        assert Decimal("0.9") * equity * weights[r.order.instrument.symbol] < notional
        assert notional <= equity * weights[r.order.instrument.symbol]
    held_before = {p.instrument.symbol: p.quantity for p in broker.get_account().positions}

    # Day 3: the fractional orders fill; no further completion; ledger reconciles; reports show fractions.
    d3 = h.sessions_after(d2)[0]
    out3 = h.run(d3)
    assert out3.status == "succeeded", out3
    broker = h.broker()
    assert not broker.open_orders()
    positions = {p.instrument.symbol: p.quantity for p in broker.get_account().positions}
    assert all(not isinstance(positions[s], int) for s in expensive)
    assert {s: q for s, q in positions.items() if s in held_before} == held_before
    assert out2.summary["reconcile"] == "ok" and out3.summary["reconcile"] == "ok"
    ledger = {p.instrument.symbol: p.quantity for p in h.oms_store().ledger_positions()}
    assert ledger == positions
    statement = h.statement(d2)
    rows = {r["symbol"]: r for r in statement["order_details"]}
    assert all(isinstance(rows[s]["quantity"], str) and "." in rows[s]["quantity"] for s in expensive)


def test_india_stays_whole_shares(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    d1 = mid_month_session(Market.IN)
    assert h.run(d1).status == "succeeded"
    orders = h.broker().open_orders()
    assert orders and all(isinstance(r.order.quantity, int) and not r.order.instrument.fractionable
                          for r in orders)
