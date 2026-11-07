# Operations guide and runbook

`trading_system/ops` runs the daily pipeline, enforces safety gates, alerts, and
keeps an auditable run history. `deploy/` contains Docker, Windows Task
Scheduler and systemd packaging (see [`deploy/README.md`](../deploy/README.md)).
Everything here is **paper-first**: live trading needs two explicit opt-ins.

```mermaid
flowchart LR
    T[Task Scheduler / systemd timer / scheduler loop] -->|run-daily --if-due| O[Orchestrator]
    O -->|run lock| S[(ops.sqlite)]
    O --> P[Pipeline]
    P --> D[data_refresh] --> Q[quality_gate] --> ST[strategy_targets] --> OP[order_planning]
    OP --> R[risk] --> X[execute / OMS] --> RC[reconcile] --> RP[report]
    K[KILL_SWITCH.json] -.checked before and at execute.-> X
    P --> A[AlertManager] --> N[console / file / email / webhook]
    RP --> H[dashboard.html]
```

## Quick start (paper smoke test)

```powershell
python -m venv .venv; .\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m trading_system config validate
.\.venv\Scripts\python -m trading_system run-daily --market IN --demo
.\.venv\Scripts\python -m trading_system status
.\.venv\Scripts\python -m trading_system report      # var\paper\reports\dashboard.html
```

`--demo` wires in-memory fakes (`trading_system/ops/testing.py`) and is refused
outside paper/backtest.

## Configuration

Layers, lowest to highest precedence:

1. `trading_system/ops/defaults.toml` (packaged; documents every key)
2. `trading_system/ops/environments/<env>.toml` (`backtest`, `paper`, `sandbox`, `live`)
3. User file `--config FILE` or `TS_CONFIG_FILE`, then `<stem>.<env>.toml` beside it
4. Environment variables `TS__SECTION__KEY=value` (e.g. `TS__LOGGING__LEVEL=DEBUG`,
   `TS__SCHEDULE__IN__RUN_TIME=16:30`, lists as `a,b` or JSON)
5. CLI overrides (`--log-level`)

Validation runs at startup and fails closed (exit code 3): unknown keys (typo
guard), bad time zones/times, missing notifier settings, missing secrets for
enabled channels, non-HTTPS webhooks, and live-mode guards. Config files and
`TS__*` variables **may not contain secret values**: keys like `password`,
`token`, `api_key` are rejected; reference secrets by name via `*_secret` keys.

| Variable | Purpose |
|---|---|
| `TS_ENV` | Environment (default `paper`) |
| `TS_HOME` | Base directory for relative paths (default: current directory) |
| `TS_CONFIG_FILE` | User TOML config |
| `TS_SMTP_USERNAME`, `TS_SMTP_PASSWORD` | Email channel (secret) |
| `TS_WEBHOOK_URL` | Webhook channel (secret; HTTPS) |
| `TS_LIVE_CONFIRM` | Must equal `I_UNDERSTAND_LIVE_RISK` for live |

Secrets resolve from environment variables first, then the OS keyring
(Windows Credential Manager / macOS Keychain / Secret Service), service
`trading-system`:

```powershell
python -m keyring set trading-system TS_SMTP_PASSWORD
```

Resolved secret values are redacted from all log output. `.env.example` lists
names only; `.env` is git-ignored.

### Going live (checklist)

Live requires **all** of: `--env live`; `trading.allow_live = true` in a user
config file; secret `TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`; a configured
`pipeline.components_factory` whose broker supports live. Do a `--dry-run`
first and keep the kill switch engaged until the first reconcile is clean.

## CLI

`python -m trading_system [--env ENV] [--config FILE] [--log-level L] <command>`

| Command | Purpose |
|---|---|
| `run-daily --market IN\|US [--date D] [--if-due] [--force] [--dry-run] [--demo]` | Run the pipeline |
| `scheduler [--once] [--demo]` | Long-running loop: runs each market when due (containers) |
| `status [--json]` | Kill switch, health, last run and next run per market |
| `kill-switch on\|off\|status --reason TEXT` | Halt / resume order sending |
| `reconcile --market M [--date D]` | Reconcile with the broker and snapshot positions |
| `report [--output PATH] [--refresh MARKET]` | Write the static HTML dashboard |
| `schedule` | Due status and next run times (exchange time and IST) |
| `health [--max-age-minutes N]` | Exit 0 if the heartbeat is fresh (Docker HEALTHCHECK) |
| `config show\|validate` | Print redacted merged config / validate including secrets |
| `backup [--dest D] [--keep-last N] [--max-age-days N]` | Verified zip of state + logs + `paths.backup_extra` |
| `restore ARCHIVE --target DIR [--overwrite]` | Restore a verified archive |

Exit codes: `0` succeeded or skipped, `1` failed, `2` blocked (data quality,
kill switch), `3` configuration error. Each run prints one JSON line with
`status`, `run_id`, `session_date` and a summary.

## Pipeline and integration contract

