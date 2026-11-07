"""Corporate actions from free sources and the adjustment arithmetic built on them.

Free-data coverage is partial: Yahoo chart ``events`` give splits and cash
dividends (no rights issues, spin-offs, mergers or symbol changes); NSE's
corporate-action API needs browser cookies and is intentionally not scraped;
Stooq gives no events. Gaps are documented in ``docs/data.md``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

SPLIT = "split"
DIVIDEND = "dividend"


@dataclass(frozen=True)
class CorporateAction:
    symbol: str
    ex_date: date
    kind: str      # SPLIT | DIVIDEND
    value: float   # SPLIT: shares after / shares before (2.0 = 2-for-1, 0.1 = 1-for-10). DIVIDEND: cash per share.
    source: str

    @property
    def price_factor(self) -> float:
        """Multiplier applied to pre-ex-date prices for a split (1 / share multiplier)."""
        if self.kind != SPLIT:
            raise ValueError("price_factor is defined for splits only.")
        return 1.0 / self.value


def _exchange_date(timestamp: Any, tz: ZoneInfo) -> date:
    return pd.Timestamp(int(timestamp), unit="s", tz="UTC").tz_convert(tz).date()


def parse_yahoo_events(symbol: str, events: Mapping[str, Any] | None, tz: ZoneInfo,
                       source: str = "yahoo") -> list[CorporateAction]:
    """Parse Yahoo chart ``events`` (``splits``/``dividends`` keyed by epoch seconds)."""
    actions: list[CorporateAction] = []
    for row in (events or {}).get("splits", {}).values():
        numerator, denominator = float(row["numerator"]), float(row["denominator"])
        if numerator > 0 and denominator > 0 and numerator != denominator:
            actions.append(CorporateAction(symbol, _exchange_date(row["date"], tz), SPLIT,
                                           numerator / denominator, source))
    for row in (events or {}).get("dividends", {}).values():
        amount = float(row["amount"])
        if amount > 0:
            actions.append(CorporateAction(symbol, _exchange_date(row["date"], tz), DIVIDEND, amount, source))
    return sorted(actions, key=lambda action: (action.ex_date, action.kind))


def splits_only(actions: Iterable[CorporateAction]) -> list[CorporateAction]:
    return [action for action in actions if action.kind == SPLIT]


def cumulative_split_multiplier(actions: Iterable[CorporateAction], after: date, upto: date) -> float:
    """Product of share multipliers for splits with ``after < ex_date <= upto``."""
    product = 1.0
    for action in splits_only(actions):
        if after < action.ex_date <= upto:
            product *= action.value
    return product


def adjust_verified_splits(frame: pd.DataFrame,
                           actions: Iterable[CorporateAction]) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Back-adjust only split-date jumps that match the announced ratio (research-proven rule).

    A provider usually back-adjusts splits already, in which case the observed
    open/previous-close ratio is near one and nothing changes. Ordinary market
    gaps are never "corrected"; only ratios >= 2 or <= 0.5 within +/-30% of the
    expected factor are treated as unadjusted splits.
    """
    out = frame.copy()
    corrections: list[dict[str, Any]] = []
    for action in sorted(splits_only(actions), key=lambda a: a.ex_date):
        stamp = pd.Timestamp(action.ex_date)
        if stamp not in out.index:
            continue
        position = out.index.get_loc(stamp)
        if not isinstance(position, int) or position == 0:
            continue
        expected = action.price_factor
        previous_close = float(out["close"].iloc[position - 1])
        if previous_close <= 0:
            continue
        observed = float(out["open"].iloc[position]) / previous_close
        if not (expected >= 2 or expected <= 0.5) or not 0.7 <= observed / expected <= 1.3:
            continue
        before = out.index < stamp
        out.loc[before, ["open", "high", "low", "close"]] *= expected
        out.loc[before, "volume"] /= expected
        adj_note = "unchanged"
        if "adj_close" in out.columns:
            previous_adj = float(frame["adj_close"].iloc[position - 1])
            if previous_adj > 0:
                adj_ratio = float(frame["adj_close"].iloc[position]) / previous_adj
                if 0.7 <= adj_ratio / expected <= 1.3:
                    out.loc[before, "adj_close"] *= expected
                    adj_note = "adjusted"
        corrections.append({"date": str(action.ex_date), "price_factor": expected,
                            "observed_open_ratio": observed, "adj_close": adj_note})
    out.attrs = dict(frame.attrs)
    return out, corrections


def back_adjusted_close(close: pd.Series, actions: Iterable[CorporateAction], *,
                        apply_splits: bool) -> pd.Series:
    """CRSP-style total-return adjustment of a raw close series (last value equals last close).

    Dividends use ``1 - dividend / previous close`` on the ex-date. Set
    ``apply_splits`` False when ``close`` is already split-adjusted (Yahoo).
    """
    close = close.astype("float64")
    factors = pd.Series(1.0, index=close.index)
    for action in actions:
        stamp = pd.Timestamp(action.ex_date)
        if stamp not in close.index:
            continue
        position = close.index.get_loc(stamp)
        if not isinstance(position, int) or position == 0:
            continue
        if action.kind == DIVIDEND:
            previous = float(close.iloc[position - 1])
            if previous > 0 and action.value < previous:
                factors.iloc[position - 1] *= 1 - action.value / previous
        elif action.kind == SPLIT and apply_splits:
            factors.iloc[position - 1] *= action.price_factor
    cumulative = factors.iloc[::-1].cumprod().iloc[::-1]
    return close * cumulative


def actions_frame(actions: Iterable[CorporateAction]) -> pd.DataFrame:
    rows = [{"symbol": a.symbol, "ex_date": pd.Timestamp(a.ex_date), "kind": a.kind,
             "value": a.value, "source": a.source} for a in actions]
    return pd.DataFrame(rows, columns=["symbol", "ex_date", "kind", "value", "source"])
