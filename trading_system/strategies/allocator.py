"""Combine several sleeve strategies into one account-level target list."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Any

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight

from .base import RebalanceSkipped, SleeveStrategy
from .signals import WEIGHT_QUANTUM


@dataclass(frozen=True)
class Sleeve:
    strategy: SleeveStrategy
    allocation: Decimal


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

    * Due when ANY sleeve is due.  When due, ALL sleeves are recomputed with ``compute_targets`` so the combined
      list is complete (the OMS planner liquidates holdings missing from the target list).
    * If any sleeve raises ``RebalanceSkipped`` the whole combined rebalance is skipped (``[]``, no orders), since
      a partial list would liquidate that sleeve; other errors propagate (fail closed).
    * ``last_diagnostics["sleeves"]`` holds each sleeve's diagnostics.
    """

    def __init__(self, strategy_id: str, sleeves: Sequence[tuple[SleeveStrategy, Decimal] | Sleeve]) -> None:
        normalized = [item if isinstance(item, Sleeve) else Sleeve(item[0], Decimal(item[1])) for item in sleeves]
        if not normalized:
            raise ValueError("SleeveAllocator needs at least one sleeve.")
        markets = {sleeve.strategy.market for sleeve in normalized}
        if len(markets) != 1:
            raise ValueError("All sleeves must trade the same market.")
        ids = [sleeve.strategy.strategy_id for sleeve in normalized]
        if len(set(ids)) != len(ids):
            raise ValueError("Sleeve strategy_ids must be unique.")
        if any(sleeve.allocation <= 0 for sleeve in normalized):
            raise ValueError("Sleeve allocations must be positive.")
        total = sum((sleeve.allocation for sleeve in normalized), Decimal(0))
        if total > 1:
            raise ValueError(f"Sleeve allocations sum to {total} > 1.")
        self.strategy_id = strategy_id
        self.market: Market = markets.pop()
        self.sleeves = normalized
        self.last_diagnostics: dict[str, Any] = {}

    def due_sleeves(self, as_of: date, data: MarketDataProvider) -> list[str]:
        return [sleeve.strategy.strategy_id for sleeve in self.sleeves if sleeve.strategy.rebalance_due(as_of, data)]

    def rebalance_due(self, as_of: date, data: MarketDataProvider) -> bool:
        return bool(self.due_sleeves(as_of, data))

    def target_weights(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        due = self.due_sleeves(as_of, data)
        if not due:
            self.last_diagnostics = {"strategy_id": self.strategy_id, "as_of": as_of.isoformat(), "due": False,
                                     "due_sleeves": []}
            return []
        try:
            targets = self.compute_targets(as_of, data)
        except RebalanceSkipped as exc:
            self.last_diagnostics.update({"due": True, "due_sleeves": due, "skipped": str(exc)})
            return []
        self.last_diagnostics.update({"due": True, "due_sleeves": due})
        return targets

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        self.last_diagnostics = {"strategy_id": self.strategy_id, "as_of": as_of.isoformat(),
                                 "allocations": {s.strategy.strategy_id: str(s.allocation) for s in self.sleeves},
                                 "sleeves": {}}
        results: list[tuple[str, Decimal, Sequence[TargetWeight]]] = []
        for sleeve in self.sleeves:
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
        return combine_sleeves(self.strategy_id, results)
