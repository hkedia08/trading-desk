"""Offline tests: India financials from filed XBRL (trimmed real Infosys filings) with point-in-time lookups."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from data_testkit import FakeResponse, FakeSession, fake_http, fixture_bytes

from trading_system.data.errors import AccessDeniedError, SchemaError
from trading_system.data.http import RetryPolicy
from trading_system.data.india_financials import (
    IST,
    IndiaFinancials,
    parse_financials_xbrl,
    parse_results_list,
)
from trading_system.data.store import MemoryDocumentCache

Q3_STANDALONE = "INDAS_117294_1348219_16012025074210.xml"
Q3_CONSOLIDATED = "INDAS_117292_1348213_16012025074012.xml"
Q2_CONSOLIDATED = "INDAS_112851_1276022_17102024074550.xml"


def results_list() -> bytes:
    return fixture_bytes("financials/nse_results_infy_trimmed.json")


def test_parse_quarter_not_year_to_date_even_with_mislabelled_context() -> None:
    q2 = parse_financials_xbrl(fixture_bytes("financials/infy_q2fy25_consolidated.xml"))
    # The filing labels its half-year (FourD) context with the quarter's dates; the reported start decides.
    assert q2["period_start"] == "2024-07-01" and q2["period_end"] == "2024-09-30"
    assert q2["revenue"] == pytest.approx(409_860_000_000.0)
    assert q2["net_profit"] == pytest.approx(65_160_000_000.0)
    assert q2["eps_basic"] == pytest.approx(15.71)
    assert q2["total_assets"] == pytest.approx(1_418_700_000_000.0)
    assert q2["equity"] == pytest.approx(908_300_000_000.0)
    q3 = parse_financials_xbrl(fixture_bytes("financials/infy_q3fy25_standalone.xml"))
    assert q3["period_start"] == "2024-10-01" and q3["revenue"] == pytest.approx(349_150_000_000.0)
    assert q3["net_profit"] == pytest.approx(63_580_000_000.0) and q3["eps_basic"] == pytest.approx(15.31)
    assert q3["total_assets"] is None and q3["equity"] is None  # Q3 filings carry no balance sheet


def test_parse_rejects_entities_html_and_garbage() -> None:
    with pytest.raises(SchemaError, match="DOCTYPE"):
        parse_financials_xbrl(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')
    with pytest.raises(AccessDeniedError):
        parse_financials_xbrl(b"<html><body>Access Denied</body></html>")
    with pytest.raises(SchemaError):
        parse_financials_xbrl(b"<not-closed")


def test_results_list_is_point_in_time_by_broadcast_timestamp() -> None:
    import json

    records = parse_results_list(json.loads(results_list()), "INFY")
    assert [r.xbrl_url.rsplit("/", 1)[-1] for r in records][:2] == [Q3_STANDALONE, Q3_CONSOLIDATED]  # newest first
    assert records[0].filed_at == datetime(2025, 1, 16, 19, 42, 10, tzinfo=IST)
    assert not records[0].consolidated and records[1].consolidated


def source(session: FakeSession, **kw: Any) -> IndiaFinancials:
    http = fake_http(session, name="nse_api", retry=RetryPolicy(max_attempts=1, deny_statuses=frozenset({403, 429})))
    return IndiaFinancials(lambda: http, documents=MemoryDocumentCache(),
                           clock=lambda: datetime(2026, 11, 10, tzinfo=UTC), **kw)


def routes() -> dict[str, Any]:
    return {"api/corporates-financial-results": FakeResponse(200, results_list()),
            Q2_CONSOLIDATED: FakeResponse(200, fixture_bytes("financials/infy_q2fy25_consolidated.xml")),
            Q3_CONSOLIDATED: FakeResponse(200, fixture_bytes("financials/infy_q3fy25_standalone.xml")),
            Q3_STANDALONE: FakeResponse(200, fixture_bytes("financials/infy_q3fy25_standalone.xml")),
            "www.nseindia.com/": FakeResponse(200, b"<html>home</html>")}


def test_point_in_time_uses_only_filings_broadcast_before_as_of() -> None:
    session = FakeSession(routes())
    fin = source(session)
    before_q3 = fin.point_in_time("INFY", datetime(2025, 1, 16, 19, 0, tzinfo=IST))  # 40 minutes before Q3
    assert before_q3 is not None and before_q3["period_end"] == "2024-09-30" and before_q3["consolidated"]
    assert before_q3["filed_at"].startswith("2024-10-17T19:45")
    after_q3 = fin.point_in_time("INFY", datetime(2025, 1, 17, tzinfo=IST))
    assert after_q3 is not None and after_q3["source_url"].endswith(Q3_CONSOLIDATED)
    standalone = fin.point_in_time("INFY", datetime(2025, 1, 17, tzinfo=IST), consolidated=False)
    assert standalone is not None and not standalone["consolidated"]
    assert fin.point_in_time("INFY", datetime(2024, 1, 1, tzinfo=IST)) is None
    with pytest.raises(ValueError):
        fin.point_in_time("INFY", datetime(2025, 1, 17))  # naive timestamps are refused
    calls = len(session.calls)
    fin.point_in_time("INFY", datetime(2025, 1, 17, tzinfo=IST))
    assert len(session.calls) == calls  # list cached for a day, XBRL instances forever


def test_akamai_block_degrades_to_none_and_stops_requests() -> None:
    session = FakeSession({"api/corporates-financial-results": FakeResponse(200, b"<html>Access Denied</html>"),
                           "www.nseindia.com/": FakeResponse(200, b"<html></html>")})
    fin = source(session)
    assert fin.point_in_time("INFY", datetime(2025, 1, 17, tzinfo=IST)) is None
    assert "AccessDenied" in fin.status["INFY"]
    calls = len(session.calls)
    assert fin.point_in_time("TCS", datetime(2025, 1, 17, tzinfo=IST)) is None  # circuit breaker: no request
    assert len(session.calls) == calls
    denied = source(FakeSession({"www.nseindia.com": FakeResponse(403, b"")}))
    assert denied.point_in_time("INFY", datetime(2025, 1, 17, tzinfo=IST)) is None


def test_request_budget_caps_traffic() -> None:
    fin = source(FakeSession(routes()), max_requests=2)  # homepage + list, no budget left for the XBRL
    assert fin.point_in_time("INFY", datetime(2025, 1, 17, tzinfo=IST)) is None
    assert "budget" in fin.status["INFY"]
