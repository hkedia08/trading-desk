"""``reference_data_refresh`` maintenance job, fully offline (real trimmed fixtures behind fake HTTP)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from trading_system.core.models import Market
from trading_system.data.http import HttpClient, RetryPolicy

FIXTURES = Path(__file__).parents[1] / "data" / "fixtures" / "reference"
NOW = datetime(2026, 11, 8, 12, tzinfo=UTC)
CONTACT = {"TS_SEC_CONTACT": "Test Person test@example.com"}


class Resp:
    def __init__(self, status: int, content: bytes) -> None:
        self.status_code, self.content, self.headers = status, content, {}


class Session:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes, self.calls = routes, []

    def get(self, url: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Resp:
        return self._route(url)

    def post(self, url: str, *, data: Any = None, headers: Any = None, timeout: Any = None) -> Resp:
        return self._route(url)

    def _route(self, url: str) -> Resp:
        self.calls.append(url)
        for key, value in self.routes.items():
            if key in url:
                return value(url) if callable(value) else value
        return Resp(404, b"not found")


def _client(session: Session, name: str = "t") -> HttpClient:
    return HttpClient(name=name, session=session, min_interval=0.0, retry=RetryPolicy(max_attempts=1),
                      sleep=lambda _: None)


def _bse_year(url: str) -> Resp:
    sample = json.loads((FIXTURES / "bse_corporate_actions_sample.json").read_text())
    rows = [dict(row, scrip_code=row["scrip_code"] + i * 1_000_000) for i in range(12) for row in sample]
    return Resp(200, json.dumps(rows).encode())


def _routes(**overrides: Any) -> dict[str, Any]:
    scrips = json.dumps([{"SCRIP_CD": "500325", "scrip_id": "RELIANCE", "ISIN_NUMBER": "INE002A01018",
                          "Status": "Active", "Scrip_Name": "Reliance"}]).encode()
    routes: dict[str, Any] = {
        "delisted.xlsx": Resp(200, (FIXTURES / "nse_delisted_trimmed.xlsx").read_bytes()),
        "DefaultData": _bse_year,
        "ListofScripData": Resp(200, scrips),
        "getTotalReturnIndexString": Resp(200, b"<!DOCTYPE html><html>Sitefinity Login</html>"),
        "Changes": Resp(200, _sp500_history_plus_one_day()),
        "sp500.csv": Resp(200, _sp500_current()),
    }
    for day in ("04112026", "05112026", "06112026"):
        routes[f"ind_close_all_{day}"] = Resp(200, (FIXTURES / f"ind_close_all_{day}.csv").read_bytes())
    routes.update(overrides)
    return routes


def _sp500_current() -> bytes:
    import lzma
    from importlib import resources

    return lzma.decompress(resources.files("trading_system.data").joinpath(
        "resources", "sp500_current_constituents.csv.xz").read_bytes())


def _sp500_history_plus_one_day() -> bytes:
    from trading_system.data.sp500 import Sp500Membership

    rows = Sp500Membership.vendored().rows
    lines = [f"{d.isoformat()},\"{','.join(sorted(m))}\"" for d, m in rows]
    lines.append(f"2026-11-02,\"{','.join(sorted(rows[-1][1]))}\"")
    return ("date,tickers\n" + "\n".join(lines) + "\n").encode()


class SecFake:
    def __init__(self) -> None:
        import gzip

        tickers = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
                   "1": {"cik_str": 1015647, "ticker": "AAAU", "title": "Almaden"}}
        self.session = Session({"company_tickers": Resp(200, json.dumps(tickers).encode()),
                                "form.gz": Resp(200, gzip.compress((FIXTURES / "sec_form_2024q1_trimmed.idx")
                                                                   .read_bytes()))})

    def __call__(self, contact: str, documents: Any) -> Any:
        from trading_system.data.sec_edgar import SecEdgarClient

        assert contact == CONTACT["TS_SEC_CONTACT"]
        return SecEdgarClient(http=_client(self.session, "sec"), documents=documents, clock=lambda: NOW)


class Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Any = None) -> None:
        self.sent.append((level, title))


def _run(tmp_path: Path, session: Session, alerts: Alerts, now: datetime = NOW, environ: Any = None,
         sec: Any = None) -> dict[str, Any]:
    from trading_system.app.jobs.reference_data import run_reference_refresh

    factories = {name: (lambda n=name: _client(session, n)) for name in ("nse", "bse", "nifty", "github")}
    return run_reference_refresh(tmp_path, now, alerts=alerts, http_factories=factories,
                                 environ=CONTACT if environ is None else environ, sec_client_factory=sec or SecFake())


def test_job_is_registered_daily() -> None:
    import trading_system.app.jobs.reference_data  # noqa: F401
    from trading_system.ops.maintenance import JOBS

    assert JOBS["reference_data_refresh"].interval == timedelta(days=1)


def test_refresh_all_sources_with_provenance_then_respect_cadence(tmp_path: Path) -> None:
    session, alerts = Session(_routes()), Alerts()
    out = _run(tmp_path, session, alerts)
    assert all(out[name]["ok"] for name in ("nse_delisted", "bse_corporate_actions", "nifty_tri",
                                            "sp500_membership", "sec")), out
    ref = tmp_path / "reference"
    assert json.loads((ref / "IN" / "delisted.xlsx.meta.json").read_text())["summary"]["rows"] > 60
    assert (ref / "IN" / "bse" / "corporate-actions-2026.json").exists()
    tri = json.loads((ref / "IN" / "tri" / "nifty_50.json").read_text())
    assert tri["provenance"]["basis"] == "estimated_tri_from_official_price_and_yield"
    assert "login" in tri["provenance"]["attempts"][0]["error"] and len(tri["series"]) == 3
    assert out["sp500_membership"]["origin"] == "refreshed"
    assert json.loads((ref / "US" / "sec" / "cik_history.json").read_text())["AAPL"]["cik"] == 320193
    assert json.loads((ref / "US" / "sec" / "delistings.json").read_text())["filings"]
    assert not [a for a in alerts.sent if a[0] != "INFO"]
    calls = len(session.calls)
    again = _run(tmp_path, session, alerts, now=NOW + timedelta(hours=2))
    assert all("skipped" in again[name] for name in ("nse_delisted", "bse_corporate_actions", "sp500_membership"))
    assert len(session.calls) == calls


def test_denied_source_backs_off_for_three_days_and_alerts_once_a_day(tmp_path: Path) -> None:
    session, alerts = Session(_routes(DefaultData=Resp(403, b"Access Denied"))), Alerts()
    out = _run(tmp_path, session, alerts)
    assert out["bse_corporate_actions"]["denied"] and out["nse_delisted"]["ok"]
    stale = [a for a in alerts.sent if a == ("WARNING", "Reference data stale: bse_corporate_actions")]
    assert len(stale) == 1
    bse_calls = sum("DefaultData" in u for u in session.calls)
    later = _run(tmp_path, session, alerts, now=NOW + timedelta(days=1, hours=1))
    assert later["bse_corporate_actions"]["skipped"] == "not due"
    assert sum("DefaultData" in u for u in session.calls) == bse_calls          # never hammered
    assert len([a for a in alerts.sent if a[1] == "Reference data stale: bse_corporate_actions"]) == 2
    _run(tmp_path, Session(_routes()), alerts, now=NOW + timedelta(days=3, hours=1))
    state = json.loads((tmp_path / "reference" / "job_state.json").read_text())
    assert state["bse_corporate_actions"]["last_error"] is None


def test_missing_sec_contact_is_reported_once(tmp_path: Path) -> None:
    alerts = Alerts()
    out = _run(tmp_path, Session(_routes()), alerts, environ={})
    assert "TS_SEC_CONTACT" in out["sec"]["skipped"]
    _run(tmp_path, Session(_routes()), alerts, now=NOW + timedelta(days=1), environ={})
    assert alerts.sent.count(("INFO", "SEC EDGAR reference data disabled")) == 1


def test_known_missing_index_snapshots_are_not_rerequested_daily(tmp_path: Path) -> None:
    session = Session(_routes())
    _run(tmp_path, session, Alerts())
    first = sum("ind_close_all" in u for u in session.calls)
    missing = json.loads((tmp_path / "reference" / "IN" / "tri" / "missing_snapshots.json").read_text())
    assert len(missing) > 200 and all(d <= "2026-11-05" for d in missing)
    session.calls.clear()
    _run(tmp_path, session, Alerts(), now=NOW + timedelta(days=1, hours=1))
    assert first > 400 and sum("ind_close_all" in u for u in session.calls) <= 10


def test_universe_alert_carries_official_delisting_evidence(tmp_path: Path) -> None:
    from trading_system.app.jobs.universe import delisting_evidence

    _run(tmp_path, Session(_routes()), Alerts())
    india = delisting_evidence(tmp_path, Market.IN, "SINTEX")
    assert india is not None and "Voluntary Delisting" in india["summary"]
    assert delisting_evidence(tmp_path, Market.IN, "RELIANCE") is None
    us = delisting_evidence(tmp_path, Market.US, "AAAU")       # CIK 1015647 filed a Form 25 in the fixture
    assert us is not None and "SEC Form 25" in us["summary"]
    aapl = delisting_evidence(tmp_path, Market.US, "AAPL")
    assert aapl is not None and "rename is possible" in aapl["summary"]
    assert delisting_evidence(tmp_path, Market.US, "ZZZZ") is None


@pytest.mark.parametrize("market", [Market.IN, Market.US])
def test_evidence_lookup_without_reference_data_is_none(tmp_path: Path, market: Market) -> None:
    from trading_system.app.jobs.universe import delisting_evidence

    assert delisting_evidence(tmp_path, market, "ANY") is None