Default steps (`trading_system.ops.pipeline.default_steps`): `data_refresh` ->
`quality_gate` -> `strategy_targets` -> `order_planning` -> `risk` -> `execute`
-> `reconcile` -> `report` (report always runs). Steps are plain callables
`(RunContext) -> dict | None`; pass `steps_factory=` to `Orchestrator` to
replace or extend them.

Other packages plug in via `pipeline.components_factory = "pkg.module:function"`,
called as `factory(settings, market)` (or with `session_date=` if accepted) and
returning `trading_system.ops.components.Components`:

| Field | Protocol | Owner |
|---|---|---|
| `data_refresher` | `refresh(market, session_date) -> dict` | data |
| `quality_gate` | `evaluate(market, session_date) -> QualityResult` | data |
| `data_provider` | core `MarketDataProvider` | data |
| `strategies` | core `Strategy` list (market-specific) | research |
| `price_source` | `prices(market, session_date, instruments) -> {symbol: Decimal}` (default: last close from `data_provider`) | data |
| `order_planner` | `plan(targets, account, prices, *, as_of, mode) -> [Order]` | oms |
| `risk_engine` | core `RiskEngine` | risk |
| `broker` / `executor` | core `Broker` / `execute(orders) -> [ExecutionReport]` (default wraps `broker.submit`) | broker |
| `reconciler` | `reconcile(market, session_date) -> ReconcileResult` | oms |
| `benchmark_source` | `benchmark_values(market, session_date) -> {symbol: value}` | data |
| `calendar` | `is_trading_day(market, d)` (exchange holidays) | data |

Safety invariants enforced by the pipeline regardless of components:

* Strategies without a quality gate -> run fails. Failed gate -> `blocked`, no orders.
* Orders without a risk engine -> run fails. Rejections alert; `adjusted_quantity` is honoured.
* Kill switch (file or `RiskEngine.kill_switch_active()`, fail-safe on errors) is
  checked in `risk` and again just before `execute`; withheld orders make the run `blocked`.
* Planner orders must match the run's `TradingMode`; strategy instruments must match the market.
* Reconciliation breaks alert and (by default) fail the run.

## Scheduling

Run times are exchange-local so U.S. DST is automatic:

| Market | Run time | IST |
|---|---|---|
| IN (NSE) | 16:15 Asia/Kolkata, Mon-Fri | 16:15 |
| US (NYSE) | 16:30 America/New_York, Mon-Fri | 02:00 next day (EDT, Mar-Nov) / 03:00 (EST, Nov-Mar) |

`--if-due` runs only when the latest session's run time has passed, it is
within `max_catchup_hours` (default 16h; stale sessions are never traded) and it
has not already succeeded. OS schedulers therefore trigger generously (Windows:
US at 02:05 and 03:05 IST, IN at 16:20 and 18:30 IST and at logon) and duplicates
are no-ops. Holidays: `schedule.<M>.holidays_file` (one ISO date per line) and/or
`Components.calendar` from the data package.

## Run locks, history and health

* Run key `kind:market:session:mode` in `var/<env>/state/ops.sqlite`. Acquisition
  uses `BEGIN IMMEDIATE`, so concurrent triggers cannot both run. `succeeded`
  blocks re-runs (use `--force`); `failed`/`blocked` runs are retryable **unless
  orders were already submitted**.
* Before the executor sends anything, the run is durably flagged
  `orders_submitted`. Any session with submitted orders is never retried
  automatically (scheduler, `--if-due`, or plain `run-daily`): a failure after
  submission (e.g. a reconcile break while MOO orders are still open) raises a
  "manual intervention" alert. Reconcile, then use `--force` only after verifying
  positions. Planners should also emit deterministic `client_order_id`s per
  session/symbol/side so brokers can reject duplicates.
* A `running` run whose heartbeat is older than `locks.stale_after_minutes`
  (120; live 240) is marked `abandoned` on the next trigger, with an alert. The
  original process re-checks lock ownership before every step and immediately
  before submitting orders, and stops (`LockLostError`) if it lost the lock; its
  late status update cannot overwrite `abandoned`. Keep the threshold longer than
  your slowest step. `--if-due` triggers also reap such dead runs and alert once
  (flagging if orders had already been sent); a manual `run-daily` on a session
  with submitted orders is refused with exit code 2 and an alert.
* Every step is recorded (`steps` table) with timings, output and traceback.
* `heartbeat.json` is updated at each step and by the scheduler loop.
* Logs: JSON lines in `var/<env>/logs/trading-system.jsonl` (rotating) with
  `run_id`, `market`, `step`, `session_date`, `mode` on every record.

## Alerts

| Event | Level | Channel min-level defaults |
|---|---|---|
| Run/step failure, abandoned run, scheduler error, backup failure | ERROR | all |
| Kill switch engaged / released | CRITICAL / WARNING | all |
| Orders withheld by kill switch | WARNING | all |
| Risk rejections | WARNING | all |
| Data-quality gate failed | ERROR | all |
| Reconciliation breaks | ERROR | all |
| Daily summary | INFO (WARNING if not succeeded) | console/file; email/webhook from WARNING |

Channels fail independently; if every channel fails the alert is written to
stderr. All alerts are also stored as events (dashboard) and in `alerts.jsonl`.

