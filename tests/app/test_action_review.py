"""Complex corporate actions on holdings: detection (BSE / SEC), review queue, freeze until resolved, CLI."""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from trading_system.app.action_review import (
    FREEZE,
    PENDING,
    RESOLVED,
    REVIEW,
    ReviewQueueError,
    ReviewStore,
    india_findings,
    review_path,
    sec_findings,
)
from trading_system.app.jobs.action_watch import run_action_watch
from trading_system.core.models import Market
from trading_system.data.bse import BseScrip, parse_bse_corporate_actions

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from data_testkit import fixture_bytes

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_holdings_guard import D0, D1, STOCK, Bars, _frame, _gate, _guard, _paper

TODAY = date(2024, 10, 20)
NOW = datetime(2024, 10, 20, 12, tzinfo=UTC)


def bse_actions() -> list[Any]:
    return parse_bse_corporate_actions(fixture_bytes("reference/bse_corporate_actions_sample.json"))


SCRIPS = [BseScrip("532285", "GEOJITFSL", "INE007B01023", "Active", "Geojit Financial Services Ltd")]
ISINS = {"GEOJIT": ["INE007B01023"], "HERCULES": ["INE688E01024"], "MATRIMONY": ["INE01CZ01010"],
         "RELIANCE": ["INE002A01018"]}


class Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Any = None) -> None:
        self.sent.append((level, title, dict(details or {})))


def test_india_findings_map_by_isin_then_symbol_and_classify() -> None:
    held = {"GEOJIT", "HERCULES", "MATRIMONY", "RELIANCE", "TCS"}
    items = {i["symbol"]: i for i in india_findings(bse_actions(), SCRIPS, ISINS, held, TODAY)}
    assert set(items) == {"GEOJIT", "HERCULES", "MATRIMONY"}  # RELIANCE bonus is automatic, not queued
    assert items["GEOJIT"]["kind"] == "rights" and items["GEOJIT"]["action"] == FREEZE
    assert items["GEOJIT"]["evidence"]["mapped_by"] == "isin"  # BSE symbol GEOJITFSL != NSE GEOJIT
    assert items["HERCULES"]["kind"] == "demerger" and items["HERCULES"]["action"] == FREEZE
    assert items["MATRIMONY"]["kind"] == "buyback" and items["MATRIMONY"]["action"] == REVIEW
    assert items["HERCULES"]["date"] == "2024-10-11" and items["HERCULES"]["source"] == "bse"
    # Outside the window (ex-date more than 30 days ago) nothing is queued.
    assert india_findings(bse_actions(), SCRIPS, ISINS, held, date(2025, 3, 1)) == []


def test_sec_findings_from_submissions() -> None:
    submissions = {"filings": {"recent": {
        "form": ["8-K", "25-NSE", "8-K", "10-Q", "DEFM14A", "8-K"],
        "filingDate": ["2026-11-01", "2026-11-03", "2026-10-30", "2026-10-29", "2026-10-15", "2026-01-02"],
        "items": ["5.01,9.01", "", "2.01", "", "", "3.01"],
        "accessionNumber": ["0001-26-1", "0001-26-2", "0001-26-3", "0001-26-4", "0001-26-5", "0001-26-6"],
        "primaryDocument": ["a.htm", "b.htm", "c.htm", "d.htm", "e.htm", "f.htm"]}}}
    items = sec_findings(submissions, "XYZ", 1234, date(2026, 11, 5))
    kinds = {(i["kind"], i["action"]) for i in items}
    assert kinds == {("change_in_control", FREEZE), ("delisting", REVIEW), ("acquisition_or_disposition", REVIEW),
                     ("merger", FREEZE)}  # the January 3.01 is outside the 30-day window; Form 25 is class-specific
    assert all(i["url"].startswith("https://www.sec.gov/Archives/edgar/data/1234/") for i in items)


