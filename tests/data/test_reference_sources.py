"""Offline tests for the free survivorship / corporate-action / benchmark / fundamentals sources.

Fixtures under ``fixtures/reference/`` are real files trimmed to a few rows (NSE legacy + UDiFF
bhavcopies around the TATASTEEL 2022 split and the RELIANCE 2024 bonus, NSE index snapshots, a BSE
corporate-action sample, SEC companyfacts for Apple and an EDGAR form index); the delisted workbook
keeps the real structure and rows (promoter names omitted).
"""

from __future__ import annotations

import gzip
import json
import math
from datetime import UTC, date, timedelta

import pandas as pd
import pytest
from data_testkit import FakeResponse, FakeSession, build_xlsx, fake_http, fixed_now, utc

from trading_system.core.models import Market
from trading_system.data.bse import (
    BONUS,
    BUYBACK,
    CONSOLIDATION,
    DEMERGER,
    DISTRIBUTION,
    MERGER,
    RESOLUTION_PLAN,
    RIGHTS,
    BseCorporateActionFeed,
    BseScrip,
    map_to_nse,
    parse_bse_corporate_actions,
    parse_bse_scrips,
    parse_purpose,
)
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import AccessDeniedError, DataUnavailableError, SchemaError
from trading_system.data.http import RetryPolicy
from trading_system.data.nifty_indices import (
    BASIS_ESTIMATED_TRI,
    BASIS_OFFICIAL_TRI,
    NseIndexSnapshotArchive,
    TotalReturnIndexSource,
    estimate_total_return_index,
    fetch_official_tri,
    parse_index_snapshot,
    parse_official_tri,
)
from trading_system.data.nse_archive import (
    NseBhavcopyArchive,
    NseDelistedFeed,
    PointInTimeNseUniverse,
    adjustment_factors,
    archive_formats,
    build_nse_panel,
    canonical_symbol,
    legacy_bhavcopy_url,
    parse_legacy_bhavcopy,
    parse_nse_delisted,
    parse_udiff_bhavcopy,
    udiff_bhavcopy_url,
    unexplained_jumps,
)
from trading_system.data.sec_edgar import (
    SecConfigError,
    SecEdgarClient,
    facts_for,
    fundamental_factors,
    parse_form_index,
    pit_annual,
    quarters_between,
    sec_contact,
    sec_http,
)
from trading_system.data.sp500 import (
    Sp500Membership,
    membership_changes,
    parse_sp500_current,
    parse_sp500_history,
    refresh_sp500,
    split_ticker,
    yahoo_symbol,
)
from trading_system.data.symbol_changes import SymbolChange
from trading_system.data.xlsx import excel_serial_to_date, read_xlsx

REF = "reference/"
NOW = utc(2026, 11, 8, 12)


def fx(name: str) -> bytes:
    from data_testkit import fixture_bytes

    return fixture_bytes(REF + name)


# --------------------------------------------------------------------------- HTTP POST


def test_http_post_is_polite_and_trips_the_breaker_on_denial():
    session = FakeSession({"/ok": FakeResponse(200, b"{}"), "/deny": FakeResponse(403, b"no")})
    http = fake_http(session, retry=RetryPolicy(max_attempts=2))
    assert http.post("https://x/ok", data="{}").status == 200
    assert session.calls[-1]["method"] == "POST" and session.calls[-1]["data"] == "{}"
    with pytest.raises(AccessDeniedError):
        http.post("https://x/deny", data="{}")
    with pytest.raises(AccessDeniedError):
        http.get("https://x/ok")  # breaker stays tripped for every method
    http.reset_block()
    http.block("login page")
    assert http.blocked


# --------------------------------------------------------------------------- XLSX + NSE delisted list


def test_xlsx_reader_reads_sheets_and_rejects_unsafe_or_wrong_content():
    content = build_xlsx({"S1": [["a", "b"], ["x", 42]], "S2": [["only"]]})
    assert read_xlsx(content) == {"S1": [["a", "b"], ["x", "42"]], "S2": [["only"]]}
    with pytest.raises(SchemaError, match="HTML"):
        read_xlsx(b"<html>login</html>")
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("xl/workbook.xml", '<!DOCTYPE x [<!ENTITY a "b">]><workbook/>')
    with pytest.raises(SchemaError, match="DOCTYPE"):
        read_xlsx(buf.getvalue())
    assert excel_serial_to_date("37361") == date(2002, 4, 15)


def test_parse_real_nse_delisted_workbook():
    items = parse_nse_delisted(fx("nse_delisted_trimmed.xlsx"))
    cabot = next(i for i in items if i.symbol == "CABOTINDIA")
    assert cabot.delisted_on == date(2002, 4, 15) and cabot.reason == "Voluntary Delisting"
    assert cabot.sheet == "delisted" and cabot.board == "Main Board"
    sintex = next(i for i in items if i.symbol == "SINTEX")
    assert sintex.delisted_on == date(2023, 3, 10)
    compulsory = [i for i in items if i.sheet == "Add Data-Comp. Delisted"]
    assert compulsory and all(i.reason == "Compulsory Delisting" and i.delisted_on for i in compulsory)
    assert not any(i.sheet == "Promoter_comp.delisted" for i in items)  # no dates: not a delisting record
    assert {i.reason for i in items} >= {"Voluntary Delisting", "Compulsory Delisting"}


