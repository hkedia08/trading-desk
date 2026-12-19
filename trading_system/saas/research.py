"""Saved research plans: verified reruns, honest summaries, comparability and opt-in scheduled refresh.

Plans contain only public tickers and Lab settings. Results come exclusively from the server's own
Backtest Lab engine with verified inputs; failures are recorded as failures and never replaced by
synthetic or previous results.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from ..ui.backtest_lab import LabDataUnavailable, LabParams, LabValidationError, parse_lab_params, run_backtest
from .store import InboxMessage, Store

log = logging.getLogger("trading_system.saas")

PLAN_KEYS = frozenset({
    "symbol", "strategy", "range", "market", "cost_mode", "capital", "fast_window", "slow_window", "rsi_period",
    "rsi_oversold", "rsi_overbought", "stop_loss_pct", "take_profit_pct", "position_size_pct", "slippage_bps",
    "benchmark", "mc_paths", "seed", "offline",
})
SUMMARY_METRICS = ("net_return_pct", "gross_return_pct", "benchmark_return_pct", "excess_return_pct",
                   "max_drawdown_pct", "cost_drag_pct", "cost_drag_amount", "statutory_fees_total", "slippage_total",
                   "sharpe", "trade_count", "final_equity_net", "initial_capital")
ENTRY_KEYS = ("attempted", "filled", "unaffordable", "rounded_to_zero")
# Like the Lab's research comparison, every Lab setting except the strategy must match before runs are ranked.
SETTING_KEYS = ("symbol", "market", "range", "cost_mode", "capital", "fast_window", "slow_window", "rsi_period",
                "rsi_oversold", "rsi_overbought", "stop_loss_pct", "take_profit_pct", "position_size_pct",
                "slippage_bps", "benchmark", "mc_paths", "seed")
RISK_KEYS = ("stop_loss_pct", "take_profit_pct", "position_size_pct")
# Data and engine identity that must also match.
RANK_KEYS = ("symbol", "currency", "start_date", "end_date", "sessions", "data_fingerprint", "benchmark_fingerprint",
             "engine_version", "rates_as_of", "data_source_kind", "data_source", "benchmark_source", "exchange",
             "benchmark_exchange")
RANK_DECIMALS = 2  # net returns equal at displayed precision share a rank

Runner = Callable[[LabParams], dict[str, Any]]


class PlanError(ValueError):
    pass


def default_runner(params: LabParams) -> dict[str, Any]:
    return run_backtest(params, counters=None, require_verified_inputs=True)


def parse_plan(raw: Any) -> tuple[LabParams, dict[str, Any]]:
    """Strictly validate a submitted plan; returns Lab params and the canonical stored plan.

    ``None`` means "use the Lab default" for optional settings, so the canonical plan always re-parses to itself.
    """
    if not isinstance(raw, dict) or not raw or not set(raw) <= PLAN_KEYS:
        raise PlanError("Send a research plan with Lab settings only.")
    if not isinstance(raw.get("symbol"), str) or not raw["symbol"].strip():
        raise PlanError("A research plan needs a ticker symbol.")
    query: dict[str, str] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if isinstance(value, bool):
            query[key] = "1" if value else ""
        elif isinstance(value, int | float | str) and len(str(value)) <= 40:
            query[key] = str(value)
        else:
            raise PlanError(f"Plan setting {key!r} is invalid.")
    try:
        params = parse_lab_params(query)
    except LabValidationError as exc:
        raise PlanError(str(exc)) from exc
    plan = {
        "symbol": params.symbol, "strategy": params.strategy, "range": params.range_key, "market": params.market,
        "cost_mode": params.cost_mode, "capital": params.capital, "fast_window": params.fast_window,
        "slow_window": params.slow_window, "rsi_period": params.rsi_period, "rsi_oversold": params.rsi_oversold,
        "rsi_overbought": params.rsi_overbought, "stop_loss_pct": params.stop_loss_pct,
        "take_profit_pct": params.take_profit_pct, "position_size_pct": params.position_size_pct,
        "slippage_bps": params.slippage_bps, "benchmark": params.benchmark or "NONE", "mc_paths": params.mc_paths,
        "seed": params.seed, "offline": params.offline,
    }
    return params, plan


def _exchange(instrument: Any) -> Any:
    return instrument.get("exchange") if isinstance(instrument, dict) else None


def _source(value: Any) -> Any:
    return "live_yahoo" if value == "cached_yahoo" else value  # a cache hit is the same source


def execution_state(entries: Any) -> str:
    """``no_signals`` (nothing to buy), ``all_rejected`` (every buy refused), ``filled`` or ``unknown``."""
    if not isinstance(entries, dict) or not all(isinstance(entries.get(k), int) for k in ENTRY_KEYS):
        return "unknown"
    if entries["attempted"] == 0:
        return "no_signals"
    return "all_rejected" if entries["filled"] == 0 else "filled"


def summarize(result: dict[str, Any]) -> dict[str, Any]:
    metrics = result.get("metrics") or {}
    cost = result.get("cost_model") or {}
    params = result.get("params") or {}
    strategy = result.get("strategy") or {}
    synthetic = result.get("data_source") == "offline_fallback"
    raw_entries = result.get("entries")
    entries = {k: raw_entries.get(k) for k in ENTRY_KEYS} if isinstance(raw_entries, dict) else None
    missing = len(result.get("benchmark_missing_dates") or [])
    benchmark_complete = not result.get("benchmark") or (result.get("benchmark_covers_sessions") is True
                                                         and missing == 0)
    metrics_complete = all(isinstance(metrics.get(k), int | float) and not isinstance(metrics.get(k), bool)
                           for k in ("net_return_pct", "max_drawdown_pct", "cost_drag_pct"))
    return {
        "symbol": result.get("symbol"), "market": result.get("market"), "strategy": strategy.get("short"),
        "strategy_id": strategy.get("id"), "currency": result.get("currency"),
        "start_date": result.get("start_date"), "end_date": result.get("end_date"), "sessions": result.get("sessions"),
        "settings": {k: params.get(k) for k in SETTING_KEYS},
        "metrics": {k: metrics.get(k) for k in SUMMARY_METRICS},
        "entries": entries, "execution": execution_state(entries),
        "provenance": {
            "engine_version": result.get("engine_version"), "data_source": result.get("data_source"),
            "data_source_kind": "synthetic" if synthetic else "market",
            "data_badge": result.get("data_badge"), "data_fingerprint": result.get("data_fingerprint"),
            "exchange": _exchange(result.get("instrument")),
            "benchmark": result.get("benchmark"), "benchmark_source": result.get("benchmark_source"),
            "benchmark_exchange": _exchange(result.get("benchmark_instrument")),
            "benchmark_fingerprint": result.get("benchmark_fingerprint"), "rates_as_of": cost.get("rates_as_of"),
            "cost_model": cost.get("label"), "cost_mode": params.get("cost_mode"),
            "slippage_bps": params.get("slippage_bps"), "capital": params.get("capital"),
            "range": params.get("range"),
        },
        "data_quality": {
            "synthetic": synthetic,
            "note": result.get("data_note") or "",
            "provisional_date": result.get("provisional_date"),
            "benchmark_provisional_date": result.get("benchmark_provisional_date"),
            "benchmark_covers_sessions": result.get("benchmark_covers_sessions"),
            "benchmark_missing_dates": missing,
            "complete": benchmark_complete and metrics_complete,
        },
    }


def execute(plan: dict[str, Any], runner: Runner = default_runner) -> tuple[dict[str, Any] | None, str | None]:
    """(result, None) on success or (None, safe error message). Never fabricates a result."""
    try:
        params, _ = parse_plan(plan)
        result = runner(params)
    except PlanError as exc:
        return None, str(exc)
    except LabDataUnavailable as exc:
        return None, str(exc)
    except LabValidationError as exc:
        return None, str(exc)
    except Exception as exc:
        log.exception("saved research run failed")
        return None, f"Simulation error ({exc.__class__.__name__}). No result was recorded."
    if not isinstance(result, dict) or result.get("ok") is not True:
        return None, "The simulation did not return a verified result. No result was recorded."
    return result, None


def _rank_identity(summary: dict[str, Any]) -> dict[str, Any]:
    prov = summary.get("provenance") or {}
    identity = {key: summary[key] if key in summary else prov.get(key) for key in RANK_KEYS}
    identity["data_source"] = _source(identity["data_source"])
    identity["benchmark_source"] = _source(identity["benchmark_source"])
    settings = summary.get("settings") or {}
    identity.update({f"setting:{key}": settings.get(key) for key in SETTING_KEYS})
    return identity


def _label(key: str) -> str:
    name = key.removeprefix("setting:")
    text = name.replace("_pct", "").replace("_", " ")
    return f"risk setting {text}" if name in RISK_KEYS else text


def compare(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Side-by-side outcomes; a net-return ranking only when the runs are genuinely like-for-like and complete."""
    ok = [r for r in runs if r.get("status") == "ok" and r.get("summary")]
    summaries = [r["summary"] for r in ok]
    reasons: list[str] = []
    if len(ok) != len(runs):
        reasons.append("Failed runs have no outcome and cannot be ranked.")
    if len(ok) < 2:
        reasons.append("At least two successful runs are needed to rank.")
    if any("settings" not in s or s.get("execution", "unknown") == "unknown" for s in summaries):
        reasons.append("a run was saved before settings and buy execution were recorded; rerun it to compare")
    identities = [_rank_identity(s) for s in summaries]
    for key in identities[0] if identities else ():
        if len({repr(i[key]) for i in identities}) > 1:
            reasons.append(f"{_label(key)} differs")
    if any(s.get("execution") == "all_rejected" for s in summaries):
        reasons.append("every buy attempt was rejected in at least one run (unaffordable or rounded to zero)")
    quality = [s.get("data_quality") or {} for s in summaries]
    if any(q.get("provisional_date") for q in quality):
        reasons.append("a provisional (unsettled) ticker price is included")
    if any(q.get("benchmark_provisional_date") for q in quality):
        reasons.append("a provisional (unsettled) benchmark price is included")
    if any(q.get("complete") is not True for q in quality):
        reasons.append("data is incomplete (benchmark gaps or missing metrics)")
    rows = []
    for r in ok:
        s = r["summary"]
        settings = s.get("settings") or {}
        rows.append({
            "run_id": r["id"], "created_at": r.get("created_at"), "trigger": r.get("trigger"),
            "symbol": s.get("symbol"), "strategy": s.get("strategy"), "currency": s.get("currency"),
            "period": f"{s.get('start_date')} to {s.get('end_date')}",
            **{k: (s.get("metrics") or {}).get(k) for k in
               ("net_return_pct", "max_drawdown_pct", "cost_drag_pct", "cost_drag_amount", "sharpe", "trade_count")},
            "risk": {k: settings.get(k) for k in RISK_KEYS},
            "execution": s.get("execution", "unknown"), "entries": s.get("entries"),
            "data_source": (s.get("provenance") or {}).get("data_badge"),
            "data_quality": s.get("data_quality"),
        })
    comparable = not reasons
    ranking = None
    if comparable:
        values = {row["run_id"]: round(float(row["net_return_pct"]), RANK_DECIMALS) for row in rows}
        ordered = sorted(rows, key=lambda row: (-values[row["run_id"]], row["created_at"] or "", row["run_id"]))
        ranking = [{
            "run_id": row["run_id"],
            "rank": 1 + sum(v > values[row["run_id"]] for v in values.values()),
            "tied": sum(v == values[row["run_id"]] for v in values.values()) > 1,
        } for row in ordered]
    return {
        "comparable": comparable, "ranking": ranking, "reasons": reasons, "rows": rows,
        "note": ("Like-for-like inputs: ranked by net return after costs; equal returns at 2 decimals share a rank. "
                 "Check drawdown and cost before choosing."
                 if comparable else "Not like-for-like. Outcomes are shown side by side as history; no ranking."),
    }


