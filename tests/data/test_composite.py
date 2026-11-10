"""Offline tests for provider composition (fallback, routing, store-backed caching) and factory wiring."""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest
from data_testkit import make_bars, utc

from trading_system.core.models import Instrument, Market
from trading_system.data.calendars import NSECalendar, USCalendar
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import (
    AccessDeniedError,
    DataQualityError,
    DataUnavailableError,
    SchemaError,
    TransientSourceError,
)
from trading_system.data.factory import build_market_data
from trading_system.data.frames import BASIS_TOTAL_RETURN, frame_sha256
from trading_system.data.providers import (
    BaseProvider,
    FallbackProvider,
    FetchResult,
    MarketRouter,
    NasdaqProvider,
    NseBhavcopyProvider,
    StoreBackedProvider,
    YahooProvider,
)
from trading_system.data.providers.composite import SourceAwareReference
from trading_system.data.providers.official import OfficialAdjustedProvider
from trading_system.data.quality import QualityGatedProvider, QualityPolicy, Severity, check_bars
from trading_system.data.store import BarStore, Coverage

NSE = NSECalendar.bundled()
US = USCalendar()
CALENDARS = {Market.IN: NSE, Market.US: US}
NOW = utc(2026, 11, 7, 10)  # Saturday; last completed NSE/US session 2026-11-06
LAST = date(2026, 11, 6)
LATER = utc(2026, 11, 12, 12)  # Thursday 17:30 IST; sessions 11-08 (Muhurat), 11-09, 11-11, 11-12 added
RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE", "USD")


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def truth_frame(calendar=NSE, start: date = date(2026, 3, 2), end: date = date(2026, 12, 31)) -> pd.DataFrame:
    dates = calendar.sessions(start, end)
    return make_bars(dates, [100.0 + 0.05 * i for i in range(len(dates))],
                     volume=[1000.0 + i for i in range(len(dates))])


class TruthProvider(BaseProvider):
    """Serves slices of an in-memory 'truth' frame; records every upstream request."""

    def __init__(self, name: str, truth: pd.DataFrame | None = None, *, clock: Clock,
                 markets: set[Market] | None = None, actions: list[CorporateAction] | None = None,
                 error: Exception | None = None, cutoff: date | None = None) -> None:
        super().__init__(calendars=CALENDARS, now_fn=clock)
        self.name = name
        self.truth = truth if truth is not None else truth_frame()
        if markets is not None:
            self.markets = frozenset(markets)
        self.actions = actions
        self.error = error
        self.cutoff = cutoff
        self.calls: list[tuple[date, date]] = []
        self.clock = clock

    def _fetch(self, instrument, start, end):
        self.calls.append((start, end))
        if self.error is not None:
            raise self.error
        frame = self.truth.loc[(self.truth.index >= pd.Timestamp(start)) & (self.truth.index <= pd.Timestamp(end))]
        if self.cutoff is not None:
            frame = frame.loc[frame.index <= pd.Timestamp(self.cutoff)]
        return FetchResult(frame.copy(), f"https://fake/{self.name}/{instrument.symbol}?{start}..{end}",
                           self.clock(), BASIS_TOTAL_RETURN, actions=self.actions)


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def store():
    s = BarStore(":memory:")
    yield s
    s.close()