def test_delisted_schema_changes_are_refused():
    with pytest.raises(SchemaError, match="no 'delisted' sheet"):
        parse_nse_delisted(build_xlsx({"Other": [["Symbol", "Delisted Date"], ["A", 40000]]}))
    with pytest.raises(SchemaError, match="columns changed"):
        parse_nse_delisted(build_xlsx({"delisted": [["Symbol", "Delisted Date"], ["A", 40000]]}))
    rows = [["Symbol", "Company Name", "Board", "Delisted Date", "Type of Delisting"]]
    rows += [[f"S{i}", "x", "Main Board", "garbage", "Voluntary Delisting"] for i in range(60)]
    with pytest.raises(SchemaError, match="no parseable date"):
        parse_nse_delisted(build_xlsx({"delisted": rows}))


def test_delisted_feed_caches_and_never_replaces_good_data_with_a_bad_download(tmp_path):
    session = FakeSession({"delisted.xlsx": [FakeResponse(200, fx("nse_delisted_trimmed.xlsx")),
                                            FakeResponse(200, b"<html>maintenance</html>")]})
    feed = NseDelistedFeed(tmp_path, lambda: fake_http(session), clock=fixed_now(NOW))
    assert feed.refresh()["refreshed"] and len(feed.securities()) > 60
    assert feed.refresh()["reason"] == "cache fresh"
    status = feed.refresh(force=True)
    assert not status["refreshed"] and len(status["errors"]) == 2   # both mirrors served HTML
    assert len(feed.securities()) > 60                               # cached copy intact
    meta = json.loads((tmp_path / "delisted.xlsx.meta.json").read_text())
    assert meta["summary"]["rows"] > 60 and len(meta["sha256"]) == 64


# --------------------------------------------------------------------------- bhavcopy archives


def test_archive_format_selection_and_urls():
    assert archive_formats(date(2022, 7, 28)) == ("legacy",)
    assert archive_formats(date(2024, 3, 1)) == ("legacy", "udiff")
    assert archive_formats(date(2024, 7, 8)) == ("udiff",)
    assert legacy_bhavcopy_url(date(2022, 7, 8)).endswith("/EQUITIES/2022/JUL/cm08JUL2022bhav.csv.zip")
    assert udiff_bhavcopy_url(date(2024, 10, 28)).endswith("/cm/BhavCopy_NSE_CM_0_0_0_20241028_F_0000.csv.zip")


def test_parse_legacy_and_udiff_bhavcopies_keep_raw_prices():
    legacy = parse_legacy_bhavcopy(fx("cm28JUL2022bhav.csv.zip"), date(2022, 7, 28)).set_index("symbol")
    assert legacy.at["TATASTEEL", "close"] == 100.35
    assert legacy.at["TATASTEEL", "prev_close"] == 959.4         # NSE does not adjust PREVCLOSE for the split
    assert legacy.at["TATASTEEL", "isin"] == "INE081A01012"
    assert legacy.at["TATASTEEL", "traded_value"] == pytest.approx(13644336927.1)
    udiff = parse_udiff_bhavcopy(fx("BhavCopy_NSE_CM_0_0_0_20241028_F_0000.csv.zip"), date(2024, 10, 28))
    udiff = udiff.set_index("symbol")
    assert udiff.at["RELIANCE", "close"] == 1334.35 and udiff.at["RELIANCE", "prev_close"] == 2655.70
    assert udiff.at["NIFTYBEES", "isin"].startswith("INF")
    with pytest.raises(DataUnavailableError, match="embeds"):
        parse_legacy_bhavcopy(fx("cm28JUL2022bhav.csv.zip"), date(2022, 7, 29))
    with pytest.raises(DataUnavailableError, match="embeds"):
        parse_udiff_bhavcopy(fx("BhavCopy_NSE_CM_0_0_0_20241028_F_0000.csv.zip"), date(2024, 10, 25))
    with pytest.raises(SchemaError, match="HTML"):
        parse_udiff_bhavcopy(b"<!DOCTYPE html><html>", date(2024, 10, 28))


def _archive_session() -> FakeSession:
    return FakeSession({
        "cm27JUL2022bhav": FakeResponse(200, fx("cm27JUL2022bhav.csv.zip")),
        "cm28JUL2022bhav": FakeResponse(200, fx("cm28JUL2022bhav.csv.zip")),
        "_20241025_F_": FakeResponse(200, fx("BhavCopy_NSE_CM_0_0_0_20241025_F_0000.csv.zip")),
        "_20241028_F_": FakeResponse(200, fx("BhavCopy_NSE_CM_0_0_0_20241028_F_0000.csv.zip")),
    })


