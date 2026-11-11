"""Calendar auto-sync: official lists, provenance, validation, rollover, bhavcopy ground truth, jobs.

All offline: HTTP goes through ``FakeSession``; state lives in ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from data_testkit import FakeResponse, FakeSession, fake_http

from trading_system.core.models import Market
from trading_system.data.calendar_sync import (
    CalendarStore,
    CalendarValidationError,
    coverage_alerts,
    load_calendars,
    parse_nse_holiday_rows,
    parse_nyse_hours_calendar,
    parse_session_window,
    run_calendar_sync,
    sync_due,
    sync_nse_holidays,
    sync_nyse_calendar,
    verify_nse_sessions,
)
from trading_system.data.calendars import ET, IST, NSECalendar
from trading_system.data.errors import CalendarCoverageError
from trading_system.data.http import RetryPolicy
from trading_system.data.store import MemoryDocumentCache

DENY = RetryPolicy(max_attempts=2, deny_statuses=frozenset({401, 403, 429}))

H2027 = {
    date(2027, 1, 1): "New Year (hypothetical)", date(2027, 1, 26): "Republic Day", date(2027, 3, 22): "Holi",
    date(2027, 3, 26): "Good Friday", date(2027, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2027, 5, 1): "Maharashtra Day", date(2027, 8, 16): "Parsi New Year", date(2027, 10, 1): "Dussehra",
    date(2027, 10, 29): "Diwali Laxmi Pujan", date(2027, 11, 1): "Diwali Balipratipada",
    date(2027, 12, 24): "Christmas Eve (hypothetical)",
}


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)  # type: ignore[misc]


def et(*args: int) -> datetime:
    return datetime(*args, tzinfo=ET)  # type: ignore[misc]


def bundled_2026() -> dict[date, str]:
    return {d: n for d, n in NSECalendar.bundled().holidays.items() if d.year == 2026}


def nse_payload(holidays: dict[date, str], **row_overrides: Any) -> bytes:
    rows = [{"tradingDate": d.strftime("%d-%b-%Y"), "weekDay": d.strftime("%A"), "description": name,
             "morning_session": None, "evening_session": None, "Sr_no": i + 1}
            for i, (d, name) in enumerate(sorted(holidays.items()))]
    for row in rows:
        row.update(row_overrides.get(row["tradingDate"], {}))
    return json.dumps({"CM": rows, "FO": rows}).encode()


def nse_session(*responses: FakeResponse) -> FakeSession:
    return FakeSession({"holiday-master": list(responses)})


def snapshot_bytes(state_dir: Any, name: str = "nse") -> bytes:
    return (state_dir / "calendars" / f"{name}.json").read_bytes()


# --------------------------------------------------------------------------- (a) year rollover


def test_year_rollover_alerts_then_official_list_extends_coverage(tmp_path):
    now = ist(2026, 12, 1, 9)
    before = load_calendars(tmp_path)
    with pytest.raises(CalendarCoverageError):
        before[Market.IN].is_session(date(2027, 1, 4))
    assert not [a for a in coverage_alerts(before, ist(2026, 11, 30, 9)) if a.market == "IN"]
    warn = [a for a in coverage_alerts(before, now) if a.market == "IN"]
    assert [(a.level, a.title) for a in warn] == [("WARNING", "NSE 2027 holiday list not yet available")]
    assert [a.level for a in coverage_alerts(before, ist(2026, 12, 28, 9)) if a.market == "IN"] == ["ERROR"]
    assert [a.level for a in coverage_alerts(before, ist(2027, 1, 4, 9)) if a.market == "IN"] == ["CRITICAL"]

    payload = nse_payload(H2027)
    session = nse_session(FakeResponse(200, payload))
    report = sync_nse_holidays(tmp_path, fake_http(session, retry=DENY), now=now)

    assert report.status == "updated"
    assert session.urls() == ["https://www.nseindia.com/", "https://www.nseindia.com/api/holiday-master?type=trading"]
    assert [(a.level, a.title) for a in report.alerts] == [("INFO", "NSE 2027 holiday list synced")]
    nse = load_calendars(tmp_path)[Market.IN]
    assert not nse.is_session(date(2027, 1, 1))
    assert nse.is_session(date(2027, 1, 4))
    assert not nse.is_session(date(2027, 1, 26))
    assert nse.next_session(date(2026, 12, 31)) == date(2027, 1, 4)
    assert nse.is_session(date(2026, 12, 1)) and not nse.is_session(date(2026, 12, 25))  # 2026 kept
    with pytest.raises(CalendarCoverageError):
        nse.is_session(date(2028, 1, 3))  # still fail closed for unknown years
    calendars = load_calendars(tmp_path)
    assert not [a for a in coverage_alerts(calendars, now) if a.market == "IN"]

    envelope = json.loads(snapshot_bytes(tmp_path))
    entry = envelope["content"]["years"]["2027"]
    assert entry["payload_sha256"] == hashlib.sha256(payload).hexdigest()
    assert entry["source"].endswith("holiday-master?type=trading")
    assert entry["fetched_at"].endswith("+00:00") and entry["parser_version"]
    assert envelope["content"]["last_fetch"]["years"] == [2027]
    assert envelope["content_sha256"]
    assert len(list((tmp_path / "calendars" / "history").glob("nse-*.json"))) == 1
    raw = list((tmp_path / "calendars" / "raw").glob("nse-holiday-master-*.json"))
    assert len(raw) == 1 and raw[0].read_bytes() == payload

    again = sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, payload))), now=now)
    assert again.status == "unchanged" and not again.alerts


def test_rollover_sync_cadence_is_daily_in_december_while_next_year_missing(tmp_path):
    calendars = load_calendars(tmp_path)
    state = {"nse": {"last_attempt": ist(2026, 11, 30, 9).isoformat(), "last_status": "unchanged"},
             "nyse": {"last_attempt": ist(2026, 11, 30, 9).isoformat(), "last_status": "unchanged"}}
    assert sync_due("nse", state, calendars, ist(2026, 12, 1, 9))[0]  # daily: 2027 missing
    assert not sync_due("nse", state, calendars, ist(2026, 11, 30, 20))[0]
    november =  {"nse": {"last_attempt": ist(2026, 11, 1, 9).isoformat(), "last_status": "unchanged"}}
    assert not sync_due("nse", november, calendars, ist(2026, 11, 5, 9))[0]   # weekly outside the window
    assert sync_due("nse", november, calendars, ist(2026, 11, 8, 9))[0]
    refused = {"nse": {"last_attempt": ist(2026, 12, 1, 9).isoformat(), "last_status": "refused"}}
    assert not sync_due("nse", refused, calendars, ist(2026, 12, 2, 10))[0]   # back off after a refusal
    assert sync_due("nse", refused, calendars, ist(2026, 12, 4, 10))[0]
    assert sync_due("nse", {}, calendars, ist(2026, 6, 1))[0]


# --------------------------------------------------------------------------- (b) mid-year new holiday


def test_new_holiday_published_mid_year_closes_the_date(tmp_path):
    now = ist(2026, 11, 7, 12)
    assert load_calendars(tmp_path)[Market.IN].is_session(date(2026, 12, 15))
    holidays = {**bundled_2026(), date(2026, 12, 15): "Special holiday (State elections)"}
    report = sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(holidays)))), now=now)
    assert report.status == "updated"
    assert [(a.level, a.title) for a in report.alerts] == [("WARNING", "NSE 2026 holiday list changed")]
    assert report.alerts[0].details["added"] == ["2026-12-15"]
    nse = load_calendars(tmp_path)[Market.IN]
    assert not nse.is_session(date(2026, 12, 15))
    assert nse.holiday_name(date(2026, 12, 15)) == "Special holiday (State elections)"
    assert nse.is_session(date(2026, 11, 8))  # bundled Muhurat special session preserved


def test_special_session_from_payload_is_recorded(tmp_path):
    overrides = {"08-Nov-2026": {"evening_session": "6:00 PM - 7:15 PM"}}
    payload = nse_payload(bundled_2026(), **overrides)
    report = sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, payload))), now=ist(2026, 11, 7))
    assert report.status == "updated"
    hours = load_calendars(tmp_path)[Market.IN].session_hours(date(2026, 11, 8))
    assert hours is not None and (hours.open, hours.close, hours.kind) == (time(18, 0), time(19, 15), "special")
    assert parse_session_window("18:15-19:15") == (time(18, 15), time(19, 15))
    assert parse_session_window("19:15 - 18:15") is None
    unparsed = parse_nse_holiday_rows(json.loads(nse_payload(bundled_2026(),
                                                             **{"08-Nov-2026": {"evening_session": "TBA"}})))
    assert unparsed.unparsed_sessions == {date(2026, 11, 8): "TBA"} and not unparsed.special_sessions


# --------------------------------------------------------------------------- (c) invalid payloads


def _with(base: dict[date, str], **changes: Any) -> dict[date, str]:
    out = dict(base)
    out.update(changes.get("add", {}))
    for d in changes.get("drop", []):
        out.pop(d)
    return out


INVALID = {
    "not_json": b"<html><body>Access</body></html>",
    "no_cm_rows": json.dumps({"FO": []}).encode(),
    "not_an_object": json.dumps([1, 2, 3]).encode(),
    "bad_date": json.dumps({"CM": [{"tradingDate": "31-Feb-2027", "description": "x"}]}).encode(),
    "too_few": nse_payload(dict(list(H2027.items())[:3])),
    "implausible_year": nse_payload({d.replace(year=2031): n for d, n in H2027.items()
                                     if d.replace(year=2031).weekday() < 5}),
    "weekday_mismatch": nse_payload(H2027, **{"26-Jan-2027": {"weekDay": "Monday"}}),
    "duplicate": json.dumps({"CM": json.loads(nse_payload(H2027))["CM"]
                             + json.loads(nse_payload({date(2027, 1, 26): "Republic Day"}))["CM"]}).encode(),
    "changes_verified_past_session": nse_payload(_with(bundled_2026(), add={date(2026, 6, 15): "Retroactive"})),
    "removes_verified_past_holiday": nse_payload(_with(bundled_2026(), drop=[date(2026, 1, 26)])),
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_invalid_payload_rejected_and_previous_snapshot_kept(tmp_path, case):
    now = ist(2026, 12, 1, 9)
    assert sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(H2027)))),
                             now=now).status == "updated"
    good = snapshot_bytes(tmp_path)
    report = sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, INVALID[case]))), now=now)
    assert report.status == "rejected"
    assert [(a.level, a.title) for a in report.alerts] == [("ERROR", "NSE holiday list rejected")]
    assert snapshot_bytes(tmp_path) == good
    nse = load_calendars(tmp_path)[Market.IN]
    assert not nse.is_session(date(2027, 1, 26)) and nse.is_session(date(2026, 6, 15))
    assert list((tmp_path / "calendars" / "raw").glob("nse-holiday-master-rejected-*"))


def test_corrupt_snapshot_falls_back_to_history_then_bundled(tmp_path):
    now = ist(2026, 12, 1, 9)
    sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(H2027)))), now=now)
    path = tmp_path / "calendars" / "nse.json"
    envelope = json.loads(path.read_text())
    envelope["content"]["years"]["2027"]["holidays"]["2027-01-04"] = "tampered"
    path.write_text(json.dumps(envelope))
    nse = load_calendars(tmp_path)[Market.IN]
    assert nse.is_session(date(2027, 1, 4)) and not nse.is_session(date(2027, 1, 26))  # history copy used
    for file in (tmp_path / "calendars" / "history").glob("*.json"):
        file.write_text("{broken")
    with pytest.raises(CalendarCoverageError):
        load_calendars(tmp_path)[Market.IN].is_session(date(2027, 1, 4))


def test_history_is_pruned(tmp_path):
    store = CalendarStore(tmp_path, keep=3)
    for i in range(6):
        store.save("nse", {"years": {}, "n": i}, now=ist(2026, 12, 1, 9) + timedelta(minutes=i))
    assert len(list((tmp_path / "calendars" / "history").glob("nse-*.json"))) == 3
    assert store.load("nse")["n"] == 5


# --------------------------------------------------------------------------- (d) access refused


@pytest.mark.parametrize("status", [401, 403, 429])
def test_access_refused_alerts_and_keeps_last_good(tmp_path, status):
    now = ist(2026, 12, 1, 9)
    sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(H2027)))), now=now)
    good = snapshot_bytes(tmp_path)
    session = nse_session(FakeResponse(status))
    http = fake_http(session, retry=DENY)
    report = sync_nse_holidays(tmp_path, http, now=now + timedelta(days=7))
    assert report.status == "refused"
    assert [(a.level, a.title) for a in report.alerts] == [("WARNING", "NSE holiday list: source refused")]
    assert "no bypass" in report.alerts[0].body
    assert http.blocked and sum("holiday-master" in u for u in session.urls()) == 1
    assert snapshot_bytes(tmp_path) == good
    assert not load_calendars(tmp_path)[Market.IN].is_session(date(2027, 1, 26))


def test_refused_homepage_also_stops(tmp_path):
    session = FakeSession({"holiday-master": FakeResponse(200, nse_payload(H2027)),
                           "www.nseindia.com/": FakeResponse(403)})
    report = sync_nse_holidays(tmp_path, fake_http(session, retry=DENY), now=ist(2026, 12, 1, 9))
    assert report.status == "refused" and session.urls() == ["https://www.nseindia.com/"]
    assert not (tmp_path / "calendars" / "nse.json").exists()


# --------------------------------------------------------------------------- (e) bhavcopy verification

BHAV_HEADER = ("SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, "
               "AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER")


def bhav(d: date) -> bytes:
    return (f"{BHAV_HEADER}\nINFY, EQ, {d:%d-%b-%Y}, 1,1,1,1,1,1,1,10,1.0,1,1,1\n"
            f"TCS, EQ, {d:%d-%b-%Y}, 2,2,2,2,2,2,2,10,1.0,1,1,1\n").encode()


def archive(truth: set[date], *, missing: set[date] | None = None, moved: dict[date, date] | None = None) -> Any:
    """Fake archive: own file for sessions, previous session's file on other days (the real quirk)."""
    missing = missing or set()
    moved = moved or {}

    def respond(url: str, params: Any) -> FakeResponse:
        found = re.search(r"sec_bhavdata_full_(\d{8})\.csv", url)
        assert found
        day = datetime.strptime(found[1], "%d%m%Y").date()
        if day in missing:
            return FakeResponse(404, b"not found")
        if day in moved:
            return FakeResponse(200, bhav(moved[day]))
        if day in truth:
            return FakeResponse(200, bhav(day))
        earlier = [d for d in truth if d < day]
        return FakeResponse(200, bhav(max(earlier))) if earlier else FakeResponse(404)

    return respond