def expected_slice(truth: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    return truth.loc[(truth.index >= pd.Timestamp(start)) & (truth.index <= pd.Timestamp(end))]


def assert_bars_equal(actual: pd.DataFrame, expected: pd.DataFrame) -> None:
    pd.testing.assert_frame_equal(actual, expected, check_freq=False, check_index_type=False)


# ----------------------------------------------------------------- fallback


@pytest.mark.parametrize("error", [DataUnavailableError("404"), TransientSourceError("timeout"),
                                   AccessDeniedError("403"), SchemaError("html page")],
                         ids=lambda e: type(e).__name__)
def test_fallback_uses_second_provider_on_source_error(clock, error):
    first = TruthProvider("yahoo", clock=clock, error=error)
    second = TruthProvider("nasdaq", clock=clock)
    fallback = FallbackProvider([first, second], calendars=CALENDARS, now_fn=clock)
    frame = fallback.get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    assert len(first.calls) == 1 and len(second.calls) == 1
    attempts = frame.attrs["fallback_attempts"]
    assert [a["source"] for a in attempts] == ["yahoo", "nasdaq"]
    assert attempts[0]["error"].startswith(type(error).__name__) and attempts[1]["error"] == ""
    assert frame.attrs["provenance"]["source"] == "nasdaq"
    assert_bars_equal(frame, expected_slice(second.truth, date(2026, 10, 1), LAST))


def test_fallback_first_success_short_circuits(clock):
    first, second = TruthProvider("yahoo", clock=clock), TruthProvider("nasdaq", clock=clock)
    frame = FallbackProvider([first, second], calendars=CALENDARS).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    assert second.calls == []
    assert frame.attrs["fallback_attempts"] == [{"source": "yahoo", "error": ""}]


def test_fallback_all_fail_mentions_each(clock):
    first = TruthProvider("yahoo", clock=clock, error=TransientSourceError("timed out"))
    second = TruthProvider("nasdaq", clock=clock, error=AccessDeniedError("HTTP 403"))
    with pytest.raises(DataUnavailableError) as info:
        FallbackProvider([first, second], calendars=CALENDARS).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    message = str(info.value)
    assert "IN:RELIANCE" in message
    assert "yahoo: TransientSourceError: timed out" in message
    assert "nasdaq: AccessDeniedError: HTTP 403" in message


def test_fallback_skips_providers_not_serving_market(clock):
    us_only = TruthProvider("nasdaq", clock=clock, markets={Market.US})
    both = TruthProvider("yahoo", clock=clock)
    frame = FallbackProvider([us_only, both], calendars=CALENDARS).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    assert us_only.calls == []
    assert [a["source"] for a in frame.attrs["fallback_attempts"]] == ["yahoo"]
    with pytest.raises(DataUnavailableError, match="no provider serves this market"):
        FallbackProvider([us_only], calendars=CALENDARS).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)


def test_fallback_does_not_swallow_quality_errors(clock):
    bad = truth_frame(end=LAST)
    bad.loc[bad.index[-3], "close"] = float("nan")
    report = check_bars(bad, market=Market.IN, symbol="RELIANCE", calendar=NSE, now=NOW)
    first = TruthProvider("yahoo", clock=clock, error=DataQualityError(report))
    second = TruthProvider("nasdaq", clock=clock)
    with pytest.raises(DataQualityError) as info:
        FallbackProvider([first, second], calendars=CALENDARS).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    assert info.value.report is report
    assert second.calls == []


def test_fallback_propagates_programming_errors(clock):
    first = TruthProvider("yahoo", clock=clock, error=KeyError("bug"))
    second = TruthProvider("nasdaq", clock=clock)
    with pytest.raises(KeyError):
        FallbackProvider([first, second], calendars=CALENDARS).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    assert second.calls == []


def test_fallback_requires_providers_and_exposes_calendars(clock):
    with pytest.raises(ValueError):
        FallbackProvider([])
    fallback = FallbackProvider([TruthProvider("yahoo", clock=clock)], calendars=CALENDARS, now_fn=clock)
    assert fallback.is_session_complete(Market.IN, LAST)
    assert not fallback.is_session_complete(Market.IN, date(2026, 11, 9))
    assert fallback.trading_calendar(Market.US, date(2026, 11, 2), LAST) == US.sessions(date(2026, 11, 2), LAST)


class ActionsProvider(TruthProvider):
    def get_corporate_actions(self, instrument, start, end):
        if self.error is not None:
            raise self.error
        return list(self.actions or [])


def test_fallback_corporate_actions(clock):
    dividend = CorporateAction("RELIANCE", date(2026, 8, 13), DIVIDEND, 6.0, "nasdaq")
    failing = ActionsProvider("yahoo", clock=clock, error=TransientSourceError("down"))
    empty = ActionsProvider("stooq", clock=clock, actions=[])
    good = ActionsProvider("nasdaq", clock=clock, actions=[dividend])
    fallback = FallbackProvider([failing, empty, good], calendars=CALENDARS)
    assert fallback.get_corporate_actions(RELIANCE, date(2026, 1, 1), LAST) == [dividend]
    assert FallbackProvider([empty], calendars=CALENDARS).get_corporate_actions(RELIANCE, date(2026, 1, 1),
                                                                                 LAST) == []