def test_archive_fetches_validates_and_caches():
    session = _archive_session()
    archive = NseBhavcopyArchive(fake_http(session), now_fn=fixed_now(NOW))
    tables = archive.sessions(date(2022, 7, 27), date(2022, 7, 28))
    assert sorted(tables) == [date(2022, 7, 27), date(2022, 7, 28)]
    calls = len(session.calls)
    archive.session(date(2022, 7, 28))
    assert len(session.calls) == calls                       # served from the document cache
    assert archive.sources[date(2022, 7, 28)]["cached"] and archive.sources[date(2022, 7, 28)]["format"] == "legacy"
    archive.session(date(2024, 10, 28))
    assert archive.sources[date(2024, 10, 28)]["format"] == "udiff"


def test_archive_falls_back_between_formats_and_remembers_overdue_absence():
    # 2024-03-01: legacy 404 -> UDiFF tried; both missing -> unavailable (overdue, remembered)
    session = FakeSession()
    archive = NseBhavcopyArchive(fake_http(session), now_fn=fixed_now(NOW))
    with pytest.raises(DataUnavailableError, match="No NSE archive bhavcopy"):
        archive.session(date(2024, 3, 1))
    assert any("cm01MAR2024bhav" in u for u in session.urls()) and any("_20240301_F_" in u for u in session.urls())
    calls = len(session.calls)
    with pytest.raises(DataUnavailableError):
        archive.session(date(2024, 3, 1))
    assert len(session.calls) == calls


def test_archive_stops_on_access_denial():
    session = FakeSession({"cm27JUL2022bhav": FakeResponse(403, b"denied")})
    archive = NseBhavcopyArchive(fake_http(session), now_fn=fixed_now(NOW))
    with pytest.raises(AccessDeniedError):
        archive.session(date(2022, 7, 27))
    assert archive.http.blocked


def _tables() -> dict[date, pd.DataFrame]:
    return {date(2022, 7, 27): parse_legacy_bhavcopy(fx("cm27JUL2022bhav.csv.zip"), date(2022, 7, 27)),
            date(2022, 7, 28): parse_legacy_bhavcopy(fx("cm28JUL2022bhav.csv.zip"), date(2022, 7, 28))}


def test_panel_excludes_etfs_and_merges_official_renames():
    tables = _tables()
    renamed = {d: t.assign(symbol=t["symbol"].replace({"INFY": "OLDINFY"})) if d == date(2022, 7, 27) else t
               for d, t in tables.items()}
    change = SymbolChange("OLDINFY", "INFY", date(2022, 7, 28))
    panel = build_nse_panel(renamed, symbol_changes=[change])
    assert "NIFTYBEES" not in panel.close.columns              # INF ISIN: ETF units, not company shares
    assert panel.close["INFY"].notna().all() and "OLDINFY" not in panel.close.columns
    assert panel.renamed == {"INFY": ["OLDINFY"]}
    assert panel.isins["TATASTEEL"] == {"INE081A01012"}
    assert canonical_symbol("OLDINFY", date(2022, 7, 27), [change]) == "INFY"
    assert canonical_symbol("OLDINFY", date(2022, 7, 28), [change]) == "OLDINFY"   # re-used symbol after rename


def test_point_in_time_universe_includes_later_delisted_names():
    tables = _tables()
    gone = tables[date(2022, 7, 27)].copy()
    gone = pd.concat([gone, gone.iloc[[0]].assign(symbol="SINTEX", isin="INE429C01035")], ignore_index=True)
    tables[date(2022, 7, 27)] = gone
    delisted = parse_nse_delisted(fx("nse_delisted_trimmed.xlsx"))
    universe = PointInTimeNseUniverse(build_nse_panel(tables), delisted)
    assert "SINTEX" in universe.members(date(2022, 7, 27))
    assert "SINTEX" not in universe.survivors()
    assert universe.later_gone(date(2022, 7, 27)) == ["SINTEX"]
    departure = universe.departure("SINTEX")
    assert departure["official_delisting"]["reason"] == "Voluntary Delisting" and not departure["still_trading"]
    summary = universe.summary()
    assert summary["no_longer_trading"] == 1 and summary["officially_delisted"] == 1
    with pytest.raises(DataUnavailableError):
        universe.members(date(2022, 7, 29))