def test_bhavcopy_verification_finds_special_session_and_unannounced_holiday(tmp_path):
    now = ist(2026, 11, 20, 12)
    nse = NSECalendar.bundled()
    truth = set(nse.sessions(date(2026, 10, 1), date(2026, 11, 19)))
    truth -= {date(2026, 11, 17)}                     # unannounced closure
    muhurat_like = date(2026, 10, 31)                 # Saturday session, archived under the next day's name
    session = FakeSession({"sec_bhavdata_full": archive(
        truth, missing={muhurat_like, date(2026, 11, 12), date(2026, 11, 20)},
        moved={date(2026, 11, 1): muhurat_like})})
    documents = MemoryDocumentCache()
    documents.put_document("nse_bhavcopy", "sec_bhavdata_full/2026-11-13", "cached://13", bhav(date(2026, 11, 13)),
                           now)
    report = verify_nse_sessions(tmp_path, fake_http(session), now=now, documents=documents)

    assert report.status == "updated"
    assert report.details["window"] == ["2026-10-21", "2026-11-19"]
    assert report.details["discovered_sessions"] == ["2026-10-31"]
    assert report.details["discovered_holidays"] == ["2026-11-17"]
    assert report.details["inconclusive"] == ["2026-11-12"]   # 404: never turned into a holiday
    assert {a.title for a in report.alerts} == {
        "NSE sessions found that the calendar did not know", "NSE unannounced holidays found",
        "NSE calendar verification inconclusive"}
    assert all(a.level == "WARNING" for a in report.alerts)
    assert not any("13112026" in u for u in session.urls())  # served from the document cache

    cal = load_calendars(tmp_path)[Market.IN]
    hours = cal.session_hours(muhurat_like)
    assert hours is not None and hours.kind == "special"
    assert not cal.is_session(date(2026, 11, 17))
    assert cal.is_session(date(2026, 11, 12)) and cal.is_session(date(2026, 11, 8))  # Muhurat confirmed
    content = CalendarStore(tmp_path).load("nse")
    assert content["verified"]["2026-11-08"]["session"] is True
    assert content["verified"]["2026-11-10"]["session"] is False
    assert "sec_bhavdata_full_17112026" in content["discovered_holidays"]["2026-11-17"]["source"]
    assert content["verified_through"] == "2026-11-19"

    # The official list (which never mentions the unannounced closure) is still accepted and does not undo it.
    sync = sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(bundled_2026())))),
                             now=now)
    assert sync.status in ("updated", "unchanged")
    cal = load_calendars(tmp_path)[Market.IN]
    assert not cal.is_session(date(2026, 11, 17)) and cal.is_session(muhurat_like)

    # ...but an official list contradicting a bhavcopy-verified past session is rejected.
    bad = {**bundled_2026(), date(2026, 11, 16): "Retroactive holiday"}
    rejected = sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(bad)))), now=now)
    assert rejected.status == "rejected"


