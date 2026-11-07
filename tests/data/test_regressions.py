"""Regression tests for issues found during review of the data layer."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from data_testkit import make_bars, utc
from trading_system.core.models import Instrument, Market
from trading_system.data.calendars import NSECalendar, USCalendar
from trading_system.data.errors import DataQualityError
from trading_system.data.frames import BASIS_UNADJUSTED
from trading_system.data.providers import BaseProvider, FetchResult, StoreBackedProvider
from trading_system.data.quality import QualityGatedProvider, QualityPolicy, Severity, check_bars
from trading_system.data.store import BarStore

NSE = NSECalendar.bundled()
CALENDARS = {Market.IN: NSE, Market.US: USCalendar()}
NOW = utc(2026, 11, 7, 10)
RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")


class Unadjusted(BaseProvider):
    name = "raw"

    def __init__(self, truth: pd.DataFrame, now=NOW) -> None:
        super().__init__(calendars=CALENDARS, now_fn=lambda: now)
        self.truth = truth
        self.calls: list[tuple[date, date]] = []

    def _fetch(self, instrument, start, end):
        self.calls.append((start, end))
        frame = self.truth.loc[(self.truth.index >= pd.Timestamp(start)) & (self.truth.index <= pd.Timestamp(end))]
        return FetchResult(frame.copy(), "https://fake/raw", NOW, BASIS_UNADJUSTED, actions=None)


def sessions(n: int) -> list[date]:
    return NSE.sessions(date(2026, 1, 1), date(2026, 11, 6))[-n:]


def test_default_policy_catches_unadjusted_two_for_one_split():
    days = sessions(10)
    closes = [200.0] * 5 + [100.0] * 5
    report = check_bars(make_bars(days, closes), market=Market.IN, symbol="X", calendar=NSE, now=NOW)
    assert report.check("unexplained_jumps").severity is Severity.FAIL


def test_store_backed_keeps_no_feed_as_none(tmp_path):
    truth = make_bars(sessions(30), [100.0 + i for i in range(30)])
    provider = StoreBackedProvider(Unadjusted(truth), BarStore(":memory:"))
    frame = provider.get_daily_bars(RELIANCE, sessions(30)[0], date(2026, 11, 6))
    assert frame.attrs["corporate_actions"] is None
    assert frame.attrs["provenance"]["basis"] == BASIS_UNADJUSTED


def test_nan_in_overlap_does_not_force_full_refetch():
    days = NSE.sessions(date(2026, 9, 1), date(2026, 11, 12))
    closes = [100.0 + i for i in range(len(days))]
    truth = make_bars(days, closes)
    truth.loc[pd.Timestamp("2026-11-05"), "volume"] = np.nan
    truth.loc[pd.Timestamp("2026-11-04"), ["close", "adj_close"]] = np.nan
    upstream = Unadjusted(truth)
    cached = StoreBackedProvider(upstream, BarStore(":memory:"))
    cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 6))
    upstream.now_fn = lambda: utc(2026, 11, 12, 12)
    cached.now_fn = upstream.now_fn
    log = cached.update(RELIANCE, date(2026, 9, 1), date(2026, 11, 12))
    assert any(entry.startswith("incremental") for entry in log), log
    assert upstream.calls[-1][0] > date(2026, 10, 1)


def test_block_on_warn_error_message_names_warnings():
    days = sessions(30)
    frame = make_bars(days, [100.0] * 30)
    frame.iloc[-7:-1, frame.columns.get_loc("volume")] = 0.0  # flat zero-volume run, not trailing -> WARN
    report = check_bars(frame, market=Market.IN, symbol="X", calendar=NSE, now=NOW,
                        policy=QualityPolicy(block_on_warn=True))
    assert report.passed and not report.tradeable
    with pytest.raises(DataQualityError, match=r"blocked on warnings for IN:X .*stale_prices"):
        report.raise_if_untradeable()


def test_gate_reports_calendar_gaps_instead_of_crashing():
    old = pd.bdate_range("2023-06-01", "2023-06-30")
    frame = make_bars(old, [100.0] * len(old))

    class Fixed:
        calendars = CALENDARS
        now_fn = staticmethod(lambda: NOW)
        name = "fixed"

        def get_daily_bars(self, instrument, start, end):
            return frame.copy()

    gate = QualityGatedProvider(Fixed(), reference=Fixed())
    _, report = gate.evaluate(RELIANCE, date(2023, 6, 1), date(2023, 6, 30))
    assert not report.passed and report.check("calendar").severity is Severity.FAIL
    with pytest.raises(DataQualityError):
        gate.get_daily_bars(RELIANCE, date(2023, 6, 1), date(2023, 6, 30))