def test_review_store_upsert_keeps_resolution_and_follows_renames(tmp_path: Path) -> None:
    store = ReviewStore(tmp_path / "review.json", Market.IN)
    finding = {"key": "IN:A:merger:2026-11-20:1", "symbol": "A", "kind": "merger", "action": FREEZE,
               "date": "2026-11-20", "source": "bse", "summary": "Amalgamation"}
    assert len(store.upsert([finding], now=NOW)) == 1
    assert store.upsert([finding], now=NOW) == []  # seen again: not new
    assert [i["status"] for i in store.items()] == [PENDING] and store.pending_freeze("A")
    assert store.rename("A", "B") == 1 and store.pending_freeze("B") and not store.pending_freeze("A")
    assert store.resolve("B", "checked: cash 10 + 1 share; booked by hand", actor="test") == [finding["key"]]
    store.upsert([{**finding, "symbol": "B"}], now=NOW)
    item = store.items()[0]
    assert item["status"] == RESOLVED and item["resolved_reason"].startswith("checked")
    assert not store.pending_freeze("B")


def test_quality_gate_freezes_until_resolved_even_with_clean_data(tmp_path: Path) -> None:
    broker = _paper(tmp_path)
    store = ReviewStore(tmp_path / "review.json", Market.IN)
    store.upsert([{"key": "IN:STK:demerger:2026-03-20:1", "symbol": "STK", "kind": "demerger", "action": FREEZE,
                   "date": "2026-03-20", "source": "bse", "summary": "Spin Off"},
                  {"key": "IN:NIFTYBEES:merger:2026-03-20:2", "symbol": "NIFTYBEES", "kind": "merger",
                   "action": FREEZE, "date": "2026-03-20", "source": "bse", "summary": "core never frozen"}],
                 now=NOW)
    guard, alerts = _guard(tmp_path, broker, review=store)
    provider = Bars({"STK": _frame([D0, D1]), "NIFTYBEES": _frame([D0, D1])})
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed and "STK" in result.details["frozen"] and guard.frozen() == {"STK"}
    entry = guard.registry.get("STK") or {}
    assert entry["kind"] == "corporate_action" and "review-actions resolve" in entry["reason"]
    assert alerts.sent[-1][0] == "WARNING" and "until the review item is resolved" not in alerts.sent[-1][1]
    # Clean data on the next run does not unfreeze while the item is pending ...
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert guard.frozen() == {"STK"} and "unfrozen" not in result.details
    # ... a data freeze on top keeps the manual-review kind ...
    guard.freeze("STK", "stale", kind="data", session_date=D1)
    assert (guard.registry.get("STK") or {})["kind"] == "corporate_action"
    # ... and resolving the item releases it on the next clean run.
    store.resolve("STK", "terms checked", actor="test")
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.details.get("unfrozen") == ["STK"] and guard.frozen() == set()
    assert STOCK.symbol not in guard.frozen()


def test_unreadable_queue_keeps_freeze_and_is_never_overwritten(tmp_path: Path) -> None:
    broker = _paper(tmp_path)
    store = ReviewStore(tmp_path / "review.json", Market.IN)
    item = {"key": "IN:STK:demerger:2026-03-20:1", "symbol": "STK", "kind": "demerger", "action": FREEZE,
            "date": "2026-03-20", "source": "bse", "summary": "Spin Off"}
    store.upsert([item], now=NOW)
    guard, _ = _guard(tmp_path, broker, review=store)
    provider = Bars({"STK": _frame([D0, D1]), "NIFTYBEES": _frame([D0, D1])})
    _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert guard.frozen() == {"STK"}
    store.path.write_text("{ corrupt", encoding="utf-8")
    with pytest.raises(ReviewQueueError):
        store.pending()
    with pytest.raises(ReviewQueueError):
        store.upsert([{**item, "key": "other"}], now=NOW)
    assert store.path.read_text(encoding="utf-8") == "{ corrupt"  # nothing overwritten
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert guard.frozen() == {"STK"} and "unfrozen" not in result.details