def test_bhavcopy_verification_refused_changes_nothing(tmp_path):
    session = FakeSession({"sec_bhavdata_full": FakeResponse(403)})
    report = verify_nse_sessions(tmp_path, fake_http(session, retry=DENY), now=ist(2026, 11, 20, 12))
    assert report.status == "refused" and len(session.urls()) == 1
    assert not (tmp_path / "calendars" / "nse.json").exists()


# --------------------------------------------------------------------------- (f) NYSE

NYSE_ROWS = [
    ("New Year\u2019s Day", "Thursday, January 1", "Friday, January 1", "\u2014*"),
    ("Martin Luther King, Jr. Day", "Monday, January 19", "Monday, January 18", "Monday, January 17"),
    ("Washington&#x27;s Birthday", "Monday, February 16", "Monday, February 15", "Monday, February 21"),
    ("Good Friday", "Friday, April 3", "Friday, March 26", "Friday, April 14"),
    ("Memorial Day", "Monday, May 25", "Monday, May 31", "Monday, May 29"),
    ("Juneteenth National Independence Day", "Friday, June 19",
     "Friday, June 18 (Juneteenth National Independence Day observed)", "Monday, June 19"),
    ("Independence Day", "Friday, July 3 (Independence Day observed) ", "Monday, July 5 (Independence Day observed)",
     "Tuesday, July 4**"),
    ("Labor Day", "Monday, September 7", "Monday, September 6", "Monday, September 4"),
    ("Thanksgiving Day", "Thursday, November 26***", "Thursday, November 25***", "Thursday, November 23*** "),
    ("Christmas Day", "Friday, December 25****", "Friday, December 24 (Christmas Day observed)",
     "Monday, December 25"),
]
NYSE_NOTES = [
    "* Because the holiday falls on Saturday, January 1, 2028, no New Year\u2019s Day holiday is observed.",
    "** Each market will close early at 1:00 p.m. (1:15 p.m. for eligible options) on Monday, July 3, 2028. "
    "NYSE American Equities late trading sessions will close at 5:00 p.m. All times are Eastern Time.",
    "*** Each market will close early at 1:00 p.m. (1:15 p.m. for eligible options) on Friday, November 27, 2026, "
    "Friday, November 26, 2027, and Friday, November 24, 2028 (the day after Thanksgiving). NYSE American "
    "Equities late trading sessions will close at 5:00 p.m. All times are Eastern Time.",
    "**** Each market will close early at 1:00 p.m. (1:15 p.m. for eligible options) on Thursday, December 24, "
    "2026. NYSE American Equities late trading sessions will close at 5:00 p.m. All times are Eastern Time.",
]