def test_split_adjustment_only_when_the_price_confirms_it():
    panel = build_nse_panel(_tables())
    good = CorporateAction("TATASTEEL", date(2022, 7, 28), SPLIT, 10.0, "bse:split")
    wrong = CorporateAction("RELIANCE", date(2022, 7, 28), SPLIT, 2.0, "bse:bonus")   # no jump that day
    result = adjustment_factors(panel.close, panel.fields["open"], [good, wrong])
    adjusted = panel.close * result.factor
    assert adjusted.at[pd.Timestamp("2022-07-27"), "TATASTEEL"] == pytest.approx(95.94)
    assert adjusted.at[pd.Timestamp("2022-07-28"), "TATASTEEL"] == 100.35
    assert [a["symbol"] for a in result.applied] == ["TATASTEEL"]
    assert result.rejected[0]["symbol"] == "RELIANCE"
    assert unexplained_jumps(adjusted) == []
    assert [j["symbol"] for j in unexplained_jumps(panel.close)] == ["TATASTEEL"]


def test_dividend_adjustment_multiplies_earlier_prices():
    panel = build_nse_panel(_tables())
    div = CorporateAction("INFY", date(2022, 7, 28), DIVIDEND, 14.71, "bse:dividend")
    silly = CorporateAction("RELIANCE", date(2022, 7, 28), DIVIDEND, 5000.0, "bse:dividend")
    result = adjustment_factors(panel.close, panel.fields["open"], [div, silly])
    assert result.factor.at[pd.Timestamp("2022-07-27"), "INFY"] == pytest.approx(1 - 14.71 / 1471.05)
    assert result.factor.at[pd.Timestamp("2022-07-28"), "INFY"] == 1.0
    assert result.rejected[0]["reason"].startswith("implausible")
    no_div = adjustment_factors(panel.close, panel.fields["open"], [div], include_dividends=False)
    assert (no_div.factor == 1.0).all().all()


# --------------------------------------------------------------------------- BSE


@pytest.mark.parametrize(("purpose", "kind", "ratio", "amount"), [
    ("Stock  Split From Rs.10/- to Rs.1/-", SPLIT, 10.0, None),
    ("Stock  Split From Rs.5/- to Rs.2/-", SPLIT, 2.5, None),
    ("Bonus issue 1:1", BONUS, 2.0, None),
    ("Bonus issue 1:2", BONUS, 1.5, None),
    ("Bonus issue 14:48", BONUS, 62 / 48, None),
    ("Consolidation of Shares From Rs.1/- to Rs.10/-", CONSOLIDATION, 0.1, None),
    ("Final Dividend - Rs. - 40.0000", DIVIDEND, None, 40.0),
    ("Interim Dividend - Rs. - 1.0000", DIVIDEND, None, 1.0),
    ("Special Dividend", DIVIDEND, None, None),
    ("Right Issue of Equity Shares ", RIGHTS, None, None),
    ("Buy Back of Shares ", BUYBACK, None, None),
    ("Scheme of Arrangement", MERGER, None, None),
    ("Amalgamation", MERGER, None, None),
    ("Spin Off ", DEMERGER, None, None),
    ("Resolution Plan -Suspension ", RESOLUTION_PLAN, None, None),
    ("Income Distribution (InvIT) ", DISTRIBUTION, None, None),
    ("InvIT - Return of Capital ", DISTRIBUTION, None, None),
])
def test_bse_purpose_parsing(purpose, kind, ratio, amount):
    got_kind, got_ratio, got_amount = parse_purpose(purpose)
    assert got_kind == kind
    assert got_ratio == (pytest.approx(ratio) if ratio is not None else None)
    assert got_amount == amount


def test_bse_sample_parses_and_maps_to_nse_by_isin_then_symbol():
    actions = parse_bse_corporate_actions(fx("bse_corporate_actions_sample.json"))
    assert len(actions) == 12
    reliance = next(a for a in actions if a.bse_symbol == "RELIANCE")
    assert reliance.kind == BONUS and reliance.ratio == 2.0 and reliance.ex_date == date(2024, 10, 28)
    scrips = [BseScrip("500325", "RELIANCE", "INE002A01018", "Active", "Reliance"),
              BseScrip("500470", "TATASTEEL", "INE081A01020", "Active", "Tata Steel")]
    nse_isins = {"RELIANCE": {"INE002A01018"}, "TATASTEEL": {"INE081A01012", "INE081A01020"},
                 "INFY": {"INE009A01021"}, "GEOJITFSL": set()}
    mapped = map_to_nse(actions, scrips, nse_isins)
    kinds = {(a.symbol, a.kind): a.value for a in mapped.actions}
    assert kinds[("RELIANCE", SPLIT)] == 2.0 and kinds[("TATASTEEL", SPLIT)] == 10.0
    assert kinds[("INFY", DIVIDEND)] == 21.0                      # mapped by identical symbol (no scrip row)
    assert any(i["nse_symbol"] == "GEOJITFSL" and i["kind"] == RIGHTS for i in mapped.informational)
    assert {u["bse_symbol"] for u in mapped.unmapped} >= {"NWIL", "ACCELYA", "NBCC"}