# ------------------------------------------------------------------- router


def test_router_routes_by_market(clock):
    india = TruthProvider("nse_bhavcopy", clock=clock)
    us = TruthProvider("nasdaq", truth_frame(US), clock=clock)
    router = MarketRouter({Market.IN: india, Market.US: us}, calendars=CALENDARS, now_fn=clock)
    assert router.name == "nse_bhavcopy+nasdaq"
    assert router.supports(Market.IN) and router.supports(Market.US)
    in_frame = router.get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    us_frame = router.get_daily_bars(SPY, date(2026, 10, 1), LAST)
    assert in_frame.attrs["provenance"]["source"] == "nse_bhavcopy"
    assert us_frame.attrs["provenance"]["source"] == "nasdaq"
    assert len(india.calls) == 1 and len(us.calls) == 1
    assert router.get_corporate_actions(SPY, date(2026, 1, 1), LAST) == []


def test_router_unknown_market_unavailable(clock):
    router = MarketRouter({Market.IN: TruthProvider("nse_bhavcopy", clock=clock)}, calendars=CALENDARS)
    assert not router.supports(Market.US)
    with pytest.raises(DataUnavailableError, match="US"):
        router.get_daily_bars(SPY, date(2026, 10, 1), LAST)
    with pytest.raises(DataUnavailableError):
        router.get_corporate_actions(SPY, date(2026, 10, 1), LAST)
    assert MarketRouter({}, calendars=CALENDARS).name == "router"


# ------------------------------------------------------------ store-backed


def make_cached(clock: Clock, store: BarStore, **kwargs) -> tuple[TruthProvider, StoreBackedProvider]:
    upstream = TruthProvider(kwargs.pop("name", "yahoo"), clock=clock, **kwargs)
    return upstream, StoreBackedProvider(upstream, store)


def test_initial_fetch_stores_bars_and_coverage(clock, store):
    upstream, cached = make_cached(clock, store)
    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), date(2026, 11, 30))
    assert upstream.calls == [(date(2026, 6, 1), LAST)]  # end clipped to last completed session
    assert_bars_equal(frame, expected_slice(upstream.truth, date(2026, 6, 1), LAST))
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 6, 1), LAST)
    log = store.fetch_log(Market.IN, "RELIANCE", "yahoo")
    assert len(log) == 1 and log[0]["inserted"] == len(frame) and '"reason": "initial"' in log[0]["meta_json"]
    prov = frame.attrs["provenance"]
    assert prov["source"] == "yahoo" and prov["basis"] == BASIS_TOTAL_RETURN
    assert prov["sha256"] == frame_sha256(frame)
    assert prov["url"].startswith("https://fake/yahoo/RELIANCE")
    assert prov["extra"]["update_log"][0].startswith("initial fetch")
    assert cached.name == "yahoo" and cached.supports(Market.IN)


def test_second_identical_call_makes_no_upstream_call(clock, store):
    upstream, cached = make_cached(clock, store)
    first = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    second = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    sub = cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 10, 30))
    assert len(upstream.calls) == 1
    assert_bars_equal(second, first)
    assert_bars_equal(sub, expected_slice(upstream.truth, date(2026, 9, 1), date(2026, 10, 30)))
    assert len(store.fetch_log(Market.IN, "RELIANCE")) == 1
    assert second.attrs["provenance"]["extra"]["update_log"] == []