def nyse_page(rows: list[tuple[str, ...]] = NYSE_ROWS, notes: list[str] = NYSE_NOTES) -> bytes:
    body = "".join(f"<tr><th>{r[0]}</th>{''.join(f'<td>{c}</td>' for c in r[1:])}</tr>" for r in rows)
    return (
        "<html><head><style>.x a[data-is-button=\"true\"] { margin: 0 }</style></head><body>"
        '<table class="table-data"><thead><tr style="background-color:#71c5e3ff"><th>Holiday</th><th>2026</th>'
        f"<th>2027</th><th>2028</th></tr></thead><tbody>{body}</tbody></table>"
        + "".join(f"<p>{n}</p>" for n in notes)
        + "<h2>Trading Hours</h2><table><tr><td>Core</td><td>9:30 a.m.</td><td>4:00 p.m.</td><td>x</td></tr></table>"
        "</body></html>"
    ).encode()


def nyse_http(page: bytes | int) -> Any:
    response = FakeResponse(page) if isinstance(page, int) else FakeResponse(200, page)
    return fake_http(FakeSession({"hours-calendars": response}), retry=DENY)


def test_nyse_page_parses_holidays_and_early_closes():
    page = parse_nyse_hours_calendar(nyse_page().decode())
    assert page.years == (2026, 2027, 2028)
    assert [len(page.holidays[y]) for y in page.years] == [10, 10, 9]
    assert page.holidays[2027][date(2027, 12, 24)] == "Christmas Day"
    assert page.holidays[2026][date(2026, 2, 16)] == "Washington's Birthday"
    assert sorted(page.early_closes) == [date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26),
                                         date(2028, 7, 3), date(2028, 11, 24)]
    assert {c for c, _ in page.early_closes.values()} == {time(13, 0)}