def test_bse_html_page_is_a_denial_and_bad_payloads_are_schema_errors():
    with pytest.raises(AccessDeniedError):
        parse_bse_corporate_actions(b"\r\n<!DOCTYPE html><html>Access Denied</html>")
    with pytest.raises(SchemaError):
        parse_bse_corporate_actions(b'{"not": "a list"}')
    with pytest.raises(SchemaError):
        parse_bse_scrips(b'[{"no": "code"}]')
    rows = [{"scrip_code": 1, "Purpose": "x", "exdate": "bad"}] * 10
    with pytest.raises(SchemaError, match="malformed"):
        parse_bse_corporate_actions(json.dumps(rows).encode())


def test_bse_feed_caches_years_and_blocks_after_denial(tmp_path):
    scrips = json.dumps([{"SCRIP_CD": "500325", "scrip_id": "RELIANCE", "ISIN_NUMBER": "INE002A01018",
                          "Status": "Active", "Scrip_Name": "Reliance"}]).encode()
    session = FakeSession({"DefaultData": FakeResponse(200, fx("bse_corporate_actions_sample.json")),
                           "ListofScripData": FakeResponse(200, scrips)})
    feed = BseCorporateActionFeed(tmp_path, lambda: fake_http(session), clock=fixed_now(NOW))
    status = feed.refresh([2026])
    assert status["2026"]["rows"] == 12 and status["scrips_active"]["rows"] == 1
    assert len(feed.actions([2026])) == 12 and feed.scrips()[0].isin == "INE002A01018"
    calls = len(session.calls)
    assert feed.refresh([2026])["2026"] == "cached" and len(session.calls) == calls
    # A closed year fetched while still open is refetched once after it closes; a closed full year with
    # implausibly few rows is rejected and the cached copy kept.
    later = BseCorporateActionFeed(tmp_path, lambda: fake_http(session), clock=fixed_now(utc(2027, 3, 1)))
    status = later.refresh([2026], include_scrips=False)
    assert "only 12" in status["error"]
    assert later.missing_years([2025, 2026]) == [2025]
    denied = FakeSession({"DefaultData": FakeResponse(200, b"<html>Access Denied</html>")})
    blocked = BseCorporateActionFeed(tmp_path / "b", lambda: fake_http(denied), clock=fixed_now(NOW))
    assert "AccessDenied" in blocked.refresh([2026])["error"]
    assert blocked._client().blocked


# --------------------------------------------------------------------------- Nifty TRI


def test_index_snapshot_parsing_and_date_check():
    frame = parse_index_snapshot(fx("ind_close_all_05112026.csv").decode(), date(2026, 11, 5))
    assert set(frame.index) == {"NIFTY 50", "NIFTY 200", "NIFTY200 MOMENTUM 30"}
    assert frame.at["NIFTY 50", "close"] == 24536.6 and frame.at["NIFTY 50", "div_yield"] == 1.42
    with pytest.raises(DataUnavailableError):
        parse_index_snapshot(fx("ind_close_all_05112026.csv").decode(), date(2026, 11, 4))
    with pytest.raises(SchemaError):
        parse_index_snapshot("a,b\n1,2\n", date(2026, 11, 5))


def test_tri_estimate_accrues_the_published_yield():
    index = pd.DatetimeIndex(["2026-01-01", "2026-01-02", "2026-01-05"])
    close = pd.Series([100.0, 100.0, 101.0], index=index)
    dy = pd.Series([3.65, 3.65, 3.65], index=index)
    tri = estimate_total_return_index(close, dy)
    assert tri.iloc[0] == 100.0
    assert tri.iloc[1] == pytest.approx(100.0 * (1 + 0.0365 / 365))
    assert tri.iloc[2] == pytest.approx(tri.iloc[1] * (101.0 + 100.0 * 0.0365 * 3 / 365) / 100.0)
    with pytest.raises(DataUnavailableError):
        estimate_total_return_index(pd.Series(dtype=float), pd.Series(dtype=float))


def test_official_tri_parsing_and_login_detection():
    payload = {"d": json.dumps([{"Index Name": "Nifty 50", "Date": "02 Jan 2024", "TotalReturnsIndex": "31,000.50"},
                                {"Index Name": "Nifty 50", "Date": "01 Jan 2024", "TotalReturnsIndex": "30900"}])}
    series = parse_official_tri(json.dumps(payload).encode())
    assert list(series.values) == [30900.0, 31000.5]
    with pytest.raises(AccessDeniedError, match="login"):
        parse_official_tri(b" <!DOCTYPE html><html><title>NIFTY Indices</title>")
    with pytest.raises(AccessDeniedError):
        parse_official_tri(b'{"Message": "There was an error processing the request."}')
    session = FakeSession({"getTotalReturnIndexString": FakeResponse(200, json.dumps(payload).encode())})
    http = fake_http(session)
    got, urls = fetch_official_tri(http, "NIFTY 50", date(2023, 1, 1), date(2024, 6, 30))
    assert len(urls) == 2 and session.calls[0]["method"] == "POST" and "01-Jan-2023" in session.calls[0]["data"]
    assert len(got) == 2