def _pct(value: Any) -> str:
    return f"{value:+.2f}%" if isinstance(value, int | float) else "n/a"


EXECUTION_NOTES = {
    "no_signals": " No buy signals in this period.",
    "all_rejected": " Every buy attempt was rejected (unaffordable or rounded to zero); review sizing and costs.",
}


def inbox_message(name: str, summary: dict[str, Any] | None, error: str | None) -> InboxMessage:
    def build(previous: dict[str, Any] | None, state: dict[str, Any]) -> tuple[str, str, str]:
        if summary is not None:
            metrics = summary["metrics"]
            change = ""
            if previous:
                if previous.get("end_date") != summary["end_date"] or (
                        (previous.get("provenance") or {}).get("data_fingerprint")
                        != summary["provenance"]["data_fingerprint"]):
                    change = f" Data now ends {summary['end_date']} (was {previous.get('end_date')})."
                else:
                    change = " Same data as the previous run."
            return ("refresh_ok", f"Refreshed: {name}",
                    f"Net {_pct(metrics.get('net_return_pct'))} after costs; max drawdown "
                    f"{_pct(metrics.get('max_drawdown_pct'))}; source {summary['provenance']['data_badge']}."
                    + change + EXECUTION_NOTES.get(summary.get("execution", ""), ""))
        if state.get("refresh_paused"):
            return ("paused", f"Refresh paused: {name}",
                    f"{error} Refresh paused after repeated failures. No outcome was recorded. "
                    "Fix the plan or retry, then resume.")
        return ("refresh_failed", f"Refresh failed: {name}",
                f"{error} No outcome was recorded. It will retry automatically.")

    return build


