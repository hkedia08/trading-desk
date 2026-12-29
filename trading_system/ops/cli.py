"""Command line interface: ``python -m trading_system <command>``.

Exit codes: 0 ok/skipped, 1 failed, 2 blocked (e.g. data quality), 3 configuration error.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from trading_system.core.clock import utc_now
from trading_system.core.models import Market
from trading_system.ui import DEFAULT_PORT

from . import backup as backup_mod
from .config import ENVIRONMENTS, ConfigError, Settings, ensure_dirs, load_settings
from .dashboard import write_dashboard
from .killswitch import FileKillSwitch, Heartbeat
from .logging_setup import configure_logging
from .maintenance import discover_jobs, job_status, run_maintenance
from .notify import AlertManager, build_notifier
from .orchestrator import ComponentsFactory, Orchestrator, RunOutcome, Scheduler, load_factory
from .schedule import due_decision, trading_calendar
from .state import StateStore

EXIT_CONFIG = 3
TRADING_COMMANDS = frozenset({"run-daily", "reconcile", "scheduler"})
log = logging.getLogger("trading_system.ops.cli")


@dataclass
class Runtime:
    settings: Settings
    store: StateStore
    kill_switch: FileKillSwitch
    heartbeat: Heartbeat
    alerts: AlertManager
    orchestrator: Orchestrator


def build_runtime(settings: Settings, *, demo: bool = False, factory: ComponentsFactory | None = None,
                  clock: Callable[[], datetime] | None = None, stream: TextIO | None = None,
                  write_report: bool = True, environ: dict[str, str] | None = None,
                  strict_notifiers: bool = True) -> Runtime:
    ensure_dirs(settings)
    secrets = settings.secret_provider(environ)
    notifier = build_notifier(settings, secrets, stream=stream, strict=strict_notifiers)
    store = StateStore(settings.paths.state_db)
    alerts = AlertManager(notifier, environment=settings.environment, store=store)
    kill_switch = FileKillSwitch.for_paths(settings.paths)
    heartbeat = Heartbeat(settings.heartbeat_file)
    if factory is None:
        if demo:
            from .testing import demo_components
            factory = demo_components
        elif settings.components_factory:
            factory = load_factory(settings.components_factory)
        else:
            factory = _missing_factory

    def on_finished(_: RunOutcome) -> None:
        if write_report:
            write_dashboard(settings, store)

    orch = Orchestrator(settings, store=store, alerts=alerts, kill_switch=kill_switch, components_factory=factory,
                        heartbeat=heartbeat, calendar=trading_calendar(settings),
                        on_finished=on_finished, clock=clock or utc_now)
    return Runtime(settings, store, kill_switch, heartbeat, alerts, orch)


def _missing_factory(settings: Settings, market: Market) -> Any:
    raise ConfigError("pipeline.components_factory is not configured; set it (e.g. in your config file or "
                      "TS__PIPELINE__COMPONENTS_FACTORY) or pass --demo for a paper smoke test")


def _market(value: str) -> Market:
    try:
        return Market(value.upper())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"market must be IN or US, got {value!r}") from exc


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"date must be YYYY-MM-DD, got {value!r}") from exc


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m trading_system", description="Trading system operations CLI")
    p.add_argument("--env", choices=ENVIRONMENTS, help="environment (default: TS_ENV or paper)")
    p.add_argument("--config", type=Path, help="user TOML config file (default: TS_CONFIG_FILE)")
    p.add_argument("--log-level", help="override logging level")
    sub = p.add_subparsers(dest="command", required=True)

    rd = sub.add_parser("run-daily", help="run the daily pipeline for a market")
    rd.add_argument("--market", type=_market, required=True)
    rd.add_argument("--date", type=_date, help="session date (default: latest completed session)")
    rd.add_argument("--if-due", action="store_true", help="no-op unless the run is due and not yet done")
    rd.add_argument("--force", action="store_true", help="re-run even if this session already succeeded")
    rd.add_argument("--dry-run", action="store_true", help="do everything except sending orders")
    rd.add_argument("--demo", action="store_true", help="use in-memory demo components (paper/backtest only)")
    rd.set_defaults(handler=_handle_run_daily)

    sc = sub.add_parser("scheduler", help="run every due market session and maintenance job (loop or one tick)")
    sc.add_argument("--once", action="store_true",
                    help="one tick then exit (what the 15-minute OS timer runs; idempotent)")
    sc.add_argument("--demo", action="store_true")
    sc.set_defaults(handler=_handle_scheduler)

    mt = sub.add_parser("maintenance", help="run due housekeeping jobs (missed runs, backup, disk, data refresh)")
    mt.add_argument("--force", action="store_true", help="run jobs even if not due")
    mt.add_argument("--job", action="append", metavar="NAME", help="run only this job (implies --force); repeatable")
    mt.add_argument("--list", action="store_true", help="list jobs, cadence and last result")
    mt.set_defaults(handler=_handle_maintenance)

    st = sub.add_parser("status", help="kill switch, health, last runs and next schedule")
    st.add_argument("--json", action="store_true")
    st.set_defaults(handler=_handle_status)

    ks = sub.add_parser("kill-switch", help="engage/release/inspect the kill switch")
    ks.add_argument("action", choices=["on", "off", "status"])
    ks.add_argument("--reason", default="", help="required for on/off")
    ks.set_defaults(handler=_handle_kill_switch)

    rc = sub.add_parser("reconcile", help="reconcile positions with the broker")
    rc.add_argument("--market", type=_market, required=True)
    rc.add_argument("--date", type=_date)
    rc.add_argument("--demo", action="store_true")
    rc.set_defaults(handler=_handle_reconcile)

    rp = sub.add_parser("report", help="write the static HTML dashboard")
    rp.add_argument("--output", type=Path)
    rp.add_argument("--refresh", type=_market, metavar="MARKET",
                    help="also snapshot equity/positions for MARKET via the components first")
    rp.add_argument("--demo", action="store_true")
    rp.set_defaults(handler=_handle_report)

    sh = sub.add_parser("schedule", help="show due status and next run times")
    sh.set_defaults(handler=_handle_schedule)

    hc = sub.add_parser("health", help="exit 0 if heartbeat is fresh, else 1")
    hc.add_argument("--max-age-minutes", type=int)
    hc.set_defaults(handler=_handle_health)

    cf = sub.add_parser("config", help="show or validate configuration")
    cf.add_argument("action", choices=["show", "validate"])
    cf.set_defaults(handler=_handle_config)

    bk = sub.add_parser("backup", help="back up state/ledgers with retention")
    bk.add_argument("--dest", type=Path)
    bk.add_argument("--keep-last", type=int)
    bk.add_argument("--max-age-days", type=int)
    bk.add_argument("--label", default="")
    bk.add_argument("--no-secondary", action="store_true", help="skip the copy to [backup] secondary_dir")
    bk.set_defaults(handler=_handle_backup)

    rs = sub.add_parser("restore", help="restore a backup archive into a directory")
    rs.add_argument("archive", type=Path)
    rs.add_argument("--target", type=Path, required=True)
    rs.add_argument("--overwrite", action="store_true")
    rs.set_defaults(handler=_handle_restore)

    ui = sub.add_parser("ui", help="read-only local web dashboard on 127.0.0.1 (needs the [ui] extra)")
    ui.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port on 127.0.0.1 (default {DEFAULT_PORT})")
    ui.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    ui.add_argument("--research-dir", type=Path,
                    help="research honest-test directory (default: [paths] research_dir, the research repository)")
    ui.add_argument("--refresh-seconds", type=int, default=60, help="page auto-refresh interval (default 60)")
    ui.set_defaults(handler=_handle_ui)
    sub.add_parser("mcp", help="run the read-only Trading Desk MCP server over stdio")

    dm = sub.add_parser("demo",
                        help="instant offline synthetic demo dashboard (never touches var/paper; needs [ui])")
    dm.add_argument("--port", type=int, default=None,
                    help=f"port to listen on (default {DEFAULT_PORT}; honors $PORT with --public-demo)")
    dm.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    dm.add_argument("--dir", dest="demo_dir", type=Path, default=None,
                    help="directory for synthetic demo state (default: <TS_HOME>/var/demo)")
    dm.add_argument("--reset", action="store_true", help="re-seed the demo directory cleanly from scratch")
    dm.add_argument("--public-demo", action="store_true",
                    help="bind 0.0.0.0 with proxy headers for hosted read-only demos (or set TS_DEMO_PUBLIC=1)")
    dm.add_argument("--refresh-seconds", type=int, default=60, help="page auto-refresh interval (default 60)")
    dm.set_defaults(handler=_handle_demo)

    from trading_system.secrets import SECRETS

    se = sub.add_parser("secrets", help="optional data-source keys in the OS keyring (values are never shown)")
    se.add_argument("action", choices=["set", "status", "delete"])
    se.add_argument("name", nargs="?", choices=sorted(SECRETS), help="secret name (status: all when omitted)")
    se.add_argument("--stdin", action="store_true",
                    help="set: read the value from the first line of stdin instead of a hidden prompt")
    se.add_argument("--force", action="store_true",
                    help="set: store even if the value fails the known-format check (default: refuse)")
    se.set_defaults(handler=_handle_secrets)

    rv = sub.add_parser("review-actions",
                        help="complex corporate actions on holdings awaiting manual review (frozen symbols)")
    rv.add_argument("action", choices=["list", "resolve"])
    rv.add_argument("--market", type=_market)
    rv.add_argument("--symbol", help="resolve: the held symbol whose pending items are resolved")
    rv.add_argument("--reason", default="", help="resolve: what you checked/did (required)")
    rv.set_defaults(handler=_handle_review_actions)

    from trading_system.holdings import cli as holdings_cli

    hs = sub.add_parser("holdings-sync",
                        help="opt-in local read-only broker holdings -> canonical CSV (Kite; never orders)",
                        description=holdings_cli.DISCLOSURE)
    holdings_cli.add_arguments(hs)
    hs.set_defaults(handler=_handle_holdings_sync)
    return p


def _print(out: TextIO, text: str = "") -> None:
    out.write(text + "\n")


def _fmt_dt(dt: datetime | None, settings: Settings) -> str:
    return dt.astimezone(settings.display_timezone).strftime("%Y-%m-%d %H:%M %Z") if dt else "-"


def _outcome(out: TextIO, o: RunOutcome) -> int:
    _print(out, json.dumps({"status": o.status, "kind": o.kind, "market": o.market, "run_id": o.run_id,
                            "session_date": o.session_date.isoformat() if o.session_date else None,
                            "reason": o.reason, "summary": o.summary}, default=str))
    return o.exit_code


def cmd_status(rt: Runtime, args: argparse.Namespace, out: TextIO) -> int:
    s = rt.settings
    ks = rt.kill_switch.state()
    health = rt.heartbeat.check(s.heartbeat_stale_after)
    now = rt.orchestrator.clock()
    data: dict[str, Any] = {
        "environment": s.environment, "mode": s.mode.value,
        "kill_switch": {"active": ks.active, "reason": ks.reason,
                        "changed_at": ks.changed_at.isoformat() if ks.changed_at else None,
                        "changed_by": ks.changed_by},
        "health": {"ok": health.ok, "message": health.message},
        "markets": {},
    }
    for m in s.markets:
        last = rt.store.recent_runs(1, market=m.value, kind="daily", include_skipped=False)
        due = due_decision(s.schedules[m], rt.orchestrator.calendar, now)
        nxt = rt.orchestrator.next_runs().get(m.value)
        data["markets"][m.value] = {
            "last_run": None if not last else {
                "run_id": last[0].run_id, "status": last[0].status, "session_date": last[0].session_date,
                "started_at": last[0].started_at.isoformat(), "error": last[0].error},
            "latest_session": due.session_date.isoformat() if due.session_date else None,
            "latest_session_done": bool(due.session_date and rt.store.has_succeeded(
                "daily", m.value, due.session_date, s.mode.value)),
            "latest_session_state": (rt.store.session_settled("daily", m.value, due.session_date, s.mode.value)
                                     or "pending") if due.session_date else None,
            "next_run": None if not nxt else {"session_date": nxt[0].isoformat(), "at": nxt[1].isoformat(),
                                              "at_display": _fmt_dt(nxt[1], s)},
        }
    hb = rt.heartbeat.read() or {}
    running = rt.store.running_runs()
    tick_started, last_tick = hb.get("tick_started"), hb.get("last_tick")
    tick_running = bool(tick_started and (not last_tick or str(tick_started) > str(last_tick))
                        and hb.get("status") != "scheduler-idle")
    data["scheduler"] = {"last_tick": last_tick, "status": hb.get("status"),
                         "tick_in_progress": tick_running, "tick_started": tick_started if tick_running else None,
                         "current_step": hb.get("step") if hb.get("status") == "running" else None}
    data["runs_in_progress"] = [
        {"run_id": r.run_id, "kind": r.kind, "market": r.market, "session_date": r.session_date,
         "started_at": r.started_at.isoformat(), "heartbeat_at": r.heartbeat_at.isoformat(),
         "step": hb.get("step") if hb.get("run_id") == r.run_id else None} for r in running]
    data["maintenance"] = job_status(s.paths.state_dir, discover_jobs(), now)
    if args.json:
        _print(out, json.dumps(data, indent=2, default=str))
        return 0
    _print(out, f"Environment: {s.environment} (mode {s.mode.value})")
    _print(out, f"Kill switch: {'ENGAGED - ' + str(ks.reason) if ks.active else 'off'}")
    _print(out, f"Health:      {health.message}")
    _print(out, "Last tick:   " + (_fmt_dt(datetime.fromisoformat(last_tick), s) + " (completed)" if last_tick
                                   else "none completed yet")
                + (f"; tick in progress since {_fmt_dt(datetime.fromisoformat(tick_started), s)}"
                   if tick_running and tick_started else ""))
    for r in data["runs_in_progress"]:
        _print(out, f"RUN IN PROGRESS: [{r['market']}] {r['kind']} session={r['session_date']} ({r['run_id']}) "
                    f"since {_fmt_dt(datetime.fromisoformat(r['started_at']), s)}"
                    + (f", step {r['step']}" if r["step"] else "")
                    + f"; last heartbeat {_fmt_dt(datetime.fromisoformat(r['heartbeat_at']), s)}")
    for m, info in data["markets"].items():
        last = info["last_run"]
        _print(out, f"[{m}] last run: " + (f"{last['status']} session={last['session_date']} ({last['run_id']})"
                                            if last else "none"))
        _print(out, f"[{m}] latest session {info['latest_session']} ({info['latest_session_state']}); next: "
                    + (f"{info['next_run']['session_date']} at {info['next_run']['at_display']}"
                       if info["next_run"] else "-"))
    for name, job in data["maintenance"].items():
        last = job["last_success"]
        _print(out, f"[job] {name}: last ok " + (_fmt_dt(datetime.fromisoformat(last), s) if last else "never")
                    + (f"; FAILING ({job['failures']}x): {job['last_error']}" if job["last_error"] else ""))
    return 0


def cmd_kill_switch(settings: Settings, args: argparse.Namespace, out: TextIO,
                    environ: dict[str, str] | None) -> int:
    """Emergency control: writes the switch *first*; alerting is best effort and can never block it."""
    ks = FileKillSwitch.for_paths(settings.paths)
    if args.action == "status":
        st = ks.state()
        _print(out, json.dumps({"active": st.active, "reason": st.reason, "changed_by": st.changed_by,
                                "changed_at": st.changed_at.isoformat() if st.changed_at else None}))
        return 0
    if not args.reason.strip():
        _print(out, "error: --reason is required to change the kill switch")
        return EXIT_CONFIG
    active = args.action == "on"
    st = ks.engage(args.reason) if active else ks.release(args.reason)
    _print(out, f"kill switch {'ENGAGED' if active else 'released'}: {args.reason}")
    try:
        notifier = build_notifier(settings, settings.secret_provider(environ), strict=False)
        store = StateStore(settings.paths.state_db)
        AlertManager(notifier, environment=settings.environment, store=store).kill_switch(
            active=active, reason=args.reason, actor=st.changed_by)
    except Exception as exc:
        _print(out, f"warning: kill switch changed but alerting failed: {exc}")
    return 0


def cmd_schedule(rt: Runtime, out: TextIO) -> int:
    s, now = rt.settings, rt.orchestrator.clock()
    for m in s.markets:
        sched = s.schedules[m]
        d = due_decision(sched, rt.orchestrator.calendar, now)
        nxt = rt.orchestrator.next_runs()[m.value]
        run_tz = sched.run_timezone or sched.timezone
        after = (f" after the {sched.session_close:%H:%M} {sched.timezone.key} close"
                 if sched.session_close else "")
        _print(out, f"[{m.value}] run at {sched.run_time:%H:%M} {run_tz.key}{after}, catch-up "
                    f"{sched.max_catchup}; latest session {d.session_date} due={d.due} ({d.reason})")
        if nxt:
            _print(out, f"[{m.value}] next: session {nxt[0]} at {nxt[1]:%Y-%m-%d %H:%M %Z} = {_fmt_dt(nxt[1], s)}")
    return 0


def cmd_maintenance(rt: Runtime, args: argparse.Namespace, out: TextIO) -> int:
    """Exit 0 when every job that ran succeeded, 1 if any failed, 3 for an unknown job name."""
    now = rt.orchestrator.clock()
    jobs = discover_jobs()
    if args.list:
        for name, info in job_status(rt.settings.paths.state_dir, jobs, now).items():
            _print(out, json.dumps({"job": name, **info}, default=str))
        return 0
    try:
        results = run_maintenance(rt.settings, rt.alerts, now, force=args.force or bool(args.job), only=args.job,
                                  jobs=jobs)
    except KeyError as exc:
        _print(out, f"configuration error: {exc.args[0]}")
        return EXIT_CONFIG
    _print(out, json.dumps(results, indent=2, default=str))
    return 0 if all(r.get("ok") for r in results.values()) else 1


def cmd_backup(rt: Runtime, args: argparse.Namespace, out: TextIO) -> int:
    try:
        res = backup_mod.backup_settings(rt.settings, dest=args.dest, keep_last=args.keep_last,
                                         max_age_days=args.max_age_days, label=args.label,
                                         secondary=not args.no_secondary)
    except Exception as exc:
        rt.alerts.failure(market=None, run_id=None, step="backup", error=exc)
        _print(out, f"backup failed: {exc}")
        return 1
    _print(out, json.dumps({"archive": str(res.archive), "files": res.files, "bytes": res.bytes,
                            "pruned": [str(p) for p in res.pruned],
                            "secondary": None if res.secondary is None else str(res.secondary),
                            "secondary_pruned": [str(p) for p in res.secondary_pruned]}))
    return 0


def cmd_secrets(args: argparse.Namespace, out: TextIO, environ: dict[str, str] | None = None,
                stdin: TextIO | None = None) -> int:
    """``secrets set|status|delete``: OS keyring only; values are never printed, logged or written to files."""
    from trading_system import secrets as sec

    if args.action == "status":
        names = [args.name] if args.name else list(sec.SECRETS)
        _print(out, f"keyring backend: {sec.keyring_backend()} (service '{sec.KEYRING_SERVICE}')")
        for name in names:
            st = sec.status(name, environ=environ)
            _print(out, f"{name:<18} {'configured' if st['configured'] else 'not configured':<15} "
                        f"{st['source'] if st['configured'] else ''}  ({st['env']} or keyring '{name}')")
        return 0
    if not args.name:
        _print(out, f"secrets {args.action}: a name is required ({', '.join(sorted(sec.SECRETS))})")
        return EXIT_CONFIG
    try:
        if args.action == "set":
            if args.stdin:
                if stdin is not None:
                    raw = stdin.read()
                else:
                    buffer = getattr(sys.stdin, "buffer", None)
                    raw = sec.decode_secret_input(buffer.read()) if buffer is not None else sys.stdin.read()
            else:
                import getpass

                raw = getpass.getpass(f"Value for {args.name} ({sec.spec(args.name).description}; input hidden): ")
                again = getpass.getpass(f"Re-enter {args.name} to confirm (input hidden): ")
                if sec.clean_secret_input(raw) != sec.clean_secret_input(again):
                    _print(out, f"{args.name}: the two entries differ; nothing stored (existing value unchanged)")
                    return EXIT_CONFIG
            value, ignored_lines = sec.clean_secret_input(raw)
            problem = sec.validate_secret(args.name, value)
            if args.name == "sec_contact" and problem is None:
                from trading_system.data.sec_edgar import SecConfigError, sec_contact

                try:
                    sec_contact(value)
                except SecConfigError:
                    problem = "sec_contact must look like 'Your Name you@example.com'"
            if problem is not None and not args.force:
                _print(out, f"{problem}. Nothing stored (existing value unchanged); re-run, or add --force to store "
                            "it anyway")
                return EXIT_CONFIG
            sec.set_secret(args.name, value)
            _print(out, f"{args.name}: stored in the OS keyring (service '{sec.KEYRING_SERVICE}', "
                        f"key '{sec.spec(args.name).keyring_key}'); value not shown")
            if ignored_lines:
                _print(out, f"warning: only the first line was used; {ignored_lines} more line(s) ignored")
            if problem is not None:
                _print(out, f"warning: stored despite validation failure (--force): {problem}")
            env = sec.spec(args.name).env
            if (environ if environ is not None else os.environ).get(env):
                _print(out, f"note: {env} is also set in this environment and takes precedence")
            return 0
        removed = sec.delete_secret(args.name)
        _print(out, f"{args.name}: {'removed from' if removed else 'not present in'} the OS keyring")
        return 0
    except sec.SecretsError as exc:
        _print(out, f"secrets {args.action} failed: {exc}")
        return 1


def cmd_review_actions(settings: Settings, args: argparse.Namespace, out: TextIO) -> int:
    from trading_system.app.action_review import ReviewStore

    markets = [args.market] if args.market else [Market.IN, Market.US]
    if args.action == "list":
        rows: list[dict[str, Any]] = []
        for market in markets:
            store = ReviewStore.for_state_dir(settings.paths.state_dir, market)
            rows.extend({"market": market.value, **item} for item in store.items())
        if not rows:
            _print(out, "no corporate actions recorded for review")
        for r in sorted(rows, key=lambda r: (r["status"] != "pending", r["market"], r["symbol"])):
            _print(out, f"[{r['market']}] {r['symbol']:<12} {r['status']:<9} {r['action']:<7} {r['kind']:<16} "
                        f"{r.get('date') or ''}  {r.get('summary', '')}")
        return 0
    if args.market is None or not args.symbol or not args.reason.strip():
        _print(out, "review-actions resolve needs --market, --symbol and --reason")
        return EXIT_CONFIG
    store = ReviewStore.for_state_dir(settings.paths.state_dir, args.market)
    resolved = store.resolve(args.symbol.upper(), args.reason.strip(), actor="cli")
    if not resolved:
        _print(out, f"no pending review items for {args.market.value}:{args.symbol.upper()}")
        return 1
    _print(out, f"resolved {len(resolved)} item(s) for {args.market.value}:{args.symbol.upper()}; the next daily run "
                "unfreezes the holding if its data is clean (nothing was booked automatically)")
    return 0


@dataclass
class _CliContext:
    args: argparse.Namespace
    out: TextIO
    factory: ComponentsFactory | None
    clock: Callable[[], datetime] | None
    environ: dict[str, str] | None

    def load_settings(self, *, validate_secrets: bool = False) -> Settings:
        overrides = {"logging": {"level": self.args.log_level}} if self.args.log_level else None
        return load_settings(self.args.env, config_file=self.args.config, environ=self.environ,
                             overrides=overrides, validate_secrets=validate_secrets)

    def open_runtime(self, settings: Settings, *, trading: bool = False) -> Runtime:
        s = settings.logging
        secrets = settings.secret_provider(self.environ)
        for name in (settings.notifications.email.password_secret, settings.notifications.webhook.url_secret):
            secrets.get(name)
        configure_logging(level=s.level, json_format=s.json, console=s.console,
                          log_file=settings.paths.log_dir / s.file_name, max_bytes=s.max_bytes,
                          backup_count=s.backup_count, secrets=secrets.resolved_values())
        if trading and self.factory is None and not getattr(self.args, "demo", False) \
                and not settings.components_factory:
            raise ConfigError("pipeline.components_factory is not configured; set it in your config "
                              "file (or TS__PIPELINE__COMPONENTS_FACTORY) or pass --demo for a paper smoke test")
        return build_runtime(settings, demo=getattr(self.args, "demo", False), factory=self.factory,
                             clock=self.clock, environ=self.environ, strict_notifiers=trading)


def _handle_secrets(ctx: _CliContext) -> int:
    # Needs no configuration: works in a bare shell, never echoes or logs values, writes no files.
    return cmd_secrets(ctx.args, ctx.out, ctx.environ)


def _handle_kill_switch(ctx: _CliContext) -> int:
    return cmd_kill_switch(ctx.load_settings(), ctx.args, ctx.out, ctx.environ)


def _handle_review_actions(ctx: _CliContext) -> int:
    return cmd_review_actions(ctx.load_settings(), ctx.args, ctx.out)


def _handle_ui(ctx: _CliContext) -> int:
    # Read-only: never builds the runtime (which creates directories/databases) and never trades.
    from trading_system.ui.server import serve

    settings = ctx.load_settings()
    if not 1 <= ctx.args.port <= 65535 or ctx.args.refresh_seconds < 5:
        _print(ctx.out, "configuration error: --port must be 1-65535 and --refresh-seconds >= 5")
        return EXIT_CONFIG
    return serve(settings, ctx.out, port=ctx.args.port, open_browser=not ctx.args.no_browser,
                 research_dir=ctx.args.research_dir, refresh_seconds=ctx.args.refresh_seconds)


def _handle_demo(ctx: _CliContext) -> int:
    # Offline synthetic demo: seeds a dedicated demo folder (never var/paper) and starts the read-only UI.
    from trading_system.ui.config import UiConfig
    from trading_system.ui.demo_seed import seed_demo_state
    from trading_system.ui.server import serve_demo

    settings = ctx.load_settings()
    env_map = ctx.environ if ctx.environ is not None else os.environ
    public_demo = bool(ctx.args.public_demo) or (
        env_map.get("TS_DEMO_PUBLIC", "").strip().lower() in ("1", "true", "yes")
    )
    if ctx.args.port is not None:
        port = ctx.args.port
    elif public_demo and env_map.get("PORT", "").strip():
        try:
            port = int(env_map["PORT"].strip())
        except ValueError:
            _print(ctx.out, f"configuration error: invalid PORT={env_map['PORT']!r}")
            return EXIT_CONFIG
    else:
        port = DEFAULT_PORT
    if not 1 <= port <= 65535 or ctx.args.refresh_seconds < 5:
        _print(ctx.out, "configuration error: --port must be 1-65535 and --refresh-seconds >= 5")
        return EXIT_CONFIG

    demo_dir = ctx.args.demo_dir if ctx.args.demo_dir is not None else (settings.paths.home / "var" / "demo")
    try:
        demo = seed_demo_state(demo_dir, force=bool(ctx.args.reset), now=ctx.clock() if ctx.clock else None)
    except ValueError as exc:
        _print(ctx.out, f"configuration error: {exc}")
        return EXIT_CONFIG

    allowed_hosts: list[str] | None = None
    if public_demo:
        raw_hosts = env_map.get("TS_ALLOWED_HOSTS", "").strip()
        allowed_hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()] if raw_hosts else ["*"]

    cfg = UiConfig(
        environment="demo",
        mode="PAPER",
        state_dir=demo.state_dir,
        report_dir=demo.report_dir,
        research_dir=demo.research_dir,
        markets=tuple(m.value for m in settings.markets),
        benchmarks=dict(settings.benchmarks),
        heartbeat_file=demo.state_dir / "heartbeat.json",
        heartbeat_stale_after=settings.heartbeat_stale_after,
        refresh_seconds=ctx.args.refresh_seconds,
        settings=settings,
        state_label="synthetic demo",
        research_label="synthetic demo",
        snapshot_at=demo.snapshot_at,
    )
    return serve_demo(
        cfg,
        ctx.out,
        port=port,
        open_browser=not ctx.args.no_browser,
        public_demo=public_demo,
        allowed_hosts=allowed_hosts,
    )


def _handle_config(ctx: _CliContext) -> int:
    settings = ctx.load_settings(validate_secrets=ctx.args.action == "validate")
    if ctx.args.action == "show":
        _print(ctx.out, json.dumps({"environment": settings.environment, "sources": list(settings.sources),
                                    "config": settings.redacted()}, indent=2, default=str))
    else:
        _print(ctx.out, f"configuration OK ({settings.environment}); sources: {', '.join(settings.sources)}")
    return 0


def _handle_health(ctx: _CliContext) -> int:
    settings = ctx.load_settings()
    hb = Heartbeat(settings.heartbeat_file)
    stale = (timedelta(minutes=ctx.args.max_age_minutes) if ctx.args.max_age_minutes
             else settings.heartbeat_stale_after)
    status = hb.check(stale)
    _print(ctx.out, status.message)
    return 0 if status.ok else 1


def _handle_restore(ctx: _CliContext) -> int:
    ctx.load_settings()
    try:
        written = backup_mod.restore_backup(ctx.args.archive, ctx.args.target, overwrite=ctx.args.overwrite)
    except Exception as exc:
        _print(ctx.out, f"restore failed: {exc}")
        return 1
    _print(ctx.out, f"restored {len(written)} files into {ctx.args.target}")
    return 0


def _handle_report(ctx: _CliContext) -> int:
    trading = ctx.args.refresh is not None
    settings = ctx.load_settings(validate_secrets=trading)
    if not trading and settings.paths.state_db.exists():
        # Pure read path: never writes state, so it works on read-only mounts.
        store = StateStore(settings.paths.state_db, read_only=True)
        path = write_dashboard(settings, store, ctx.args.output)
        _print(ctx.out, f"dashboard written to {path}")
        return 0
    rt = ctx.open_runtime(settings, trading=trading)
    if ctx.args.refresh:
        rt.orchestrator.report(ctx.args.refresh)
    path = write_dashboard(settings, rt.store, ctx.args.output)
    _print(ctx.out, f"dashboard written to {path}")
    return 0


def _handle_run_daily(ctx: _CliContext) -> int:
    rt = ctx.open_runtime(ctx.load_settings(validate_secrets=True), trading=True)
    return _outcome(ctx.out, rt.orchestrator.run_daily(
        ctx.args.market, session_date=ctx.args.date, if_due=ctx.args.if_due,
        force=ctx.args.force, dry_run=ctx.args.dry_run))


def _handle_reconcile(ctx: _CliContext) -> int:
    rt = ctx.open_runtime(ctx.load_settings(validate_secrets=True), trading=True)
    return _outcome(ctx.out, rt.orchestrator.reconcile(ctx.args.market, session_date=ctx.args.date))


def _handle_status(ctx: _CliContext) -> int:
    return cmd_status(ctx.open_runtime(ctx.load_settings()), ctx.args, ctx.out)


def _handle_schedule(ctx: _CliContext) -> int:
    return cmd_schedule(ctx.open_runtime(ctx.load_settings()), ctx.out)


def _handle_backup(ctx: _CliContext) -> int:
    return cmd_backup(ctx.open_runtime(ctx.load_settings()), ctx.args, ctx.out)


def _handle_maintenance(ctx: _CliContext) -> int:
    return cmd_maintenance(ctx.open_runtime(ctx.load_settings()), ctx.args, ctx.out)


def _handle_scheduler(ctx: _CliContext) -> int:
    settings = ctx.load_settings(validate_secrets=True)
    rt = ctx.open_runtime(settings, trading=True)
    sched = Scheduler(rt.orchestrator, poll_seconds=settings.scheduler_poll_seconds)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, sched.stop)
        except (ValueError, OSError):  # not main thread / unsupported
            pass
    log.info("scheduler starting", extra={"markets": [m.value for m in settings.markets]})
    if ctx.args.once:
        # One OS-timer tick: exit with the worst outcome so Task Scheduler's "Last Run Result"
        # (and run-task.ps1's log) shows failed (1) / blocked (2) runs, not just "0".
        outcomes = sched.tick()
        return max([o.exit_code for o in outcomes] + [1 if sched.tick_errors else 0])
    sched.run_forever()
    return 0


def _handle_holdings_sync(ctx: _CliContext) -> int:
    from trading_system.holdings import cli as holdings_cli

    return holdings_cli.run(ctx.args, ctx.out, environ=ctx.environ, now=ctx.clock)


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None,
         factory: ComponentsFactory | None = None, clock: Callable[[], datetime] | None = None,
         environ: dict[str, str] | None = None) -> int:
    out = stdout or sys.stdout
    args = build_parser().parse_args(argv)
    if args.command == "mcp":
        from trading_system.mcp_server import serve

        return serve(sys.stdin.buffer, out)
    handler: Callable[[_CliContext], int] = args.handler
    ctx = _CliContext(args=args, out=out, factory=factory, clock=clock, environ=environ)
    try:
        return handler(ctx)
    except ConfigError as exc:
        _print(out, f"configuration error: {exc}")
        return EXIT_CONFIG