def test_tri_source_falls_back_to_labelled_estimate_when_login_required():
    session = FakeSession({
        "getTotalReturnIndexString": FakeResponse(200, b"<!DOCTYPE html><html>Sitefinity Login</html>"),
        "ind_close_all_04112026": FakeResponse(200, fx("ind_close_all_04112026.csv")),
        "ind_close_all_05112026": FakeResponse(200, fx("ind_close_all_05112026.csv")),
        "ind_close_all_06112026": FakeResponse(200, fx("ind_close_all_06112026.csv")),
    })
    official = fake_http(session)
    snapshots = NseIndexSnapshotArchive(fake_http(session), now_fn=fixed_now(NOW))
    series, provenance = TotalReturnIndexSource(snapshots, official).get("NIFTY 50", date(2026, 11, 4),
                                                                          date(2026, 11, 6))
    assert provenance["basis"] == BASIS_ESTIMATED_TRI and "login" in provenance["attempts"][0]["error"]
    assert official.blocked and len(series) == 3 and series.iloc[0] == pytest.approx(
        parse_index_snapshot(fx("ind_close_all_04112026.csv").decode(), date(2026, 11, 4)).at["NIFTY 50", "close"])
    good = {"d": json.dumps([{"Date": "04 Nov 2026", "TotalReturnsIndex": "1"}])}
    ok = FakeSession({"getTotalReturnIndexString": FakeResponse(200, json.dumps(good).encode())})
    _, prov = TotalReturnIndexSource(snapshots, fake_http(ok)).get("NIFTY 50", date(2026, 11, 4), date(2026, 11, 6))
    assert prov["basis"] == BASIS_OFFICIAL_TRI


# --------------------------------------------------------------------------- S&P 500


HIST = "date,tickers\n" + "\n".join([
    '2020-01-02,"' + ",".join(["OLD", "GONE", *[f"T{i}" for i in range(460)]]) + '"',
    '2021-03-01,"' + ",".join(["NEW", "GONE", *[f"T{i}" for i in range(460)]]) + '"',
    '2022-05-02,"' + ",".join(["NEW", "ADD", *[f"T{i}" for i in range(460)]]) + '"',
]) + "\n"


def _current(extra: str = "") -> str:
    rows = ["Symbol,Security,GICS Sector,GICS Sub-Industry,Headquarters Location,Date added,CIK,Founded",
            "NEW,New Co,X,Y,Z,2020-01-02,123,1990", "ADD,Add Co,X,Y,Z,2022-05-02,456,2000"]
    rows += [f"T{i},T,X,Y,Z,2010-01-01,{i},1" for i in range(460)]
    return "\n".join(rows) + "\n" + extra


def test_sp500_parsing_membership_and_rename_inference():
    membership = Sp500Membership(parse_sp500_history(HIST, min_rows=1), parse_sp500_current(_current()), {})
    assert "OLD" in membership.members_on(date(2021, 2, 26)) and "NEW" in membership.members_on(date(2021, 3, 1))
    assert "GONE" in membership.members_on(date(2022, 5, 1)) and "GONE" not in membership.members_on(date(2026, 1, 1))
    with pytest.raises(ValueError):
        membership.members_on(date(2019, 12, 31))
    renames = membership.infer_renames()
    assert [(r.old, r.new, r.effective) for r in renames] == [("OLD", "NEW", date(2021, 3, 1))]
    spans = {s["ticker"]: s for s in membership.intervals()}
    assert spans["GONE"]["end"] == date(2022, 5, 2) and spans["ADD"]["end"] is None
    changes = membership_changes(membership, date(2021, 1, 1), date(2022, 12, 31))
    assert changes[-1] == {"date": "2022-05-02", "added": ["ADD"], "removed": ["GONE"]}
    assert membership.tickers_between(date(2021, 1, 1), date(2022, 12, 31)) >= {"OLD", "NEW", "GONE", "ADD"}
    assert split_ticker("TMC-200006") == ("TMC", date(2000, 6, 1)) and yahoo_symbol("BRK.B") == "BRK-B"
    assert yahoo_symbol("TMC-200006") is None


def test_sp500_schema_validation():
    with pytest.raises(SchemaError, match="header"):
        parse_sp500_history("day,members\n2020-01-01,A\n")
    with pytest.raises(SchemaError, match="members"):
        parse_sp500_history('date,tickers\n2020-01-02,"A,B"\n')
    back = HIST.splitlines()
    with pytest.raises(SchemaError, match="ascending"):
        parse_sp500_history("\n".join([back[0], back[2], back[1]]) + "\n")
    with pytest.raises(SchemaError):
        parse_sp500_current("Symbol,Security\nA,B\n")