def test_incremental_fetch_uses_overlap(clock, store):
    upstream, cached = make_cached(clock, store)
    cached.get_daily_bars(RELIANCE, date(2026, 6, 1), date(2026, 11, 30))
    clock.now = LATER
    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), date(2026, 11, 30))
    # five sessions before the old coverage end (11-06): 11-05, 11-04, 11-03, 11-02, 10-30
    assert upstream.calls[-1] == (date(2026, 10, 30), date(2026, 11, 12))
    assert len(upstream.calls) == 2
    last = store.fetch_log(Market.IN, "RELIANCE")[-1]
    assert (last["inserted"], last["updated"]) == (4, 0)
    assert list(frame.index[-4:].strftime("%Y-%m-%d")) == ["2026-11-08", "2026-11-09", "2026-11-11", "2026-11-12"]
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 6, 1), date(2026, 11, 12))
    assert store.revisions(Market.IN, "RELIANCE") == []
    report = check_bars(frame, market=Market.IN, symbol="RELIANCE", calendar=NSE, now=LATER,
                        corporate_actions=frame.attrs["corporate_actions"])
    assert report.status is Severity.PASS, report.to_json()


def test_history_revision_triggers_full_refetch(clock, store):
    upstream, cached = make_cached(clock, store, actions=[])
    cached.get_daily_bars(RELIANCE, date(2026, 6, 1), date(2026, 11, 30))
    stored_rows = len(store.read_bars(Market.IN, "RELIANCE", "yahoo"))
    ex_date = pd.Timestamp("2026-11-09")
    truth = upstream.truth.copy()
    before = truth.index < ex_date
    previous_close = float(truth.loc[truth.index[before][-1], "close"])
    truth.loc[before, "adj_close"] *= 0.98
    upstream.truth = truth
    dividend = CorporateAction("RELIANCE", ex_date.date(), DIVIDEND, round(previous_close * 0.02, 6), "yahoo")
    upstream.actions = [dividend]
    clock.now = LATER

    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), date(2026, 11, 30))

    assert upstream.calls[1:] == [(date(2026, 10, 30), date(2026, 11, 12)), (date(2026, 6, 1), date(2026, 11, 12))]
    last = store.fetch_log(Market.IN, "RELIANCE")[-1]
    assert (last["inserted"], last["updated"]) == (4, stored_rows)
    assert "full refetch" in last["meta_json"]
    revisions = store.revisions(Market.IN, "RELIANCE", "yahoo")
    assert [r["field"] for r in revisions] == ["adj_close"]
    assert revisions[0]["rows"] == stored_rows
    assert revisions[0]["first_date"] == "2026-06-01" and revisions[0]["last_date"] == "2026-11-06"
    assert revisions[0]["max_rel_change"] == pytest.approx(0.02)
    assert_bars_equal(frame, expected_slice(truth, date(2026, 6, 1), date(2026, 11, 12)))
    assert frame.attrs["corporate_actions"] == [dividend]
    assert store.read_corporate_actions(Market.IN, "RELIANCE") == [dividend]
    assert any("history revised" in line for line in frame.attrs["provenance"]["extra"]["update_log"])
    report = check_bars(frame, market=Market.IN, symbol="RELIANCE", calendar=NSE, now=LATER,
                        corporate_actions=frame.attrs["corporate_actions"])
    assert report.check("adjustment_consistency").severity is Severity.PASS
    assert report.status is Severity.PASS, report.to_json()


def test_backfill_when_earlier_start_requested(clock, store):
    upstream, cached = make_cached(clock, store)
    cached.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert upstream.calls[-1] == (date(2026, 6, 1), date(2026, 8, 2))
    assert len(upstream.calls) == 2
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 6, 1), LAST)
    assert_bars_equal(frame, expected_slice(upstream.truth, date(2026, 6, 1), LAST))
    last = store.fetch_log(Market.IN, "RELIANCE")[-1]
    assert last["updated"] == 0 and last["inserted"] == len(NSE.sessions(date(2026, 6, 1), date(2026, 8, 2)))
    cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert len(upstream.calls) == 2


def test_prelisting_backfill_extends_coverage(clock, store):
    upstream, cached = make_cached(clock, store)  # truth starts 2026-03-02 (listing)
    cached.get_daily_bars(RELIANCE, date(2026, 3, 2), LAST)
    frame = cached.get_daily_bars(RELIANCE, date(2026, 1, 5), LAST)
    assert upstream.calls[-1] == (date(2026, 1, 5), date(2026, 3, 1))
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 1, 5), LAST)
    assert frame.index[0] == pd.Timestamp("2026-03-02")
    calls = len(upstream.calls)
    cached.get_daily_bars(RELIANCE, date(2026, 1, 5), LAST)
    assert len(upstream.calls) == calls  # pre-listing gap not re-fetched


