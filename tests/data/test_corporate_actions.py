from datetime import date
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from data_testkit import make_bars

from trading_system.data.corporate_actions import (
    DIVIDEND,
    SPLIT,
    CorporateAction,
    actions_frame,
    adjust_verified_splits,
    back_adjusted_close,
    cumulative_split_multiplier,
    parse_yahoo_events,
)

IST = ZoneInfo("Asia/Kolkata")
DATES = ["2024-10-23", "2024-10-24", "2024-10-25", "2024-10-28", "2024-10-29"]


def split(day: str, value: float = 2.0) -> CorporateAction:
    return CorporateAction("X", date.fromisoformat(day), SPLIT, value, "test")


def test_parse_yahoo_events_maps_epoch_to_exchange_date():
    events = {"splits": {"1730087100": {"date": 1730087100, "numerator": 2.0, "denominator": 1.0}},
              "dividends": {"1": {"date": 1729741500, "amount": 10.0}, "2": {"date": 1729741500, "amount": 0}}}
    actions = parse_yahoo_events("RELIANCE", events, IST)
    assert [(a.kind, a.ex_date, a.value) for a in actions] == [
        (DIVIDEND, date(2024, 10, 24), 10.0), (SPLIT, date(2024, 10, 28), 2.0)]
    assert actions[1].price_factor == 0.5
    assert parse_yahoo_events("X", None, IST) == []
    with pytest.raises(ValueError):
        _ = actions[0].price_factor


def test_reverse_split_and_multiplier():
    reverse = split("2024-10-28", 0.1)
    assert reverse.price_factor == pytest.approx(10.0)
    actions = [split("2024-10-25"), split("2024-10-28", 3.0)]
    assert cumulative_split_multiplier(actions, date(2024, 10, 24), date(2024, 10, 29)) == 6.0
    assert cumulative_split_multiplier(actions, date(2024, 10, 25), date(2024, 10, 29)) == 3.0


def test_adjust_verified_splits_corrects_only_matching_unadjusted_jump():
    raw = make_bars(DATES, [2700, 2710, 2720, 1355, 1360], opens=[2690, 2705, 2715, 1350, 1356])
    fixed, corrections = adjust_verified_splits(raw, [split("2024-10-28")])
    assert len(corrections) == 1 and corrections[0]["price_factor"] == 0.5
    assert fixed["close"].tolist()[:3] == [1350, 1355, 1360]
    assert fixed.loc["2024-10-24", "volume"] == raw.loc["2024-10-24", "volume"] * 2
    assert corrections[0]["adj_close"] == "adjusted"
    # Already adjusted series: nothing changes.
    adjusted, none = adjust_verified_splits(fixed, [split("2024-10-28")])
    assert none == [] and adjusted["close"].equals(fixed["close"])
    # A 2:1 split that does not match the observed gap is not "corrected".
    gap = make_bars(DATES, [2700, 2710, 2720, 2400, 2410])
    unchanged, none = adjust_verified_splits(gap, [split("2024-10-28")])
    assert none == [] and unchanged["close"].equals(gap["close"])
    # Small ratios (e.g. 5:4) are never guessed.
    _, none = adjust_verified_splits(raw, [split("2024-10-28", 1.25)])
    assert none == []


def test_back_adjusted_close_dividend_and_split():
    close = pd.Series([100.0, 100.0, 98.0, 98.0], index=pd.DatetimeIndex(DATES[:4]))
    div = CorporateAction("X", date(2024, 10, 25), DIVIDEND, 2.0, "t")
    adjusted = back_adjusted_close(close, [div], apply_splits=False)
    assert adjusted.iloc[-1] == 98.0 and adjusted.iloc[2] == 98.0
    assert adjusted.iloc[0] == pytest.approx(98.0)  # 100 * (1 - 2/100)
    raw = pd.Series([200.0, 202.0, 101.0, 102.0], index=pd.DatetimeIndex(DATES[:4]))
    with_split = back_adjusted_close(raw, [split("2024-10-25")], apply_splits=True)
    assert with_split.tolist() == [100.0, 101.0, 101.0, 102.0]
    assert back_adjusted_close(raw, [split("2024-10-25")], apply_splits=False).equals(raw)


def test_actions_frame():
    frame = actions_frame([split("2024-10-28")])
    assert list(frame.columns) == ["symbol", "ex_date", "kind", "value", "source"]
    assert actions_frame([]).empty