def test_nyse_sync_agrees_with_rules_then_records_adhoc_closure_and_early_close(tmp_path):
    now = et(2026, 11, 7, 12)
    first = sync_nyse_calendar(tmp_path, nyse_http(nyse_page()), now=now)
    assert first.status == "updated"
    assert [(a.level, a.title) for a in first.alerts] == [("INFO", "NYSE published calendar synced")]
    us = load_calendars(tmp_path)[Market.US]
    assert us.published_years == frozenset({2026, 2027, 2028})  # type: ignore[attr-defined]
    hours = us.session_hours(date(2026, 12, 24))
    assert hours is not None and hours.close == time(13, 0)

    rows = [*NYSE_ROWS, ("National Day of Mourning", "Wednesday, December 9", "\u2014", "\u2014")]
    notes = [*NYSE_NOTES, "Each market will close early at 1:00 p.m. on Thursday, December 31, 2026. "
                          "All times are Eastern Time."]
    second = sync_nyse_calendar(tmp_path, nyse_http(nyse_page(rows, notes)), now=now + timedelta(days=7))
    assert second.status == "updated"
    titles = {a.title: a for a in second.alerts}
    assert titles["NYSE 2026: closures beyond the holiday rules"].details["dates"] == ["2026-12-09"]
    assert titles["NYSE 2026: early closes differ from the rules"].details["extra_early_closes"] == ["2026-12-31"]
    us = load_calendars(tmp_path)[Market.US]
    assert not us.is_session(date(2026, 12, 9))
    assert us.holiday_name(date(2026, 12, 9)) == "National Day of Mourning"
    hours = us.session_hours(date(2026, 12, 31))
    assert hours is not None and (hours.close, hours.kind) == (time(13, 0), "early_close")
    assert us.is_session_complete(date(2026, 12, 31), et(2026, 12, 31, 13, 20))


