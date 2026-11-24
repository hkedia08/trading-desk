"""Combine several sleeve strategies into one account-level target list."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Any

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight

from .base import RebalanceSkipped, SleeveStrategy, _as_date
from .signals import WEIGHT_QUANTUM, last_day_of_month, month_end_signal


@dataclass(frozen=True)
class Sleeve:
    """A strategy at an allocation, optionally only for signal sessions in ``[effective_from, effective_until)``.

    Dated sleeves let a market switch its sleeve mix at one scheduled month-end rebalance (the *changeover*)
    while every earlier session behaves exactly as before; see ``SleeveAllocator``.
    """

    strategy: SleeveStrategy
    allocation: Decimal
    effective_from: date | None = None    # first signal session the sleeve is active (inclusive)
    effective_until: date | None = None   # first signal session it is no longer active (exclusive)

    def active_on(self, as_of: date) -> bool:
        return ((self.effective_from is None or as_of >= self.effective_from)
                and (self.effective_until is None or as_of < self.effective_until))


def schedule_segments(entries: Sequence[tuple[str, Decimal, date | None, date | None]]
                      ) -> list[tuple[date | None, list[int]]]:
    """Validate a dated sleeve list ``(name, allocation, effective_from, effective_until)``.

    Returns ``(segment start, indices of the active entries)`` for every period between consecutive
    changeover dates (the first segment starts at ``None`` = the beginning of time).  Every segment must have
    at least one sleeve, unique names, positive allocations summing to <= 1.  Raises ``ValueError``.
    """
    for name, allocation, start, end in entries:
        if allocation <= 0:
            raise ValueError(f"Sleeve {name} allocation must be positive.")
        if start is not None and end is not None and start >= end:
            raise ValueError(f"Sleeve {name}: effective_from {start} must be before effective_until {end}.")
    changeovers = sorted({day for _, _, start, end in entries for day in (start, end) if day is not None})
    segments: list[tuple[date | None, list[int]]] = []
    for start in [None, *changeovers]:
        active = [i for i, (_, _, lo, hi) in enumerate(entries)
                  if (lo is None or (start is not None and start >= lo))
                  and (hi is None or start is None or start < hi)]
        label = "before the first changeover" if start is None else f"from {start}"
        names = [entries[i][0] for i in active]
        if not active:
            raise ValueError(f"No sleeve is active {label}.")
        if len(set(names)) != len(names):
            raise ValueError(f"Sleeve strategy_ids must be unique (active {label}: {names}).")
        total = sum((entries[i][1] for i in active), Decimal(0))
        if total > 1:
            raise ValueError(f"Sleeve allocations sum to {total} > 1 (active {label}).")
        segments.append((start, active))
    return segments


def combine_sleeves(strategy_id: str, sleeve_targets: Sequence[tuple[str, Decimal, Sequence[TargetWeight]]]
                    ) -> list[TargetWeight]:
    """Merge ``(sleeve_id, allocation, targets)`` into one list: weight = sum(allocation x sleeve weight).

    Each product is truncated to 1e-10 (ROUND_DOWN), so with allocations summing to <= 1 and each sleeve
    summing to <= 1 the combined weights sum to <= 1.  All sleeves must share one signal date, and a symbol must
    map to the same ``Instrument`` in every sleeve.
    """
    total_allocation = sum((allocation for _, allocation, _ in sleeve_targets), Decimal(0))
    if total_allocation > 1:
        raise ValueError(f"Sleeve allocations sum to {total_allocation} > 1.")
    signal_dates = {target.as_of for _, _, targets in sleeve_targets for target in targets}
    if len(signal_dates) > 1:
        raise ValueError(f"Sleeves disagree on the signal date: {sorted(signal_dates)}.")
    instruments: dict[str, Instrument] = {}
    weights: dict[str, Decimal] = {}
    parts: dict[str, list[str]] = {}
    for sleeve_id, allocation, targets in sleeve_targets:
        if allocation <= 0:
            raise ValueError(f"Sleeve {sleeve_id} allocation must be positive.")
        sleeve_sum = sum((target.weight for target in targets), Decimal(0))
        if sleeve_sum > 1:
            raise ValueError(f"Sleeve {sleeve_id} weights sum to {sleeve_sum} > 1.")
        for target in targets:
            symbol = target.instrument.symbol
            known = instruments.setdefault(symbol, target.instrument)
            if known != target.instrument:
                raise ValueError(f"Sleeves disagree on the instrument for {symbol}: {known} vs {target.instrument}.")
            contribution = (allocation * target.weight).quantize(WEIGHT_QUANTUM, rounding=ROUND_DOWN)
            weights[symbol] = weights.get(symbol, Decimal(0)) + contribution
            parts.setdefault(symbol, []).append(f"{sleeve_id} {allocation}x{target.weight.normalize()}")
    if not weights:
        return []
    as_of = next(iter(signal_dates))
    return [TargetWeight(strategy_id=strategy_id, instrument=instruments[symbol], weight=weight, as_of=as_of,
                         reason="sleeves: " + "; ".join(parts[symbol]))
            for symbol, weight in weights.items() if weight > 0]


class SleeveAllocator:
    """A core ``Strategy`` built from sleeves, e.g. ``IN-core`` = 50% momentum + 30% ETF + 20% NIFTYBEES.

    * Due when ANY active sleeve is due.  When due, ALL active sleeves are recomputed with ``compute_targets`` so
      the combined list is complete (the OMS planner liquidates holdings missing from the target list).
    * If any sleeve raises ``RebalanceSkipped`` the whole combined rebalance is skipped (``[]``, no orders), since
      a partial list would liquidate that sleeve; other errors propagate (fail closed).
    * ``last_diagnostics["sleeves"]`` holds each sleeve's diagnostics.

    Scheduled sleeve mix (dated ``Sleeve``s): on a signal session ``as_of`` only the sleeves active on ``as_of``
    exist, so sessions before a changeover behave exactly as without the new sleeves (in particular a new sleeve
    can never trigger its initial-build rule early).  A changeover date must be the last session of its month on
    the market calendar (the month-end rebalance); this is checked on every session of that month and a
    mismatch raises ``ValueError`` (fail closed: no orders).  On the changeover session the combined rebalance
    is due even if no new sleeve is, so the account moves to the new mix at that month-end (retired sleeves'
    holdings are liquidated by the planner because they are no longer in the target list).
    """

    def __init__(self, strategy_id: str, sleeves: Sequence[tuple[SleeveStrategy, Decimal] | Sleeve]) -> None:
        normalized = [item if isinstance(item, Sleeve) else Sleeve(item[0], Decimal(item[1])) for item in sleeves]
        if not normalized:
            raise ValueError("SleeveAllocator needs at least one sleeve.")
        markets = {sleeve.strategy.market for sleeve in normalized}
        if len(markets) != 1:
            raise ValueError("All sleeves must trade the same market.")
        segments = schedule_segments([(s.strategy.strategy_id, s.allocation, s.effective_from, s.effective_until)
                                      for s in normalized])
        self.strategy_id = strategy_id
        self.market: Market = markets.pop()
        self.sleeves = normalized
        self.changeovers: list[date] = [start for start, _ in segments if start is not None]
        self.last_diagnostics: dict[str, Any] = {}

    def active_sleeves(self, as_of: date) -> list[Sleeve]:
        return [sleeve for sleeve in self.sleeves if sleeve.active_on(as_of)]

    def check_changeovers(self, as_of: date, data: MarketDataProvider) -> None:
        """Every changeover in ``as_of``'s month must be the last session of that month (else ``ValueError``)."""
        for day in self.changeovers:
            if (day.year, day.month) != (as_of.year, as_of.month):
                continue
            sessions = [_as_date(d) for d in data.trading_calendar(self.market, day, last_day_of_month(day))]
            if not month_end_signal(day, sessions):
                last = max(sessions) if sessions else None
                raise ValueError(
                    f"{self.strategy_id}: sleeve changeover {day} is not the last {self.market.value} session of "
                    f"its month (last session: {last}); refusing to trade. Move effective_from/effective_until "
                    "to the month-end signal session.")

    def due_sleeves(self, as_of: date, data: MarketDataProvider) -> list[str]:
        return [sleeve.strategy.strategy_id for sleeve in self.active_sleeves(as_of)
                if sleeve.strategy.rebalance_due(as_of, data)]

    def rebalance_due(self, as_of: date, data: MarketDataProvider) -> bool:
        self.check_changeovers(as_of, data)
        return as_of in self.changeovers or bool(self.due_sleeves(as_of, data))

    def target_weights(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        self.check_changeovers(as_of, data)
        changeover = as_of in self.changeovers
        due = self.due_sleeves(as_of, data)
        if not due and not changeover:
            self.last_diagnostics = {"strategy_id": self.strategy_id, "as_of": as_of.isoformat(), "due": False,
                                     "due_sleeves": [], **self._regime(as_of)}
            return []
        extra = {"due": True, "due_sleeves": due, **({"changeover": True} if changeover else {})}
        try:
            targets = self.compute_targets(as_of, data)
        except RebalanceSkipped as exc:
            self.last_diagnostics.update({**extra, "skipped": str(exc)})
            return []
        self.last_diagnostics.update(extra)
        return targets

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        active = self.active_sleeves(as_of)
        self.last_diagnostics = {"strategy_id": self.strategy_id, "as_of": as_of.isoformat(),
                                 "allocations": {s.strategy.strategy_id: str(s.allocation) for s in active},
                                 **self._regime(as_of), "sleeves": {}}
        results: list[tuple[str, Decimal, Sequence[TargetWeight]]] = []
        for sleeve in active:
            sleeve_id = sleeve.strategy.strategy_id
            try:
                targets = sleeve.strategy.compute_targets(as_of, data)
            except RebalanceSkipped as exc:
                self.last_diagnostics["sleeves"][sleeve_id] = {**sleeve.strategy.last_diagnostics,
                                                               "skipped": str(exc)}
                raise RebalanceSkipped(f"Sleeve {sleeve_id} skipped: {exc}") from exc
            except Exception as exc:
                self.last_diagnostics["sleeves"][sleeve_id] = {**sleeve.strategy.last_diagnostics,
                                                               "error": f"{type(exc).__name__}: {exc}"}
                raise
            self.last_diagnostics["sleeves"][sleeve_id] = dict(sleeve.strategy.last_diagnostics)
            results.append((sleeve_id, sleeve.allocation, targets))
        self.last_diagnostics["sleeve_targets"] = {
            sleeve_id: sorted({target.instrument.symbol for target in targets})
            for sleeve_id, _, targets in results
        }
        return combine_sleeves(self.strategy_id, results)

    def _regime(self, as_of: date) -> dict[str, Any]:
        """Which dated sleeve mix is active (only reported when the allocator has a schedule)."""
        if not self.changeovers:
            return {}
        start = max((day for day in self.changeovers if day <= as_of), default=None)
        end = min((day for day in self.changeovers if day > as_of), default=None)
        return {"regime": {"effective_from": start.isoformat() if start else None,
                           "effective_until": end.isoformat() if end else None,
                           "sleeves": {s.strategy.strategy_id: str(s.allocation) for s in self.active_sleeves(as_of)}}}