def test_initial_fetch_unavailable_raises_and_leaves_no_coverage(clock, store):
    _upstream, cached = make_cached(clock, store, error=DataUnavailableError("delisted"))
    with pytest.raises(DataUnavailableError):
        cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") is None


def test_transient_upstream_error_propagates(clock, store):
    upstream, cached = make_cached(clock, store)
    cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    upstream.error = TransientSourceError("timeout")
    clock.now = LATER
    with pytest.raises(TransientSourceError):
        cached.get_daily_bars(RELIANCE, date(2026, 6, 1), date(2026, 11, 30))
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 6, 1), LAST)


def test_lagging_source_keeps_coverage_at_last_received_date(clock, store):
    upstream, cached = make_cached(clock, store, cutoff=date(2026, 11, 5))
    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert frame.index[-1] == pd.Timestamp("2026-11-05")
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 6, 1), date(2026, 11, 5))
    cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert len(upstream.calls) == 2  # lagging source retried
    assert upstream.calls[-1] == (date(2026, 10, 29), LAST)
    assert store.coverage(Market.IN, "RELIANCE", "yahoo").end == date(2026, 11, 5)
    upstream.cutoff = None
    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert frame.index[-1] == pd.Timestamp(LAST)
    assert store.coverage(Market.IN, "RELIANCE", "yahoo").end == LAST
    cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert len(upstream.calls) == 3


def test_corporate_actions_persisted_and_attached(clock, store):
    actions = [CorporateAction("RELIANCE", date(2026, 8, 13), DIVIDEND, 0.0001, "yahoo"),
               CorporateAction("RELIANCE", date(2026, 2, 10), SPLIT, 2.0, "yahoo")]  # outside requested window
    _upstream, cached = make_cached(clock, store, actions=actions)
    frame = cached.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert store.read_corporate_actions(Market.IN, "RELIANCE") == [actions[0]]
    assert frame.attrs["corporate_actions"] == [actions[0]]
    assert cached.get_corporate_actions(RELIANCE, date(2026, 8, 1), date(2026, 8, 31)) == [actions[0]]
    assert cached.get_corporate_actions(RELIANCE, date(2026, 9, 1), LAST) == []


def test_store_backed_us_market(clock, store):
    _upstream, cached = make_cached(clock, store, truth=truth_frame(US), name="nasdaq")
    frame = cached.get_daily_bars(SPY, date(2026, 9, 1), date(2026, 12, 31))
    assert frame.index[-1] == pd.Timestamp(LAST)
    clock.now = utc(2026, 11, 27, 18, 15)  # Black Friday early close (13:00 ET) + 15 min
    frame = cached.get_daily_bars(SPY, date(2026, 9, 1), date(2026, 12, 31))
    assert frame.index[-1] == pd.Timestamp("2026-11-27")
    assert pd.Timestamp("2026-11-26") not in frame.index  # Thanksgiving
    report = check_bars(frame, market=Market.US, symbol="SPY", calendar=US, now=clock.now)
    assert report.status is Severity.PASS, report.to_json()


def test_start_after_completed_sessions_raises(clock, store):
    upstream, cached = make_cached(clock, store)
    with pytest.raises(DataUnavailableError):
        cached.get_daily_bars(RELIANCE, date(2026, 11, 9), date(2026, 11, 30))
    assert upstream.calls == []


# ----------------------------------------------------------- composition