def test_vendored_sp500_snapshot_is_verified_and_realistic():
    membership = Sp500Membership.vendored()
    assert membership.provenance["origin"] == "vendored"
    assert membership.first_date == date(1996, 1, 2) and membership.last_date >= date(2026, 8, 18)
    assert 495 <= len(membership.members_on(date(2024, 1, 2))) <= 510
    renames = {(r.old, r.new): r for r in membership.infer_renames()}
    assert renames[("FB", "META")].effective == date(2022, 6, 9) and renames[("FB", "META")].strong
    assert ("ANTM", "ELV") in renames


def test_sp500_refresh_validates_and_load_prefers_newer_copy(tmp_path):
    import lzma
    from importlib import resources

    vendored = Sp500Membership.vendored()
    rows = [f"{d.isoformat()},\"{','.join(sorted(m))}\"" for d, m in vendored.rows]
    newer = "date,tickers\n" + "\n".join([*rows, f"2026-11-02,\"{','.join(sorted(vendored.rows[-1][1]))}\""]) + "\n"
    current = lzma.decompress(resources.files("trading_system.data").joinpath(
        "resources", "sp500_current_constituents.csv.xz").read_bytes())
    session = FakeSession({"Changes": FakeResponse(200, newer.encode()), "sp500.csv": FakeResponse(200, current)})
    status = refresh_sp500(fake_http(session), tmp_path, clock=fixed_now(NOW))
    assert status["refreshed"] and status["last_date"] == "2026-11-02"
    assert Sp500Membership.load(tmp_path).provenance["origin"] == "refreshed"
    assert refresh_sp500(fake_http(session), tmp_path, clock=fixed_now(NOW))["reason"] == "cache fresh"
    older = "date,tickers\n" + "\n".join(rows[:-5]) + "\n"
    stale = FakeSession({"Changes": FakeResponse(200, older.encode()), "sp500.csv": FakeResponse(200, current)})
    status = refresh_sp500(fake_http(stale), tmp_path / "x", force=True, clock=fixed_now(NOW))
    assert not status["refreshed"] and "before vendored" in status["error"]
    assert Sp500Membership.load(tmp_path / "x").provenance["origin"] == "vendored"


# --------------------------------------------------------------------------- SEC EDGAR


def test_sec_contact_is_required_and_rate_is_below_ten_per_second():
    with pytest.raises(SecConfigError):
        sec_contact(environ={})
    with pytest.raises(SecConfigError):
        sec_contact("no email here")
    contact = sec_contact(environ={"TS_SEC_CONTACT": "Jane Doe jane@example.com"})
    http = sec_http(contact)
    assert contact in http.user_agent and http.min_interval >= 1 / 10
    assert 403 in http.retry.deny_statuses and 429 in http.retry.deny_statuses


def test_point_in_time_join_uses_filing_date_not_period_end():
    facts = json.loads(fx("sec_companyfacts_aapl_trimmed.json"))
    assets = facts_for(facts, ("Assets",))
    # FY2023 ended 2023-09-30 but was filed 2023-11-03: on 2023-10-31 only FY2022 is known.
    before = pit_annual(assets, date(2023, 10, 31), duration=False)
    after = pit_annual(assets, date(2023, 11, 3), duration=False)
    assert before is not None and before.end == date(2022, 9, 24)
    assert after is not None and after.end == date(2023, 9, 30) and after.filed == date(2023, 11, 3)
    assert pit_annual(assets, date(2030, 1, 1), duration=False) is None    # too stale


def test_fundamental_factors_are_point_in_time_with_provenance():
    facts = json.loads(fx("sec_companyfacts_aapl_trimmed.json"))
    factors = fundamental_factors(facts, date(2023, 11, 15), price=180.0)
    assert factors["entity"] == "Apple Inc."
    assert factors["gross_profitability"] == pytest.approx(169148e6 / 352583e6, rel=1e-6)
    assert factors["roe"] == pytest.approx(96995e6 / ((62146e6 + 50672e6) / 2), rel=1e-6)
    assert factors["book_to_market"] == pytest.approx(62146e6 / (180.0 * factors["shares_outstanding"]))
    assert all(v["filed"] <= "2023-11-15" for v in factors["inputs"].values())
    early = fundamental_factors(facts, date(2023, 10, 31))
    assert early["inputs"]["assets"]["end"] == "2022-09-24" and early["book_to_market"] is None
    empty = fundamental_factors({"facts": {}}, date(2023, 11, 15))
    assert empty["gross_profitability"] is None and empty["roe"] is None


def test_form_index_parsing_keeps_delisting_forms():
    filings = parse_form_index(fx("sec_form_2024q1_trimmed.idx").decode("latin-1"))
    assert filings and {f.form for f in filings} <= {"25-NSE", "25"}
    assert all(f.url.startswith("https://www.sec.gov/Archives/edgar/data/") for f in filings)
    with pytest.raises(SchemaError):
        parse_form_index("garbage\nno header\n")
    assert quarters_between(date(2024, 11, 1), date(2025, 2, 1)) == [(2024, 4), (2025, 1)]


