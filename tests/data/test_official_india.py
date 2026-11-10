"""Offline tests: official-first India bars (bhavcopy + verified corporate actions), CM-archive fallback,
source-aware cross-checks and non-blocking secondary cross-checks."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pandas as pd
import pytest
from data_testkit import FakeResponse, fixture_bytes, make_bars
from test_providers import (
    BHAV_DATES,
    NOW_IN,
    RELIANCE,
    bhav_name,
    bhav_session,
    nse_provider,
    reliance_payload,
    yahoo_provider,
)

from trading_system.core.models import Instrument, Market
from trading_system.data.calendars import NSECalendar
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import DataNotYetPublishedError, DataUnavailableError, TransientSourceError
from trading_system.data.frames import BASIS_OFFICIAL_ADJUSTED, BASIS_TOTAL_RETURN, frame_sha256
from trading_system.data.nse_archive import NseBhavcopyArchive
from trading_system.data.providers import FallbackProvider, MarketRouter
from trading_system.data.providers.composite import SourceAwareReference
from trading_system.data.providers.nse import nse_http
from trading_system.data.providers.official import (
    OfficialAdjustedProvider,
    adjust_official_bars,
    raw_dividend_amounts,
)
from trading_system.data.quality import QualityGatedProvider, Severity

NSE = NSECalendar.bundled()


class StaticSource:
    """Minimal bar source returning a fixed frame with given provenance/actions."""

    def __init__(self, name: str, frame: pd.DataFrame, actions: list[CorporateAction] | None, *,
                 error: Exception | None = None, market: Market = Market.IN) -> None:
        self.name, self.frame, self.actions, self.error, self.market = name, frame, actions, error, market
        self.calendars = {Market.IN: NSE}
        self.now_fn = lambda: NOW_IN
        self.calls = 0

    def supports(self, market: Market) -> bool:
        return market is self.market

    def get_daily_bars(self, instrument, start, end):
        self.calls += 1
        if self.error is not None:
            raise self.error
        out = self.frame.loc[(self.frame.index >= pd.Timestamp(start)) & (self.frame.index <= pd.Timestamp(end))]
        out = out.copy()
        out.attrs = {"provenance": {"source": self.name, "fetched_at": NOW_IN.isoformat(), "url": f"x://{self.name}",
                                    "basis": "unadjusted", "notes": [], "extra": {}},
                     "corporate_actions": self.actions}
        return out

    def get_corporate_actions(self, instrument, start, end):
        return list(self.actions or [])


def raw_split_frame() -> pd.DataFrame:
    """Unadjusted official prices: dividend 5.0 ex day 4, 2:1 split ex day 7 (prices halve)."""
    dates = NSE.sessions(date(2026, 3, 2), date(2026, 3, 27))[:10]
    closes = [200.0, 202.0, 204.0, 201.0, 203.0, 205.0, 103.0, 104.0, 105.0, 106.0]
    frame = make_bars(dates, closes, volume=[1000.0] * 10)
    frame["open"] = frame["close"]
    return frame


# ------------------------------------------------------------------ adjustment arithmetic


def test_raw_dividend_amounts_restates_post_split_amounts() -> None:
    actions = [CorporateAction("X", date(2026, 3, 5), DIVIDEND, 2.5, "yahoo"),
               CorporateAction("X", date(2026, 3, 10), SPLIT, 2.0, "yahoo"),
               CorporateAction("X", date(2026, 3, 11), DIVIDEND, 1.0, "yahoo")]
    out = raw_dividend_amounts(actions)
    assert [a.value for a in out] == [5.0, 2.0, 1.0]  # only the dividend before the split is restated


def test_adjust_official_bars_splits_and_dividends() -> None:
    raw = raw_split_frame()
    dates = list(raw.index)
    actions = [CorporateAction("X", dates[3].date(), DIVIDEND, 2.5, "yahoo"),   # 5.0 per pre-split share
               CorporateAction("X", dates[6].date(), SPLIT, 2.0, "yahoo")]
    frame, report = adjust_official_bars(raw, actions, "X")
    assert not report["rejected_splits"]
    # Latest bar is the unadjusted official print; history before the split is halved (Yahoo convention).
    assert frame["close"].iloc[-1] == raw["close"].iloc[-1]
    assert list(frame["close"].iloc[:6]) == pytest.approx([c / 2 for c in raw["close"].iloc[:6]])
    assert list(frame["volume"].iloc[:6]) == pytest.approx([2000.0] * 6)
    assert list(frame["volume"].iloc[6:]) == pytest.approx([1000.0] * 4)
    # Dividend: everything before the ex-date scaled by 1 - 5 / 204 (previous raw close).
    factor = 1 - 5.0 / 204.0
    assert frame["adj_close"].iloc[2] == pytest.approx(raw["close"].iloc[2] / 2 * factor)
    assert frame["adj_close"].iloc[3] == pytest.approx(raw["close"].iloc[3] / 2)
    assert (frame["adj_close"] <= frame["close"] + 1e-12).all()
    assert {r["kind"] for r in report["applied"]} == {SPLIT, DIVIDEND}


def test_adjust_official_bars_rejects_split_not_seen_in_official_prices() -> None:
    raw = raw_split_frame()
    raw.loc[raw.index[6:], ["open", "high", "low", "close"]] *= 2  # no price drop at the "ex-date"
    frame, report = adjust_official_bars(raw, [CorporateAction("X", raw.index[6].date(), SPLIT, 2.0, "y")], "X")
    assert report["rejected_splits"] and report["rejected_splits"][0]["ex_date"] == str(raw.index[6].date())
    assert list(frame["close"]) == list(raw["close"])  # never half-adjusted


def test_official_provider_unverified_split_falls_back_to_yahoo() -> None:
    raw = raw_split_frame()
    raw.loc[raw.index[6:], ["open", "high", "low", "close"]] *= 2
    actions = [CorporateAction("RELIANCE", raw.index[6].date(), SPLIT, 2.0, "yahoo")]
    official_raw = StaticSource("nse_bhavcopy", raw, None)
    yahoo = StaticSource("yahoo", raw, actions)
    official = OfficialAdjustedProvider(official_raw, yahoo)
    with pytest.raises(DataUnavailableError, match="not confirmed"):
        official.get_daily_bars(RELIANCE, raw.index[0].date(), raw.index[-1].date())
    chain = FallbackProvider([official, yahoo], calendars={Market.IN: NSE}, now_fn=lambda: NOW_IN)
    frame = chain.get_daily_bars(RELIANCE, raw.index[0].date(), raw.index[-1].date())
    assert frame.attrs["provenance"]["source"] == "yahoo"
    assert frame.attrs["fallback_attempts"][0]["source"] == "nse_official"


def test_official_provider_attaches_actions_before_start_for_settle_catch_up() -> None:
    raw = raw_split_frame()
    dates = list(raw.index)
    actions = [CorporateAction("RELIANCE", dates[3].date(), DIVIDEND, 2.5, "yahoo"),
               CorporateAction("RELIANCE", dates[6].date(), SPLIT, 2.0, "yahoo")]
    official = OfficialAdjustedProvider(StaticSource("nse_bhavcopy", raw, None), StaticSource("yahoo", raw, actions))
    frame = official.get_daily_bars(RELIANCE, dates[8].date(), dates[9].date())  # window after both ex-dates
    assert frame.attrs["corporate_actions"] == actions


def test_official_provider_late_bhavcopy_falls_back_to_yahoo() -> None:
    raw = raw_split_frame()
    official_raw = StaticSource("nse_bhavcopy", raw.iloc[:-1], None)  # latest session not published
    yahoo = StaticSource("yahoo", raw, [])
    official = OfficialAdjustedProvider(official_raw, yahoo, now_fn=lambda: datetime(2026, 4, 1, tzinfo=UTC))
    start, end = raw.index[0].date(), raw.index[-1].date()
    with pytest.raises(DataNotYetPublishedError, match="expected"):
        official.get_daily_bars(RELIANCE, start, end)
    chain = FallbackProvider([official, yahoo], calendars={Market.IN: NSE}, now_fn=lambda: NOW_IN)
    frame = chain.get_daily_bars(RELIANCE, start, end)
    assert frame.attrs["provenance"]["source"] == "yahoo" and frame.index[-1] == raw.index[-1]


@pytest.mark.parametrize("error", [DataUnavailableError("down"), TransientSourceError("timeout")])
def test_official_provider_without_actions_source_refuses(error: Exception) -> None:
    raw = raw_split_frame()
    official = OfficialAdjustedProvider(StaticSource("nse_bhavcopy", raw, None),
                                        StaticSource("yahoo", raw, [], error=error))
    with pytest.raises(DataUnavailableError, match="cannot be adjusted"):
        official.get_daily_bars(RELIANCE, raw.index[0].date(), raw.index[-1].date())
    no_feed = OfficialAdjustedProvider(StaticSource("nse_bhavcopy", raw, None), StaticSource("other", raw, None))
    with pytest.raises(DataUnavailableError, match="no corporate-action feed"):
        no_feed.get_daily_bars(RELIANCE, raw.index[0].date(), raw.index[-1].date())
    assert not official.supports(Market.US)


# ------------------------------------------------------------------ real RELIANCE 2024 bonus (official + Yahoo)


def test_official_reliance_bonus_matches_yahoo_close_convention() -> None:
    """Real bhavcopies around the 1:1 bonus (ex 2024-10-28) + real Yahoo events: official prices adjusted
    with the verified bonus equal Yahoo's split-adjusted closes; the latest bar is the official print."""
    nse = nse_provider(bhav_session())
    yahoo, _ = yahoo_provider(reliance_payload())
    official = OfficialAdjustedProvider(nse, yahoo)
    frame = official.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    yahoo_frame = yahoo.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert list(frame.index) == [pd.Timestamp(d) for d in BHAV_DATES]
    assert list(frame["close"]) == pytest.approx([2679.60 / 2, 2655.70 / 2, 1334.35, 1340.00])
    assert list(frame["close"]) == pytest.approx(list(yahoo_frame["close"].reindex(frame.index)), rel=1e-6)
    assert list(frame["volume"].iloc[:2]) == pytest.approx([11077967 * 2, 9298748 * 2])
    prov = frame.attrs["provenance"]
    assert prov["source"] == "nse_official" and prov["basis"] == BASIS_OFFICIAL_ADJUSTED
    assert prov["sha256"] == frame_sha256(frame)
    assert prov["extra"]["raw_source"] == "nse_bhavcopy" and prov["extra"]["actions_source"] == "yahoo"
    assert prov["extra"]["applied_actions"][0]["kind"] == SPLIT
    assert prov["extra"]["cross_check"]["close_max_rel_gap"] < 1e-6
    assert frame.attrs["corporate_actions"] == [CorporateAction("RELIANCE", date(2024, 10, 28), SPLIT, 2.0, "yahoo")]