def test_nyse_cancelled_early_close_uses_regular_close(tmp_path):
    notes = [n for n in NYSE_NOTES if "December 24" not in n]
    report = sync_nyse_calendar(tmp_path, nyse_http(nyse_page(notes=notes)), now=et(2026, 11, 7, 12))
    assert any(a.details.get("rule_only_early_closes") == ["2026-12-24"] for a in report.alerts)
    hours = load_calendars(tmp_path)[Market.US].session_hours(date(2026, 12, 24))
    assert hours is not None and (hours.close, hours.kind) == (time(16, 0), "regular")


@pytest.mark.parametrize("page", [
    b"<html><body>Maintenance</body></html>",
    nyse_page(rows=NYSE_ROWS[:4]),                                                    # too few holidays
    nyse_page(rows=[*NYSE_ROWS[:-1], ("Christmas Day", "Saturday, December 26", "x", "Monday, December 25")]),
    nyse_page(rows=[(r[0], r[2], r[1], r[3]) for r in NYSE_ROWS]),                    # columns swapped
])
def test_invalid_nyse_page_rejected_and_previous_kept(tmp_path, page):
    now = et(2026, 11, 7, 12)
    sync_nyse_calendar(tmp_path, nyse_http(nyse_page()), now=now)
    good = snapshot_bytes(tmp_path, "nyse")
    report = sync_nyse_calendar(tmp_path, nyse_http(page), now=now)
    assert report.status == "rejected" and report.alerts[0].level == "ERROR"
    assert snapshot_bytes(tmp_path, "nyse") == good


