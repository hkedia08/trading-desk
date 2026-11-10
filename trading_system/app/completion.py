"""Complete a rebalance whose targets were skipped only because whole shares were required.

When fractional shares are switched on for a market, the targets the latest rebalance had to skip
("below one lot ...; whole shares only") would otherwise wait for the next month-end rebalance: the
sleeve strategies are not due in between (they hold their incumbents). :class:`FractionalCompletion`
wraps the market's strategy (the sleeve allocator) and, on a session where the strategy produces no
targets, re-emits exactly those skipped targets - same weights, taken from the latest planning run's
persisted ``skipped_targets`` - as buy-only *completion* targets. The strategies, weights and research
parameters are unchanged; this only finishes executing the target portfolio that was already decided.

Safety rules (any doubt => no completion targets, i.e. the old behaviour):

* only when the planner trades fractional shares, and only the latest succeeded daily run that planned
  targets (a newer plan supersedes older skips), at most ``max_age_days`` old;
* only skips whose reason is the whole-share rule; never symbols already held; never a symbol whose
  completion order already ended unfilled (rejected/cancelled/expired - no daily retry loop);
* the planner sees completion targets (reason prefix :data:`COMPLETION_PREFIX`) and plans them buy-only
  without liquidating anything (:class:`trading_system.app.execution.OmsPlanner`).

An interrupted or re-run session reproduces the same deterministic order ids, so nothing is sent twice.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight

log = logging.getLogger("trading_system.app.completion")

COMPLETION_PREFIX = "completion:"
WHOLE_SHARE_MARKERS = ("whole shares only",)
DEFAULT_MAX_AGE_DAYS = 14

# (plan session date, skipped-target rows as persisted in the run summary)
PlanSkips = tuple[date, Sequence[Mapping[str, Any]]]


def is_completion(targets: Sequence[TargetWeight]) -> bool:
    return bool(targets) and all(t.reason.startswith(COMPLETION_PREFIX) for t in targets)


def latest_plan_skips(store: Any, market: Market, mode: str, before: date) -> PlanSkips | None:
    """Skipped targets of the latest succeeded daily run (session < ``before``) that planned targets."""
    for run in store.recent_runs(200, market=market.value, kind="daily", include_skipped=False):
        if run.status != "succeeded" or run.mode != mode or not run.session_date:
            continue
        session = date.fromisoformat(run.session_date)
        if session >= before or not int(run.summary.get("targets") or 0):
            continue
        return session, list(run.summary.get("skipped_targets") or [])
    return None


class FractionalCompletion:
    """Core ``Strategy`` wrapper: the inner strategy's targets, else completion targets (see module doc)."""

    def __init__(self, inner: Any, *, enabled: bool, plan_skips: Callable[[date], PlanSkips | None],
                 held: Callable[[], set[str]], instrument: Callable[[str], Instrument],
                 failed_since: Callable[[date], Mapping[str, str]] | None = None,
                 max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> None:
        self.inner = inner
        self.strategy_id: str = inner.strategy_id
        self.market: Market = inner.market
        self.enabled = enabled
        self._plan_skips, self._held, self._instrument = plan_skips, held, instrument
        self._failed_since = failed_since
        self.max_age_days = max_age_days
        self.completion: dict[str, Any] | None = None

    @property
    def last_diagnostics(self) -> dict[str, Any]:
        diag = dict(getattr(self.inner, "last_diagnostics", None) or {})
        if self.completion is not None:
            diag["completion"] = self.completion
        return diag

    def rebalance_due(self, as_of: date, data: MarketDataProvider) -> bool:
        return bool(self.inner.rebalance_due(as_of, data))

    def target_weights(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        self.completion = None
        targets = list(self.inner.target_weights(as_of, data))
        inner_diag = dict(getattr(self.inner, "last_diagnostics", None) or {})
        if targets or not self.enabled or inner_diag.get("due") or inner_diag.get("skipped"):
            return targets  # a real (or deliberately skipped) rebalance always wins
        try:
            found = self._plan_skips(as_of)
        except Exception as exc:  # no history => no completion (fail safe: no extra orders)
            log.warning("completion: run history unavailable: %s", exc)
            self.completion = {"error": f"run history unavailable: {exc}"}
            return []
        if found is None:
            return []
        plan_date, rows = found
        age = (as_of - plan_date).days
        if age > self.max_age_days:
            self.completion = {"plan_date": plan_date.isoformat(), "ignored": f"plan is {age} days old"}
            return []
        held = self._held()
        failed = dict(self._failed_since(plan_date)) if self._failed_since is not None else {}
        out: list[TargetWeight] = []
        excluded: dict[str, str] = {}
        for row in rows:
            symbol, reason = str(row.get("symbol") or ""), str(row.get("reason") or "")
            if not symbol or not any(m in reason for m in WHOLE_SHARE_MARKERS):
                continue
            try:
                weight = Decimal(str(row.get("target_weight")))
            except (InvalidOperation, ValueError):
                excluded[symbol] = "no target weight recorded"
                continue
            if not weight.is_finite() or weight <= 0:
                excluded[symbol] = "no positive target weight"
                continue
            if symbol in held or symbol in {t.instrument.symbol for t in out}:
                excluded[symbol] = "already held"
                continue
            if symbol in failed:
                excluded[symbol] = f"completion order already {failed[symbol]}; not retried"
                continue
            out.append(TargetWeight(self.strategy_id, self._instrument(symbol), weight, as_of,
                                    f"{COMPLETION_PREFIX} skipped by the {plan_date.isoformat()} rebalance "
                                    "(whole shares only); fractional shares now enabled"))
        total = sum((t.weight for t in out), Decimal(0))
        if total > 1:  # cannot happen for a valid plan; refuse rather than over-allocate
            self.completion = {"plan_date": plan_date.isoformat(), "ignored": f"weights sum to {total} > 1"}
            return []
        self.completion = {"plan_date": plan_date.isoformat(), "targets": [t.instrument.symbol for t in out],
                           "excluded": excluded}
        if out:
            log.info("completion: %d target(s) skipped by the %s plan (whole shares only)", len(out), plan_date)
        return out