def test_gate_cross_checks_official_bars_against_yahoo_and_yahoo_bars_against_bhavcopy() -> None:
    nse = nse_provider(bhav_session())
    yahoo, _ = yahoo_provider(reliance_payload())
    official = OfficialAdjustedProvider(nse, yahoo)
    common = {"calendars": {Market.IN: NSE}, "now_fn": lambda: NOW_IN}
    reference = MarketRouter({Market.IN: SourceAwareReference(nse, {"nse_official": yahoo}, **common)}, **common)
    gate = QualityGatedProvider(FallbackProvider([official, yahoo], **common), reference=reference, **common)
    frame, report = gate.evaluate(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert report.source == "nse_official"
    recon = report.check("reconciliation")
    assert recon.details["reference_source"] == "yahoo" and recon.severity is Severity.PASS
    assert report.check("unexplained_jumps").severity is Severity.PASS  # bonus adjusted away
    broken = OfficialAdjustedProvider(nse, StaticSource("yahoo", frame, [], error=DataUnavailableError("down")))
    yahoo_gate = QualityGatedProvider(FallbackProvider([broken, yahoo], **common), reference=reference, **common)
    _, yreport = yahoo_gate.evaluate(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert yreport.source == "yahoo"
    assert yreport.check("reconciliation").details["reference_source"] == "nse_bhavcopy"
    assert yreport.check("reconciliation").details["split_basis_differences"] == 2


def test_secondary_cross_checks_never_block() -> None:
    nse = nse_provider(bhav_session())
    yahoo, _ = yahoo_provider(reliance_payload())
    official = OfficialAdjustedProvider(nse, yahoo)
    good = official.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    off = good.copy()
    off["close"] = off["close"] * 1.05
    common = {"calendars": {Market.IN: NSE}, "now_fn": lambda: NOW_IN}
    checks = [StaticSource("tiingo", off, None),
              StaticSource("alpaca_data", good, None, error=TransientSourceError("budget"))]
    gate = QualityGatedProvider(official, cross_checks=checks, **common)
    _, report = gate.evaluate(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    _, plain = QualityGatedProvider(official, **common).evaluate(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert [c.name for c in report.failures] == [c.name for c in plain.failures]  # nothing new blocks
    assert report.check("cross_check:tiingo").severity is Severity.WARN
    assert "differ" in report.check("cross_check:tiingo").message
    skipped = report.check("cross_check:alpaca_data")
    assert skipped.severity is Severity.PASS and skipped.details["skipped"]


# ------------------------------------------------------------------ bhavcopy -> CM archive fallback


def test_bhavcopy_missing_file_served_from_udiff_archive() -> None:
    session = bhav_session(**{bhav_name(date(2024, 10, 28)): FakeResponse(404, b"")})
    session.add("BhavCopy_NSE_CM_0_0_0_20241028", FakeResponse(
        200, fixture_bytes("reference/BhavCopy_NSE_CM_0_0_0_20241028_F_0000.csv.zip")))
    http = nse_http(session=session, min_interval=0.0, sleep=lambda _: None)
    archive = NseBhavcopyArchive(http, now_fn=lambda: NOW_IN)
    provider = nse_provider(session)
    provider.archive = archive
    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert list(frame.index) == [pd.Timestamp(d) for d in BHAV_DATES]
    assert frame.loc["2024-10-28", "close"] == pytest.approx(1334.35)
    extra = frame.attrs["provenance"]["extra"]
    assert extra["session_sources"] == {"sec_bhavdata_full": 3, "cm_archive_udiff": 1}
    assert any("CM archive" in n for n in frame.attrs["provenance"]["notes"])
    # Without the archive the session is simply missing (reported), as before.
    plain = nse_provider(bhav_session(**{bhav_name(date(2024, 10, 28)): FakeResponse(404, b"")}))
    assert pd.Timestamp("2024-10-28") not in plain.get_daily_bars(RELIANCE, date(2024, 10, 24),
                                                                  date(2024, 10, 29)).index


def test_compact_index_parses_each_session_once() -> None:
    session = bhav_session()
    provider = nse_provider(session)
    tcs = Instrument("NOSUCHCO", Market.IN, "NSE", "INR")
    provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    calls = len(session.calls)
    provider._sessions.clear()  # full tables are not needed once the compact index has the session
    with pytest.raises(DataUnavailableError):
        provider.get_daily_bars(tcs, date(2024, 10, 24), date(2024, 10, 29))  # not in the trimmed fixture
    assert len(session.calls) == calls
    assert len(provider._index) == len(BHAV_DATES)


def test_yahoo_basis_unchanged_for_fallback() -> None:
    yahoo, _ = yahoo_provider(reliance_payload())
    frame = yahoo.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert frame.attrs["provenance"]["basis"] == BASIS_TOTAL_RETURN