def test_full_stack_gate_over_fallback_over_store(clock, store):
    failing = TruthProvider("yahoo", clock=clock, error=AccessDeniedError("429"))
    nasdaq = TruthProvider("nasdaq", clock=clock)
    reference = TruthProvider("nse_bhavcopy", clock=clock)
    primary = FallbackProvider([StoreBackedProvider(failing, store), StoreBackedProvider(nasdaq, store)],
                               calendars=CALENDARS, now_fn=clock)
    router = MarketRouter({Market.IN: StoreBackedProvider(reference, store)}, calendars=CALENDARS, now_fn=clock)
    gate = QualityGatedProvider(primary, reference=router, calendars=CALENDARS, now_fn=clock,
                                policy=QualityPolicy(require_reference=True))
    frame = gate.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    report = gate.last_reports[("IN", "RELIANCE")]
    assert report.tradeable and report.source == "nasdaq"
    assert report.check("reconciliation").details["reference_source"] == "nse_bhavcopy"
    assert [a["source"] for a in frame.attrs["fallback_attempts"]] == ["yahoo", "nasdaq"]
    assert store.sources(Market.IN, "RELIANCE") == ["nasdaq", "nse_bhavcopy"]
    reference.truth = reference.truth.assign(close=reference.truth["close"] * 1.03)
    store.set_coverage(Market.IN, "RELIANCE", "nse_bhavcopy", date(2026, 6, 1), date(2026, 10, 30))
    with pytest.raises(DataQualityError) as info:
        gate.get_daily_bars(RELIANCE, date(2026, 6, 1), LAST)
    assert [c.name for c in info.value.report.failures] == ["reconciliation"]
    assert any(r["field"] == "close" for r in store.revisions(Market.IN, "RELIANCE", "nse_bhavcopy"))


# ------------------------------------------------------------------ factory


def test_factory_without_store_wires_providers():
    reports = []
    policy = QualityPolicy(block_on_warn=True)
    gate = build_market_data(None, calendars=CALENDARS, now_fn=lambda: NOW, policy=policy, on_report=reports.append)
    assert isinstance(gate, QualityGatedProvider)
    assert gate.policy is policy and gate.on_report == reports.append
    assert gate.calendars is CALENDARS and gate.now_fn() == NOW
    assert isinstance(gate.provider, FallbackProvider)
    official, yahoo, nasdaq = gate.provider.providers
    assert isinstance(official, OfficialAdjustedProvider) and official.actions is yahoo
    assert isinstance(official.raw, NseBhavcopyProvider) and official.raw.archive is not None
    assert isinstance(yahoo, YahooProvider) and isinstance(nasdaq, NasdaqProvider)
    assert yahoo.calendars is CALENDARS and nasdaq.now_fn() == NOW
    assert isinstance(gate.reference, MarketRouter)
    india = gate.reference.routes[Market.IN]
    assert isinstance(india, SourceAwareReference) and isinstance(india.default, NseBhavcopyProvider)
    assert india.reference_for(RELIANCE, "nse_official") is yahoo   # official bars are checked against Yahoo
    assert india.reference_for(RELIANCE, "yahoo") is india.default  # Yahoo bars against the raw bhavcopy
    assert isinstance(gate.reference.routes[Market.US], NasdaqProvider)
    assert gate.is_session_complete(Market.IN, LAST)


def test_factory_with_store_wraps_every_source(tmp_path):
    gate = build_market_data(tmp_path / "md.sqlite", calendars=CALENDARS, now_fn=lambda: NOW)
    try:
        official = gate.provider.providers[0]
        cached = [official.raw, *gate.provider.providers[1:], gate.reference.routes[Market.IN].default,
                  gate.reference.routes[Market.US]]
        assert all(isinstance(p, StoreBackedProvider) for p in cached)
        assert [p.name for p in cached] == ["nse_bhavcopy", "yahoo", "nasdaq", "nse_bhavcopy", "nasdaq"]
        stores = {id(p.store) for p in cached}
        assert len(stores) == 1
        nse = gate.reference.routes[Market.IN].default.upstream
        assert nse.documents is cached[0].store and nse.archive.documents is cached[0].store
        assert (tmp_path / "md.sqlite").exists()
    finally:
        gate.provider.providers[1].store.close()


def test_factory_without_reconcile_has_no_reference():
    gate = build_market_data(None, calendars=CALENDARS, now_fn=lambda: NOW, reconcile=False)
    assert gate.reference is None
    assert isinstance(gate.policy, QualityPolicy)
