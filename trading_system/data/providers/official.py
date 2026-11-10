"""Official-first India EOD bars: NSE bhavcopy prices, adjusted only with verified corporate actions.

``OfficialAdjustedProvider`` serves India bars whose prices are the exchange's own (``sec_bhavdata_full``,
with the UDiFF/legacy CM archive as a fallback for missing files) and whose history is back-adjusted
with corporate actions that the official prices confirm:

* ``open/high/low/close`` are split/bonus-adjusted (the convention the frozen research used via Yahoo
  ``Close``), ``volume`` is scaled in shares accordingly, and ``adj_close`` is additionally adjusted for
  cash dividends (CRSP style ``1 - dividend / previous close``). The latest bar is always the unadjusted
  official print, so marks and paper fills use the official price.
* Events come from the ``actions`` source (Yahoo chart events, cached in the bar store); the bhavcopy has
  no event feed. A split/bonus is applied only when ``previous close / ex-date open`` confirms the
  announced ratio (:func:`trading_system.data.nse_archive.adjustment_factors`); an unconfirmed split
  makes this source refuse the instrument (``DataUnavailableError``) so the fallback serves it instead,
  never a half-adjusted series. Dividend amounts stated in post-split shares are restated in the shares
  of their ex-date before use.
* When the event source is unavailable the official prices cannot be adjusted: the instrument fails here
  and the next source in the fallback chain is used (nothing is guessed).
* When the official series does not reach the last completed session (bhavcopy not yet published or
  missing in both archive formats) this source raises ``DataNotYetPublishedError`` so the fallback
  (Yahoo, reconciled against the raw bhavcopy) serves, as before official-first.
* ``corporate_actions`` carries every event up to ``end`` (no lower bound) so the holdings settle step can
  catch up on actions after downtime or a freeze, exactly like the Yahoo store-backed path.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import CalendarMixin, CalendarRegistry
from ..corporate_actions import DIVIDEND, SPLIT, CorporateAction
from ..errors import (
    AccessDeniedError,
    DataNotYetPublishedError,
    DataUnavailableError,
    SchemaError,
    TransientSourceError,
)
from ..frames import BASIS_OFFICIAL_ADJUSTED, Provenance, attach_provenance, frame_sha256
from .base import utc_now

ACTION_SOURCE_ERRORS = (DataUnavailableError, TransientSourceError, AccessDeniedError, SchemaError)


def raw_dividend_amounts(actions: Iterable[CorporateAction]) -> list[CorporateAction]:
    """Restate dividends in the shares of their own ex-date.

    Yahoo (and Tiingo's adjusted feeds) state past dividends per *post-split* share; official prices before
    a later split are per pre-split share, so the amount is multiplied by every later split's ratio.
    """
    actions = list(actions)
    splits = [a for a in actions if a.kind == SPLIT]
    out: list[CorporateAction] = []
    for action in actions:
        if action.kind == DIVIDEND:
            multiplier = math.prod(s.value for s in splits if s.ex_date > action.ex_date)
            out.append(CorporateAction(action.symbol, action.ex_date, DIVIDEND, action.value * multiplier,
                                       action.source))
        else:
            out.append(action)
    return out


def adjust_official_bars(raw: pd.DataFrame, actions: Sequence[CorporateAction],
                         symbol: str = "X") -> tuple[pd.DataFrame, dict[str, Any]]:
    """Back-adjust an unadjusted official bar frame. Returns ``(frame, report)``.

    ``report`` lists ``applied`` and ``rejected`` events (rejected splits mean the frame must not be used).
    """
    from ..nse_archive import adjustment_factors

    first, last = raw.index[0].date(), raw.index[-1].date()
    relevant = [CorporateAction(symbol, a.ex_date, a.kind, a.value, a.source)
                for a in raw_dividend_amounts(actions)
                if a.kind in (SPLIT, DIVIDEND) and first < a.ex_date <= last]
    close = raw[["close"]].rename(columns={"close": symbol})
    open_ = raw[["open"]].rename(columns={"open": symbol})
    splits = adjustment_factors(close, open_, [a for a in relevant if a.kind == SPLIT], include_dividends=False)
    total = adjustment_factors(close, open_, relevant, include_dividends=True)
    split_factor = splits.factor[symbol]
    out = raw.copy()
    for column in ("open", "high", "low", "close"):
        out[column] = raw[column] * split_factor
    out["volume"] = raw["volume"] / split_factor
    out["adj_close"] = raw["close"] * total.factor[symbol]
    out.attrs = dict(raw.attrs)
    rejected_splits = [r for r in splits.rejected if r["kind"] == SPLIT]
    report = {"applied": total.applied, "rejected": total.rejected, "rejected_splits": rejected_splits,
              "split_factor_min": float(split_factor.min()) if len(split_factor) else 1.0}
    return out, report


def _relative_gap(a: pd.Series, b: pd.Series) -> float | None:
    common = a.index.intersection(b.index)
    if len(common) < 2:
        return None
    x, y = a.loc[common].astype(float), b.loc[common].astype(float)
    if not (x.iloc[-1] > 0 and y.iloc[-1] > 0):
        return None
    rel = (x / x.iloc[-1]) / (y / y.iloc[-1]) - 1
    rel = rel[rel.notna()]
    return float(rel.abs().max()) if len(rel) else None


class OfficialAdjustedProvider(CalendarMixin):
    """India primary source: official bhavcopy prices + verified corporate actions (see module docs)."""

    name = "nse_official"

    def __init__(self, raw: Any, actions: Any, *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] | None = None) -> None:
        self.raw = raw
        self.actions = actions
        self.calendars = calendars if calendars is not None else raw.calendars
        self.now_fn: Callable[[], datetime] = now_fn or getattr(raw, "now_fn", None) or utc_now

    def supports(self, market: Any) -> bool:
        return market is Market.IN and bool(self.raw.supports(market))

    def get_daily_bars(self, instrument: Instrument, start: Any, end: Any) -> pd.DataFrame:
        if not self.supports(instrument.market):
            raise DataUnavailableError(f"{self.name} serves only IN.")
        raw = self.raw.get_daily_bars(instrument, start, end)
        complete = [d for d in self.trading_calendar(instrument.market, start, end)
                    if self.is_session_complete(instrument.market, d)]
        if complete and (raw.empty or raw.index[-1].date() < complete[-1]):
            last = raw.index[-1].date() if not raw.empty else None
            raise DataNotYetPublishedError(
                f"{self.name}: official bhavcopy for {instrument.symbol} ends {last}, expected {complete[-1]} "
                "(not yet published / missing); the next source serves")
        raw_prov = dict(raw.attrs.get("provenance", {}))
        source_name = getattr(self.actions, "name", "actions")
        try:
            reference = self.actions.get_daily_bars(instrument, start, end)
        except ACTION_SOURCE_ERRORS as exc:
            raise DataUnavailableError(
                f"{self.name}: corporate actions for {instrument.symbol} unavailable from {source_name} "
                f"({type(exc).__name__}: {exc}); official prices cannot be adjusted") from exc
        actions = reference.attrs.get("corporate_actions")
        if actions is None:
            raise DataUnavailableError(f"{self.name}: {source_name} has no corporate-action feed for "
                                       f"{instrument.symbol}; official prices cannot be adjusted")
        actions = [a for a in actions if isinstance(a, CorporateAction)]
        frame, report = adjust_official_bars(raw, actions, instrument.symbol)
        if report["rejected_splits"]:
            details = "; ".join(f"{r['ex_date']} x{r['value']:g} (observed {r.get('observed_ratio', float('nan')):.4g})"
                                for r in report["rejected_splits"])
            raise DataUnavailableError(f"{self.name}: split(s) for {instrument.symbol} not confirmed by official "
                                       f"prices ({details}); not adjusting")
        notes = [f"official {raw_prov.get('source', 'nse_bhavcopy')} prices; splits/bonuses verified against "
                 f"the ex-date price ratio; dividends from {source_name} (CRSP-style)"]
        notes.extend(n for n in raw_prov.get("notes", []) if "archive" in n or "unavailable" in n)
        if report["rejected"]:
            notes.append(f"{len(report['rejected'])} implausible dividend(s) ignored")
        adj_gap = _relative_gap(frame["adj_close"], reference["adj_close"]) if "adj_close" in reference else None
        close_gap = _relative_gap(frame["close"], reference["close"]) if "close" in reference else None
        extra = {"raw_source": raw_prov.get("source"), "raw_sha256": raw_prov.get("sha256"),
                 "session_sources": (raw_prov.get("extra") or {}).get("session_sources"),
                 "actions_source": reference.attrs.get("provenance", {}).get("source", source_name),
                 "applied_actions": [{k: r[k] for k in ("ex_date", "kind", "value", "trading_day")}
                                     for r in report["applied"]][:50],
                 "rejected_actions": report["rejected"][:20],
                 "cross_check": {"source": source_name, "close_max_rel_gap": close_gap,
                                 "adj_close_max_rel_gap": adj_gap}}
        fetched = raw_prov.get("fetched_at")
        attach_provenance(frame, Provenance(
            source=self.name, fetched_at=datetime.fromisoformat(fetched) if fetched else self.now_fn(),
            sha256=frame_sha256(frame), url=str(raw_prov.get("url", "")), basis=BASIS_OFFICIAL_ADJUSTED,
            notes=tuple(notes), extra=extra),
            symbol=instrument.symbol, market=instrument.market.value,
            corporate_actions=[a for a in actions if a.ex_date <= end],
            rejected_non_session_dates=raw.attrs.get("rejected_non_session_dates", []),
            dropped_unfinished=raw.attrs.get("dropped_unfinished", []))
        return frame

    def get_corporate_actions(self, instrument: Instrument, start: Any, end: Any) -> list[CorporateAction]:
        return list(self.actions.get_corporate_actions(instrument, start, end))