def test_nyse_refused(tmp_path):
    report = sync_nyse_calendar(tmp_path, nyse_http(403), now=et(2026, 11, 7, 12))
    assert report.status == "refused" and report.alerts[0].title == "NYSE calendar: source refused"


def test_parser_rejects_inconsistent_weekday():
    rows = [("Labor Day", "Tuesday, September 7", "Monday, September 6", "Monday, September 4"), *NYSE_ROWS[1:]]
    with pytest.raises(CalendarValidationError, match="Tuesday"):
        parse_nyse_hours_calendar(nyse_page(rows=rows).decode())


# --------------------------------------------------------------------------- (g) maintenance jobs


def test_jobs_registered_and_run_via_run_due_jobs(tmp_path, monkeypatch):
    import trading_system.app.jobs.calendars as calendar_jobs
    from trading_system.ops.maintenance import JOBS, JobContext, load_state, run_due_jobs
    from trading_system.ops.notify import AlertManager, MemoryNotifier

    assert JOBS["calendar_sync"].interval == timedelta(days=1)
    assert JOBS["calendar_verify"].interval == timedelta(days=7)
    clients = {"nse": nse_session(FakeResponse(403)),
               "nyse": FakeSession({"hours-calendars": FakeResponse(200, nyse_page())})}
    monkeypatch.setattr(calendar_jobs, "make_http", lambda name: fake_http(clients[name], retry=DENY))
    notifier = MemoryNotifier()
    ctx = JobContext(settings=None, alerts=AlertManager(notifier, environment="test"), now=ist(2026, 12, 1, 9),
                     state_dir=tmp_path)
    jobs = {"calendar_sync": JOBS["calendar_sync"]}
    results = run_due_jobs(ctx, jobs)

    assert results["calendar_sync"]["ok"] is True
    assert results["calendar_sync"]["nse"]["status"] == "refused"
    assert results["calendar_sync"]["nyse"]["status"] == "updated"
    titles = [title for _, title, _ in notifier.messages]
    assert "[TEST] [IN] NSE holiday list: source refused" in titles
    assert "[TEST] [IN] NSE 2027 holiday list not yet available" in titles
    assert "[TEST] [US] NYSE published calendar synced" in titles
    job_state = json.loads((tmp_path / "calendars" / "job_state.json").read_text())
    assert job_state["nse"]["last_status"] == "refused"
    assert load_state(tmp_path)["calendar_sync"]["last_success"]

    # Next day (rollover window): NSE backs off after the refusal, NYSE is not due (weekly) -> only alerts.
    clients["nse"] = nse_session(FakeResponse(200, nse_payload(H2027)))
    notifier.messages.clear()
    nxt = JobContext(None, ctx.alerts, ist(2026, 12, 2, 9, 30), tmp_path)
    out = run_due_jobs(nxt, jobs)["calendar_sync"]
    assert out["nse"]["status"] == "skipped" and out["nyse"]["status"] == "skipped"
    assert [t for _, t, _ in notifier.messages] == ["[TEST] [IN] NSE 2027 holiday list not yet available"]

    # After the back-off the daily rollover sync picks up the newly published 2027 list.
    notifier.messages.clear()
    later = JobContext(None, ctx.alerts, ist(2026, 12, 4, 9, 30), tmp_path)
    out = run_due_jobs(later, jobs)["calendar_sync"]
    assert out["nse"]["status"] == "updated" and "rollover" in out["nse"]["reason"]
    assert [t for _, t, _ in notifier.messages] == ["[TEST] [IN] NSE 2027 holiday list synced"]
    assert not load_calendars(tmp_path)[Market.IN].is_session(date(2027, 1, 26))