def test_sec_client_caches_documents_and_closed_quarters():
    index_gz = gzip.compress(fx("sec_form_2024q1_trimmed.idx"))
    tickers = json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}).encode()
    session = FakeSession({"form.gz": FakeResponse(200, index_gz), "company_tickers": FakeResponse(200, tickers),
                           "companyfacts": FakeResponse(200, fx("sec_companyfacts_aapl_trimmed.json")),
                           "submissions": FakeResponse(200, b'{"filings": {}}')})
    clock = {"now": NOW}
    client = SecEdgarClient(http=fake_http(session, user_agent="t t@example.com"), clock=lambda: clock["now"])
    assert client.company_tickers() == {"AAPL": 320193}
    assert client.company_facts(320193)["entityName"] == "Apple Inc."
    assert client.submissions(320193) == {"filings": {}}
    assert client.form_index(2024, 1)
    calls = len(session.calls)
    clock["now"] = NOW + timedelta(days=400)
    client.form_index(2024, 1)                                   # closed quarter: cached forever
    assert len(session.calls) == calls
    client.company_tickers()                                     # stale: refetched
    assert len(session.calls) == calls + 1
    denied = SecEdgarClient(http=fake_http(FakeSession({"companyfacts": FakeResponse(403, b"")})))
    with pytest.raises(AccessDeniedError):
        denied.company_facts(1)


def test_sec_quarter_cached_before_it_closed_is_refetched_once_after():
    first = "\n".join(fx("sec_form_2024q1_trimmed.idx").decode("latin-1").splitlines()[:12]) + "\n"
    full = fx("sec_form_2024q1_trimmed.idx")
    session = FakeSession({"form.gz": [FakeResponse(200, gzip.compress(first.encode("latin-1"))),
                                       FakeResponse(200, gzip.compress(full))]})
    clock = {"now": utc(2026, 12, 21)}
    http = fake_http(session, clock=lambda: clock["now"])
    client = SecEdgarClient(http=http, clock=lambda: clock["now"])
    early = client.form_index(2026, 4)
    clock["now"] = utc(2027, 1, 12)              # quarter closed (+7 days grace): one refetch
    late = client.form_index(2026, 4)
    assert len(late) > len(early) and len(session.calls) == 2
    clock["now"] = utc(2027, 6, 1)               # now final: no further requests
    client.form_index(2026, 4)
    assert len(session.calls) == 2


def test_xlsx_guards_against_huge_columns_and_late_doctype():
    import io
    import zipfile

    def workbook(sheet_xml: str) -> bytes:
        good = build_xlsx({"S": [["a"]]})
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(good)) as src, zipfile.ZipFile(buf, "w") as dst:
            for item in src.infolist():
                data = sheet_xml.encode() if item.filename == "xl/worksheets/sheet1.xml" else src.read(item)
                dst.writestr(item.filename, data)
        return buf.getvalue()

    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    wide = f'<worksheet xmlns="{main}"><sheetData><row r="1"><c r="ZZZZZZZ1"><v>1</v></c></row></sheetData></worksheet>'
    with pytest.raises(SchemaError, match="beyond column"):
        read_xlsx(workbook(wide))
    late = "<?xml version='1.0'?><!--" + "x" * 5000 + '--><!DOCTYPE w [<!ENTITY e "boom">]><worksheet/>'
    with pytest.raises(SchemaError, match="DOCTYPE"):
        read_xlsx(workbook(late))


def test_snapshot_archive_does_not_rerequest_known_missing_sessions():
    session = FakeSession()
    archive = NseIndexSnapshotArchive(fake_http(session), now_fn=fixed_now(NOW))
    archive.history(["NIFTY 50", "NIFTY 200"], date(2026, 11, 2), date(2026, 11, 3))
    calls = len(session.calls)
    assert calls == 4                             # 2 sessions x 2 mirrors, once for both indices
    archive.history(["NIFTY 50"], date(2026, 11, 2), date(2026, 11, 3))
    assert len(session.calls) == calls
    assert set(archive.confirmed_missing) == {date(2026, 11, 2), date(2026, 11, 3)}   # every mirror said 404
    throttled = NseIndexSnapshotArchive(fake_http(FakeSession({"ind_close_all": FakeResponse(
        200, b"<html>Please try again later</html>")})), now_fn=fixed_now(NOW))
    with pytest.raises(AccessDeniedError):
        throttled.history(["NIFTY 50"], date(2026, 11, 2), date(2026, 11, 3))
    assert throttled.http.blocked and not throttled.confirmed_missing


def test_frames_are_documented_as_not_point_in_time_and_rate_is_eight_per_second():
    import trading_system.data.sec_edgar as sec

    assert "not point-in-time" in (sec.SecEdgarClient.frames.__doc__ or "")
    assert math.isclose(1 / sec.sec_http("a a@b.co").min_interval, 8.0)
    assert NOW.tzinfo is UTC and Market.IN.value == "IN"