def test_action_watch_job_india_and_us(tmp_path: Path) -> None:
    bse_dir = tmp_path / "reference" / "IN" / "bse"
    bse_dir.mkdir(parents=True)
    (bse_dir / "corporate-actions-2024.json").write_bytes(fixture_bytes("reference/bse_corporate_actions_sample.json"))
    (tmp_path / "universe" / "IN").mkdir(parents=True)
    (tmp_path / "universe" / "IN" / "isins.json").write_text(json.dumps(
        {"fetched_at": NOW.isoformat(), "isins": ISINS}), encoding="utf-8")
    (bse_dir / "scrips-active.json").write_text(json.dumps(
        [{"SCRIP_CD": "532285", "scrip_id": "GEOJITFSL", "ISIN_NUMBER": "INE007B01023", "Status": "Active",
          "Scrip_Name": "Geojit"}]), encoding="utf-8")

    class Sec:
        def company_tickers(self) -> dict[str, int]:
            return {"XYZ": 1234}

        def submissions(self, cik: int) -> dict[str, Any]:
            return {"filings": {"recent": {"form": ["25-NSE"], "filingDate": ["2024-10-18"], "items": [""],
                                           "accessionNumber": ["0001-24-9"], "primaryDocument": ["x.htm"]}}}

    alerts = Alerts()
    held = {Market.IN: {"GEOJIT", "MATRIMONY"}, Market.US: {"XYZ", "NOCIK"}}
    out = run_action_watch(tmp_path, NOW, alerts=alerts, held=lambda m: held[m], nse_http_factory=None,
                           environ={"TS_SEC_CONTACT": "Jane Doe jane@example.com"},
                           sec_client_factory=lambda contact, docs: Sec())
    assert out["IN"]["new"] == 2 and out["US"]["new"] == 1 and out["US"]["no_cik"] == ["NOCIK"]
    levels = sorted((lvl, title) for lvl, title, _ in alerts.sent)
    assert ("WARNING", "Corporate action on held GEOJIT: rights") in levels
    assert ("INFO", "Corporate action on held MATRIMONY: buyback") in levels
    assert ("INFO", "Corporate action on held XYZ: delisting") in levels
    assert review_path(tmp_path, Market.US).exists()
    again = run_action_watch(tmp_path, NOW, alerts=alerts, held=lambda m: held[m],
                             environ={"TS_SEC_CONTACT": "Jane Doe jane@example.com"},
                             sec_client_factory=lambda contact, docs: Sec())
    assert again["IN"]["new"] == 0 and again["US"]["new"] == 0  # alerted once
    no_contact = run_action_watch(tmp_path, NOW, alerts=alerts, held=lambda m: held[m], environ={})
    assert "not configured" in no_contact["US"]["skipped"]


def test_review_actions_cli(tmp_path: Path) -> None:
    from trading_system.ops.cli import main

    env = {"TS_HOME": str(tmp_path), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false"}
    state = tmp_path / "var" / "paper" / "state"
    ReviewStore.for_state_dir(state, Market.IN).upsert([{
        "key": "IN:STK:merger:2026-11-20:1", "symbol": "STK", "kind": "merger", "action": FREEZE,
        "date": "2026-11-20", "source": "bse", "summary": "Amalgamation"}], now=NOW)
    out = io.StringIO()
    assert main(["review-actions", "list"], stdout=out, environ=env) == 0
    assert "STK" in out.getvalue() and "pending" in out.getvalue()
    out = io.StringIO()
    assert main(["review-actions", "resolve", "--market", "IN", "--symbol", "STK"], stdout=out, environ=env) == 3
    out = io.StringIO()
    assert main(["review-actions", "resolve", "--market", "IN", "--symbol", "stk", "--reason", "booked by hand"],
                stdout=out, environ=env) == 0
    assert not ReviewStore.for_state_dir(state, Market.IN).pending()
    assert main(["review-actions", "resolve", "--market", "IN", "--symbol", "STK", "--reason", "x"],
                stdout=io.StringIO(), environ=env) == 1
