"""``python -m trading_system broker check --market IN|US [--env sandbox]``: read-only broker diagnostics.

Builds each configured broker for the market (primary, then fallback) exactly as the pipeline would, then runs
only read calls (account/funds/holdings/positions/order book, or the IBKR session checks). It never submits,
modifies or cancels an order, never writes the broker binding and uses an in-memory order-id map.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from trading_system.core.models import AccountSnapshot, Market, TradingMode
from trading_system.ops.config import Settings

from .config import load_app_config
from .factory import (
    BrokerNotConfiguredError,
    BrokerUnavailableError,
    _user_app_config,
    broker_candidates,
    construct_broker,
    read_broker_binding,
)


def _account_summary(account: AccountSnapshot) -> dict[str, Any]:
    return {"account_id": account.account_id, "currency": account.currency, "cash": str(account.cash),
            "equity": str(account.equity), "positions": len(account.positions)}


def check_one(name: str, app: Any, settings: Settings, *, environ: Mapping[str, str] | None = None,
              ibkr_client_factory: Any = None) -> dict[str, Any]:
    from trading_system.broker.idmap import OrderIdMap

    result: dict[str, Any] = {"broker": name}
    try:
        broker = construct_broker(name, app, settings, id_map=OrderIdMap, audit=None,
                                  clock=lambda: datetime.now(UTC), environ=environ,
                                  ibkr_client_factory=ibkr_client_factory)
    except BrokerUnavailableError as exc:
        configured = not isinstance(exc, BrokerNotConfiguredError)
        return {**result, "available": False, "configured": configured, "ok": False, "error": str(exc)}
    result.update(available=True, configured=True)
    try:
        detail = broker.check() if hasattr(broker, "check") else _account_summary(broker.get_account())
        result.update(ok=True, detail=detail)
    except Exception as exc:  # report every failure mode (auth, network, refusal) instead of crashing
        result.update(ok=False, error=f"{type(exc).__name__}: {exc}")
    finally:
        close = getattr(broker, "close", None)
        if callable(close):
            close()
    return result


def check_brokers(settings: Settings, market: Market, *, environ: Mapping[str, str] | None = None,
                  ibkr_client_factory: Any = None) -> tuple[bool, dict[str, Any]]:
    """``(ok, report)``; ok means the broker the next run would use passed every read-only check.

    Like the pipeline, the run would use the first broker that can be *constructed* (credentials present,
    gateway listening); a later read failure (e.g. an expired token) does not fall through to the fallback.
    """
    if settings.mode is TradingMode.LIVE:
        return False, {"environment": settings.environment, "error": "LIVE trading is not wired in this build"}
    app = load_app_config(settings.environment, market, user_file=_user_app_config(settings))
    report: dict[str, Any] = {"environment": settings.environment, "market": market.value,
                              "configured": app.broker, "fallback": app.broker_fallback}
    if app.broker == "paper":
        report.update(would_use="paper", results=[{"broker": "paper", "ok": True,
                                                  "detail": "local PaperBroker simulator; no external account"}])
        return True, report
    root = settings.paths.state_dir / "markets" / market.value
    try:
        bound = read_broker_binding(root, market)
        candidates = broker_candidates(app, bound)
    except BrokerUnavailableError as exc:
        report.update(bound=None, would_use=None, results=[], error=str(exc))
        return False, report
    report["bound"] = bound
    results = [check_one(name, app, settings, environ=environ, ibkr_client_factory=ibkr_client_factory)
               for name in candidates]
    chosen = next((r for r in results if r["available"]), None)
    report.update(would_use=chosen["broker"] if chosen else None, results=results,
                  configured_any=any(r["configured"] for r in results))
    detail = chosen.get("detail") if chosen is not None else None
    if chosen is not None and not chosen["ok"]:
        others = [r["broker"] for r in results if r["broker"] != chosen["broker"]]
        report["note"] = (
            f"{chosen['broker']} is reachable/configured, so the next sandbox run uses it and FAILS on this read "
            "error. This is deliberate: a reachable broker that fails a read never falls back"
            + (f" to {', '.join(others)}" if others else "")
            + ", because switching broker accounts silently would mix two accounts in one OMS ledger. Fix the "
            f"error above, or stop {chosen['broker']} (e.g. log out of IB Gateway) / remove it from the config to "
            "use the fallback.")
    elif chosen is not None and isinstance(detail, dict) and str(detail.get("api_mode", "")).startswith("READ-ONLY"):
        report["note"] = (
            f"reads pass, but {chosen['broker']}'s API is Read-Only: the next sandbox run uses it and its orders are "
            "refused (not sent, retried later; no fallback). Untick 'Read-Only API' in IB Gateway before a run that "
            "should place paper orders.")
    return bool(chosen and chosen["ok"]), report


__all__ = ["check_brokers", "check_one"]