## Dashboard

`report` (and every finished run) writes `var/<env>/reports/dashboard.html`:
equity vs benchmarks rebased to 100, drawdown, positions, data-quality status,
risk/kill-switch/reconcile events and run history. It is static, script-free
(strict CSP) and HTML-escaped. Optional interactive view:
`pip install ".[dashboard]"; streamlit run trading_system/ops/streamlit_app.py`
(opens SQLite read-only).

## Runbook

### Start / stop

* **Windows**: `deploy\windows\install-tasks.ps1` registers tasks; stop with
  `Disable-ScheduledTask -TaskPath \TradingSystem\ -TaskName *` (re-enable with
  `Enable-ScheduledTask`); remove with `uninstall-tasks.ps1`.
* **Docker**: `docker compose -f deploy/docker/docker-compose.yml up -d` / `down`.
* **systemd**: `systemctl enable --now trading-system-in.timer trading-system-us.timer`;
  stop with `systemctl stop <timer>`.
* Verify: `python -m trading_system status` and `schedule`.

Stopping the scheduler does not cancel broker orders already sent; use the
broker's tools for that.

### Kill switch

```powershell
python -m trading_system kill-switch on --reason "broker incident 2026-11-07"
python -m trading_system kill-switch status
python -m trading_system kill-switch off --reason "resolved; reconcile clean"
```

Effective immediately for any run that has not reached `execute`. Data,
targets, risk, reconcile and report still run; if orders were withheld the run
ends `blocked` and is retried on the next trigger once released (or
`run-daily --market M` manually). A corrupt `KILL_SWITCH.json` is treated as
**engaged**. `kill-switch` never needs broker/notifier secrets or live
authorisation: the switch is written first and alerting is best effort (channels
whose secrets are missing in the current shell are skipped). The same applies
to the other read-only commands (`status`, `schedule`, `health`, `report`,
`backup`, `config show`); only `run-daily`, `reconcile`, `scheduler` and
`report --refresh` validate secrets and live authorisation.

### Recovery

| Symptom | Action |
|---|---|
| `failed` run | Read `status`, the alert, and `trading-system.jsonl` for the `run_id`; fix; re-run `run-daily --market M` (failed runs are retryable if no orders were sent). |
| "after order submission" alert | Orders went out but a later step failed. Do **not** blindly re-run: `reconcile --market M`, compare with the broker, then `run-daily --market M --force` only if a rebalance is still needed. |
| `blocked` by data quality | Inspect issues in alert/dashboard; refresh data; re-run. Do not `--force` past bad data. |
| `in_progress` but the process died | Wait for `locks.stale_after_minutes` or confirm the PID is gone; the next trigger marks it `abandoned`. |
| Reconciliation breaks | Engage kill switch; compare broker statement with positions; fix ledger via OMS tools; `reconcile --market M` until clean; release. |
| Missed run (machine off) | Within the catch-up window the next trigger runs it; after that, decide manually: `run-daily --market M --date YYYY-MM-DD --force` (consider `--dry-run` first). |
| Corrupted/lost state | Stop schedulers, engage kill switch, `restore <archive> --target <staging dir>`, inspect, then copy into `var/<env>/state`; `reconcile`; release. |
| Alerts not arriving | `config validate`; check `alerts.jsonl` (always written when `file` channel is on) and stderr for `ALL NOTIFIERS FAILED`. |

### Broker token refresh

Broker tokens (e.g. daily Indian broker access tokens) are owned by the broker
package and read from env/keyring like other secrets:

1. Generate the new token per the broker's login flow.
2. `python -m keyring set trading-system TS_BROKER_IN_TOKEN` (or update `.env` / the
   compose `env_file` / `/etc/trading-system/env`).
3. Docker/systemd scheduler loops read env at start: restart the service. Windows
   tasks start a fresh process each run, so no restart is needed.
4. `python -m trading_system reconcile --market IN` to verify connectivity.

If the token cannot be refreshed before the run, engage the kill switch so the
run reports `blocked` instead of failing mid-way.

### Backups

`backup` writes `var/backups/trading-backup-<env>-<UTC>.zip` with SQLite files
copied via the online backup API, a SHA-256 manifest verified on creation, and
retention (`backup.keep_last` newest always kept; older than
`backup.max_age_days` pruned). Add research/forward ledgers through
`paths.backup_extra`. Scheduled daily by the deployment scripts. Copy archives
off-machine (OneDrive/S3) for disaster recovery.

## Development

```powershell
python scripts/ci.py          # ruff + mypy + pytest (same as .github/workflows/ci.yml)
pre-commit install            # optional hooks (.pre-commit-config.yaml)
```

## Known limitations

* No exchange calendar ships with ops: holidays come from `holidays_file` or the
  data package's `Components.calendar`; the weekday fallback trades nothing on
  weekends only.
* SQLite state assumes a single host; use one scheduler per environment.
* The scheduler loop and OS timers are alternatives; running both is safe
  (locks) but noisy.
* The static dashboard is regenerated after runs, not live; use Streamlit for ad-hoc views.
* Email/webhook delivery is best-effort with retries; there is no paging escalation.
