"""Regression: official sessions that the data source never published must not void the lookback."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from trading_system.strategies.base import PriceWindow


def test_unpublished_special_session_is_dropped_from_the_window_index() -> None:
    sessions = [date(2026, 1, 26) + timedelta(days=i) for i in range(10)]
    special = date(2026, 2, 1)  # e.g. NSE Sunday Budget session absent from Yahoo
    assert special in sessions
    published = [pd.Timestamp(d) for d in sessions if d != special]
    frame = pd.DataFrame({"close": range(len(published))}, index=pd.DatetimeIndex(published, name="date"))
    partial = frame.drop(pd.Timestamp(date(2026, 1, 28)))
    window = PriceWindow(sessions[-1], sessions, {"A": frame, "B": partial})
    assert pd.Timestamp(special) not in window.index
    matrix = window.matrix("close", ["A", "B"])
    assert matrix["A"].notna().all()  # complete despite the unpublished session
    assert matrix["B"].isna().sum() == 1  # a genuinely missing bar still counts as missing
