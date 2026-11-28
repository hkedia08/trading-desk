"""Per-sleeve incumbent resolution and sleeve lineage across strategy changeovers.

Isolates each sleeve's incumbents by intersecting the latest persisted ``sleeve_targets`` breakdown in
``ops.sqlite`` with live broker holdings (following official NSE symbol renames), so multiple concurrent
stock sleeves never distort each other's rank-buffer hysteresis.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from trading_system.core.models import Market
from trading_system.data.symbol_changes import rename_chain

from .config import SleeveConfig

log = logging.getLogger("trading_system.app.incumbents")

STOCK_STRATEGIES = frozenset({"in_momentum", "in_momentum_v1", "in_low_vol", "us_core_satellite"})
# Lineage for incumbent continuity when a sleeve is upgraded at a scheduled changeover.
SLEEVE_PREDECESSORS: dict[str, str] = {"in_momentum_v1": "in_momentum"}


def latest_sleeve_targets(state_db: Path, market: Market, mode: str,
                          before: date | None = None) -> tuple[date, dict[str, set[str]]] | None:
    """Most recent succeeded, non-dry-run daily run's per-sleeve target symbols (for incumbent isolation)."""
    if not Path(state_db).exists():
        return None
    from trading_system.ops.state import StateStore

    try:
        runs = StateStore(state_db, read_only=True).succeeded_runs(
            "daily", market.value, mode, before=before)
    except Exception as exc:
        log.warning("sleeve incumbents: run history unavailable (%s); falling back to account holdings", exc)
        return None
    for run in runs:
        if not run.session_date or run.summary.get("dry_run"):
            continue
        session = date.fromisoformat(run.session_date)
        if before is not None and session >= before:
            continue
        raw = run.summary.get("sleeve_targets")
        if isinstance(raw, Mapping) and raw:
            parsed = {str(k): {str(s) for s in v} for k, v in raw.items()
                      if isinstance(v, list | tuple | set)}
            if parsed:
                return session, parsed
    return None


class SleeveIncumbentResolver:
    """Resolve live held symbols belonging to each sleeve using persisted sleeve target breakdowns."""

    def __init__(self, *, state_db: Path, market: Market, mode: str, sleeves: Sequence[SleeveConfig],
                 held: Callable[[], set[str]], changes: Callable[[], Sequence[Any]],
                 clock: Callable[[], datetime], session_date: date | None) -> None:
        self._state_db = state_db
        self._market = market
        self._mode = mode
        self._sleeves = sleeves
        self._held = held
        self._changes = changes
        self._clock = clock
        self._session_date = session_date
        self._prior_loaded = False
        self._prior: tuple[date, dict[str, set[str]]] | None = None

    def prior_targets(self) -> tuple[date, dict[str, set[str]]] | None:
        if not self._prior_loaded:
            self._prior = latest_sleeve_targets(self._state_db, self._market, self._mode, self._session_date)
            self._prior_loaded = True
        return self._prior

    def is_new_stock_sleeve_at_changeover(self, sleeve_cfg: SleeveConfig) -> bool:
        if sleeve_cfg.strategy not in STOCK_STRATEGIES or sleeve_cfg.effective_from is None:
            return False
        if sleeve_cfg.strategy in SLEEVE_PREDECESSORS:
            return False
        if self._session_date is not None and self._session_date > sleeve_cfg.effective_from:
            return False
        return any(
            other.strategy in STOCK_STRATEGIES
            and (other.effective_from is None or other.effective_from < sleeve_cfg.effective_from)
            for other in self._sleeves
        )

    def resolve(self, sleeve_cfg: SleeveConfig) -> set[str]:
        account_held = self._held()
        if not account_held:
            return set()
        prior = self.prior_targets()
        if prior is None:
            return set() if self.is_new_stock_sleeve_at_changeover(sleeve_cfg) else account_held
        prior_date, by_sleeve = prior
        name = sleeve_cfg.strategy
        predecessor = SLEEVE_PREDECESSORS.get(name)
        symbols = by_sleeve.get(name)
        if symbols is None and predecessor is not None:
            symbols = by_sleeve.get(predecessor)
        if symbols is None:
            return set()
        matched = set(symbols) & account_held
        unmatched = set(symbols) - matched
        if unmatched:
            changes = self._changes()
            if changes:
                upto = self._session_date or self._clock().date()
                for old in unmatched:
                    chain = rename_chain(changes, old, after=prior_date, upto=upto)
                    if chain and chain[-1].new in account_held:
                        matched.add(chain[-1].new)
        return matched

    def for_sleeve(self, sleeve_cfg: SleeveConfig) -> Callable[[], set[str]]:
        return lambda: self.resolve(sleeve_cfg)