DigestNotifier = Callable[[str, str, dict[str, Any]], None]


def make_digest_notifier(
    store: Store,
    sender: Any,
    public_origin: str,
    *,
    billing_enabled: bool = False,
) -> DigestNotifier:
    """Best-effort refresh email digest notifier run outside the DB transaction."""
    from .billing import entitlements_for
    from .email import format_refresh_digest, validate_email

    def notify(account_id: str, plan_name: str, outcome: dict[str, Any]) -> None:
        item = outcome.get("inbox")
        if not isinstance(item, dict) or item.get("kind") not in ("refresh_ok", "paused"):
            return
        prefs = store.get_preferences(account_id)
        if not prefs.get("email_digest_enabled"):
            return
        target = validate_email(prefs.get("notification_email"))
        if target is None:
            return
        if billing_enabled and not entitlements_for(True, store.get_subscription(account_id)).email_digest:
            return
        subject, plain, html_body = format_refresh_digest(
            plan_name, str(item["kind"]), str(item["title"]), str(item["body"]), public_origin,
        )
        sender.send(target, subject, plain, html_body)

    return notify


def refresh_due(store: Store, runner: Runner = default_runner, *, limit: int = 5,
                notifier: DigestNotifier | None = None) -> int:
    """Run due opt-in refreshes once. Returns how many leased records were processed."""
    done = 0
    for claim in store.claim_due(limit=limit):
        done += 1
        result, error = execute(claim.plan, runner)
        summary = summarize(result) if result else None
        outcome = store.complete_refresh(claim, summary=summary, result=result, error=error,
                                         message=inbox_message(claim.name, summary, error))
        if outcome is None:
            log.info("scheduled refresh discarded: the record was deleted or its schedule changed during the run")
        elif notifier is not None:
            try:
                notifier(claim.account_id, claim.name, outcome)
            except Exception:
                log.warning("refresh digest email not delivered")
    return done


class RefreshWorker:
    """Background loop for opt-in refreshes (one per process; leases make several processes safe)."""

    def __init__(self, store: Store, runner: Runner = default_runner, *, interval_s: float = 60.0,
                 notifier: DigestNotifier | None = None) -> None:
        self.store, self.runner, self.interval_s, self.notifier = store, runner, interval_s, notifier
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="saas-refresh", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                refresh_due(self.store, self.runner, notifier=self.notifier)
            except Exception:
                log.exception("research refresh loop failed; retrying next interval")
