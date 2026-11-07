"""Operator CLI: ``python -m trading_system.risk <command>``.

Commands: validate-config, schema, kill-switch {status,activate,reset}, audit verify,
lrs {summary,check,record}. Exit code 0 = ok, 1 = check failed / refused, 2 = usage error.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation

from ._io import ProcessLock, to_jsonable
from .audit import RiskAuditLog, verify_audit_log
from .config import ConfigError, RiskConfig, config_json_schema, load_config
from .kill_switch import KillSwitch, KillSwitchError
from .lrs import LRSLedger, LRSLedgerError, Remittance, financial_year
from .state import RiskState, RiskStateError, RiskStateStore


def _print(payload: object) -> None:
    print(json.dumps(to_jsonable(payload), indent=2, sort_keys=True, ensure_ascii=False))


def _decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(f"not a decimal: {text!r}") from exc


def _config(args: argparse.Namespace) -> RiskConfig:
    return load_config(args.config) if args.config else RiskConfig()


def _kill_switch(cfg: RiskConfig) -> KillSwitch:
    paths = cfg.paths
    if not paths.kill_switch_state_path:
        raise ConfigError("paths.kill_switch_state_path must be set to manage the kill switch from the CLI")
    return KillSwitch(paths.kill_switch_state_path, paths.kill_switch_flag_path,
                      audit=RiskAuditLog(paths.audit_log_path) if paths.audit_log_path else None)


def _ledger(cfg: RiskConfig) -> LRSLedger:
    if not cfg.lrs.ledger_path:
        raise ConfigError("lrs.ledger_path must be set to use the LRS ledger from the CLI")
    return LRSLedger(cfg.lrs)


def cmd_validate(args: argparse.Namespace) -> int:
    cfg = load_config(args.path)
    _print({"ok": True, "fingerprint": cfg.fingerprint(),
            "allowed_modes": [m.value for m in cfg.allowed_modes],
            "markets": sorted(m.value for m in cfg.markets), "limits": cfg.limits.model_dump(mode="json")})
    return 0


def cmd_schema(args: argparse.Namespace) -> int:
    _print(config_json_schema())
    return 0


def cmd_kill_switch(args: argparse.Namespace) -> int:
    switch = _kill_switch(_config(args))
    if args.action == "status":
        status = switch.status()
        _print(status)
        return 1 if status.active else 0
    actor = args.actor or getpass.getuser()
    if args.action == "activate":
        _print(switch.activate(args.reason, actor=actor, source="cli"))
        return 0
    _print(switch.reset(args.reason, actor))
    return 0


def cmd_audit_verify(args: argparse.Namespace) -> int:
    path = args.path or _config(args).paths.audit_log_path
    if not path:
        raise ConfigError("give --path or a config with paths.audit_log_path")
    result = verify_audit_log(path)
    _print(result)
    return 0 if result.ok else 1


def cmd_state(args: argparse.Namespace) -> int:
    cfg = _config(args)
    path = cfg.paths.state_path
    if not path:
        raise ConfigError("paths.state_path must be set")
    actor = args.actor or getpass.getuser()
    lock = ProcessLock(f"{path}.engine.lock")
    if not lock.acquire():
        raise ConfigError("a risk engine is running on this state; stop it first")
    try:
        store = RiskStateStore(path)
        audit = RiskAuditLog(cfg.paths.audit_log_path) if cfg.paths.audit_log_path else None
        switch = _kill_switch(cfg)
        if args.action == "clear-pending":
            state = store.load()
            if not state.pending:
                raise ConfigError("risk state has no pending transaction")
            # Latch first: if this fails the pending marker stays and the engine keeps refusing to trade.
            if not switch.activate(f"pending transaction {state.pending!r} cleared manually; reconcile with "
                                   "the broker, then reset", actor=actor, source="state_clear_pending").active:
                raise KillSwitchError("kill switch did not activate; pending marker left in place")
            if audit is not None:
                audit.append("state_pending_cleared", {"pending": state.pending, "reason": args.reason,
                                                       "actor": actor})
            state.pending = None
            state.audit_seq = audit.last_seq if audit else state.audit_seq
            store.save(state)
            _print({"ok": True, "state_path": path, "kill_switch": "active until reset after reconciliation"})
            return 0
        if store.exists:
            raise ConfigError(f"{path} exists; move it aside first if you really want a fresh state")
        if not switch.activate("risk state re-initialised; reconcile open orders and positions with the "
                               "broker, then reset", actor=actor, source="state_init").active:
            raise KillSwitchError("kill switch did not activate; state not initialised")
        fresh = RiskState()
        if audit is not None:
            audit.append("state_initialized", {"path": path, "reason": args.reason, "actor": actor})
            fresh.audit_seq = audit.last_seq
        store.save(fresh)
    finally:
        lock.release()
    _print({"ok": True, "state_path": path, "kill_switch": "active until reset after reconciliation",
            "note": "HWM, reservations and daily counters were reset; re-pin start-of-day equity and "
                    "re-attribute holdings"})
    return 0


def cmd_lrs(args: argparse.Namespace) -> int:
    cfg = _config(args)
    ledger = _ledger(cfg)
    if args.action == "summary":
        # Operator CLI: default to the local calendar date of the machine running the command.
        fy = args.fy or financial_year(date.today(), cfg.lrs.fy_start_month)  # noqa: DTZ011
        _print(ledger.summary(fy))
        return 0
    on = date.fromisoformat(args.date) if args.date else date.today()  # noqa: DTZ011 - operator-local date
    if args.action == "check":
        result = ledger.check(args.inr, args.usd, on, args.purpose)
        _print(result)
        return 0 if result.allowed else 1
    result = ledger.record(Remittance(args.id, on, args.inr, args.usd, args.purpose, args.note or ""))
    _print(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m trading_system.risk", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-config", help="validate a YAML/TOML/JSON risk config")
    p.add_argument("path")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("schema", help="print the risk config JSON schema")
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("kill-switch", help="inspect, activate or reset the kill switch")
    p.add_argument("action", choices=["status", "activate", "reset"])
    p.add_argument("--config", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--actor", default=None)
    p.set_defaults(func=cmd_kill_switch)

    p = sub.add_parser("audit", help="verify the audit log hash chain")
    p.add_argument("action", choices=["verify"])
    p.add_argument("--config")
    p.add_argument("--path")
    p.set_defaults(func=cmd_audit_verify)

    p = sub.add_parser("state", help="initialise a fresh risk state or clear an incomplete transaction")
    p.add_argument("action", choices=["init", "clear-pending"])
    p.add_argument("--config", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--actor", default=None)
    p.set_defaults(func=cmd_state)

    p = sub.add_parser("lrs", help="LRS remittance ledger")
    p.add_argument("action", choices=["summary", "check", "record"])
    p.add_argument("--config", required=True)
    p.add_argument("--fy", help="e.g. FY2026-27 (summary)")
    p.add_argument("--inr", type=_decimal)
    p.add_argument("--usd", type=_decimal)
    p.add_argument("--date", help="YYYY-MM-DD, default today")
    p.add_argument("--purpose", default="investment")
    p.add_argument("--id", help="bank reference (record)")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_lrs)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "kill-switch" and args.action in ("activate", "reset") and not args.reason:
        parser.error("--reason is required to activate or reset the kill switch")
    if args.command == "state" and len(args.reason.strip()) < 5:
        parser.error("--reason (at least 5 characters) is required to initialise state")
    if args.command == "lrs" and args.action in ("check", "record") and (args.inr is None or args.usd is None):
        parser.error("--inr and --usd are required")
    if args.command == "lrs" and args.action == "record" and not args.id:
        parser.error("--id is required to record a remittance")
    try:
        return int(args.func(args))
    except (ConfigError, KillSwitchError, LRSLedgerError, RiskStateError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