def test_verify_job_runs_with_alerts(tmp_path, monkeypatch):
    import trading_system.app.jobs.calendars as calendar_jobs
    from trading_system.ops.maintenance import JOBS, JobContext, run_due_jobs
    from trading_system.ops.notify import AlertManager, MemoryNotifier

    truth = set(NSECalendar.bundled().sessions(date(2026, 10, 1), date(2026, 11, 19))) - {date(2026, 11, 17)}
    session = FakeSession({"sec_bhavdata_full": archive(truth, missing={date(2026, 11, 20)})})
    monkeypatch.setattr(calendar_jobs, "make_http", lambda name: fake_http(session))
    notifier = MemoryNotifier()
    ctx = JobContext(None, AlertManager(notifier, environment="test"), ist(2026, 11, 20, 12), tmp_path)
    result = run_due_jobs(ctx, {"calendar_verify": JOBS["calendar_verify"]})["calendar_verify"]
    assert result["ok"] and result["discovered_holidays"] == ["2026-11-17"]
    assert [(lvl, t) for lvl, t, _ in notifier.messages] == [("WARNING", "[TEST] [IN] NSE unannounced holidays found")]
    assert not load_calendars(tmp_path)[Market.IN].is_session(date(2026, 11, 17))


def test_run_calendar_sync_isolates_unexpected_errors(tmp_path):
    def factory(name: str) -> Any:
        if name == "nse":
            raise RuntimeError("boom")
        return nyse_http(nyse_page())

    summary, alerts = run_calendar_sync(tmp_path, now=et(2026, 11, 7, 12), http_factory=factory)
    assert summary["nse"]["status"] == "error" and summary["nyse"]["status"] == "updated"
    assert any(a.level == "ERROR" and "NSE" in a.title for a in alerts)


def test_build_data_stack_uses_synced_calendars(tmp_path):
    from trading_system.app.data import build_data_stack

    sync_nse_holidays(tmp_path, fake_http(nse_session(FakeResponse(200, nse_payload(H2027)))),
                      now=ist(2026, 12, 1, 9))
    stack = build_data_stack(tmp_path / "market_data.sqlite", environ={})  # hermetic: no real env/keyring
    try:
        assert not stack.calendars[Market.IN].is_session(date(2027, 1, 26))
        assert stack.calendars[Market.IN].is_session(date(2027, 1, 4))
    finally:
        stack.nse.documents.close()
