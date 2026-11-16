# Operations guide and runbook

`trading_system/ops` runs the daily pipeline, enforces safety gates, alerts, and
keeps an auditable run history. `deploy/` contains Docker, Windows Task
Scheduler and systemd packaging (see [`deploy/README.md`](../deploy/README.md)).
Everything here is **paper-first**: live trading needs two explicit opt-ins.

```mermaid
flowchart LR
    T[Tick task every 15 min / systemd timer / scheduler loop] -->|scheduler --once| O[Orchestrator]
    O --> MJ[maintenance jobs]
    O -->|run lock| S[(ops.sqlite)]
    O --> P[Pipeline]
    P --> D[data_refresh] --> Q[quality_gate] --> ST[strategy_targets] --> OP[order_planning]
    OP --> R[risk] --> X[execute / OMS] --> RC[reconcile] --> RP[report]
    K[KILL_SWITCH.json] -.checked before and at execute.-> X
    P --> A[AlertManager] --> N[console / file / email / webhook]
    RP --> H[dashboard.html]
```

## Install (one command, then hands-off)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1      # Windows (default)
```
```bash
scripts/install.sh                                                # Linux (per-user systemd timer)
```

The installer creates `.venv`, installs the package, validates the config,
creates `var/<env>/`, registers the single **Tick** task (every 15 minutes, at
logon and on resume from sleep; systemd: a 15-minute timer), runs one tick as a
smoke test and prints `status`. It is idempotent (re-run after `git pull`) and
can only select `paper` (default), `sandbox` or `backtest`: it never enables
live trading. Afterwards nothing has to be changed by hand: run times follow
the exchange calendars and U.S. DST automatically, missed runs are caught up or
alerted, backups rotate, and failures alert.

## Quick start (paper smoke test)

```powershell
python -m venv .venv; .\.venv\Scripts\python -m pip install -c requirements.lock -e ".[dev]"
```

`requirements.lock` pins the exact tested versions (pip constraints file);
`pyproject.toml` keeps the supported `>=` ranges. Regenerate the lock after an
intentional upgrade with `.venv\Scripts\python scripts/lock_deps.py` (from the
environment you tested); `scripts/ci.py` fails if a pyproject dependency is not
pinned or a pin is outside its range.

```powershell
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
   `TS__SCHEDULE__IN__RUN_TIME=19:30`, lists as `a,b` or JSON)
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
| `TS_SEC_CONTACT` | Optional, not a secret: `"<name> <email>"` sent in the SEC EDGAR User-Agent (SEC requires a contact). Without it the SEC parts of `reference_data_refresh` and `corporate_action_watch` are skipped. Also readable from the keyring (`secrets set sec_contact`). |
| `TS_TIINGO_API_KEY` | Optional data key (secret): Tiingo U.S. EOD incl. delisted tickers. Or `secrets set tiingo`. |
| `TS_ALPACA_KEY_ID`, `TS_ALPACA_SECRET_KEY` | Optional paper keys (secret) for the Alpaca market-data API and the `sandbox` environment's Alpaca **paper** broker. Or `secrets set alpaca_key_id` / `alpaca_secret_key`. |
| `TS_DHAN_CLIENT_ID`, `TS_DHAN_ACCESS_TOKEN` | Optional DhanHQ **sandbox** credentials (secret; token valid 24 h; obtaining them needs a Dhan account). Or `secrets set dhan_client_id` / `dhan_access_token`. |

Secrets resolve from environment variables first, then the OS keyring
(Windows Credential Manager / macOS Keychain / Secret Service), service
`trading-system`:

```powershell
python -m keyring set trading-system TS_SMTP_PASSWORD
```

The optional **data-source** keys above use their own keyring service `trading_system` and the
`secrets` command (hidden prompt, never echoed, never written to a file; `status` shows presence only).
Without them everything works unchanged; see [data.md](data.md#optional-sources-and-secrets):

```powershell
python -m trading_system secrets set tiingo            # also alpaca_key_id, alpaca_secret_key, sec_contact,
                                                       # dhan_client_id, dhan_access_token
python -m trading_system secrets status
python -m trading_system secrets delete tiingo
```

Resolved secret values are redacted (`***`) from log output (messages, extra
fields and tracebacks) and from alert titles/bodies: the email/webhook secrets plus
every value returned by the data-source/broker secret lookups (values shorter than
6 characters are not registered). `.env.example` lists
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
| `scheduler [--once] [--demo]` | One tick (`--once`, what the 15-minute OS timer runs) or a long-running loop (containers): every due market session, then the due maintenance jobs |
| `maintenance [--list] [--job NAME] [--force]` | Run due maintenance jobs now (`--job` implies `--force`); exit 1 if any failed |
| `status [--json]` | Kill switch, health, last *completed* tick (and whether a tick is in progress), runs in progress (market, session, step), last/next run per market, maintenance job state |
| `kill-switch on\|off\|status --reason TEXT` | Halt / resume order sending |
| `reconcile --market M [--date D]` | Reconcile with the broker and snapshot positions |
| `report [--output PATH] [--refresh MARKET] [--compare [--json]]` | Write the static HTML dashboard; `--compare` instead prints the read-only U.S. comparison IBKR paper (sandbox) vs simulator (paper): return %, per-fill slippage, rejected orders, holdings differences |
| `schedule` | Run zone/close/catch-up, due status and next run times (IST) |
| `health [--max-age-minutes N]` | Exit 0 if the heartbeat is fresh (Docker HEALTHCHECK) |
| `config show\|validate` | Print redacted merged config / validate including secrets |
| `secrets set\|status\|delete [NAME] [--stdin] [--force]` | Optional keys in the OS keyring (`tiingo`, `alpaca_key_id`, `alpaca_secret_key`, `sec_contact`, `dhan_client_id`, `dhan_access_token`); never echoes values; `status` shows presence only. `set` asks twice (hidden) and must match; `--stdin` uses the first line (BOM/NUL/whitespace stripped). A value that fails the known format (Alpaca key id `[A-Z0-9]{20,32}`, secret `[A-Za-z0-9]{40,50}`, Tiingo 40 hex, SEC contact with an e-mail, Dhan id 6-16 / token 100+ chars) is refused (exit 3, existing value kept) unless `--force` |
| `broker check --market IN\|US [--env sandbox] [--json]` | Read-only broker connectivity/credential check (never places orders); exit 0 when the broker the next run would use is OK. See [brokers-onboarding.md](brokers-onboarding.md) |
| `review-actions list\|resolve [--market M --symbol S --reason TEXT]` | Corporate actions under manual review (mergers, demergers, rights, delistings…); `resolve` lifts the freeze after the operator checked the terms (books nothing) |
| `backup [--dest D] [--keep-last N] [--max-age-days N] [--no-secondary]` | Verified zip of state + logs + forward ledgers + `.env`, copied to `[backup] secondary_dir` |
| `restore ARCHIVE --target DIR [--overwrite]` | Restore a verified archive |
| `ui [--port 8787] [--no-browser] [--research-dir D] [--refresh-seconds 60]` | Read-only web dashboard on 127.0.0.1 ([ui.md](ui.md)) |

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
  Data not yet published -> `blocked` with `data_pending`, retried (see Scheduling).
* Quality coverage: `quality_gate` checks the required set (benchmark, sleeve ETFs,
  every holding) with the reconciled provider; candidates are checked bar by bar
  while the strategy scans them (failures excluded from ranking and listed under
  `candidates` in the `target_quality` event); `target_quality` then re-checks the
  new buy targets with the reconciled provider (at most `target_check_limit` = 100
  symbols, largest weights first, over 30 days). A failing target is withheld (no
  order, WARNING alert, listed as a skipped target); the strategy is not changed.
  Current holdings (incl. ones filled in `settle`) are never withheld, so a target
  check can never cause a liquidation.
* Only "one session behind" (`last bar = previous session`) counts as data not yet
  published; older stale data is a normal data-quality failure (ERROR, `blocked`).
* Targets that produce no order (below one whole share, no price, data quality,
  frozen holding) are listed with weight, approximate value, price and reason in
  the run summary (`skipped_targets`), the daily-summary alert, the EOD statement
  ("Skipped targets") and the dashboard.
* Orders without a risk engine -> run fails. Rejections alert; `adjusted_quantity` is honoured.
* Kill switch (file or `RiskEngine.kill_switch_active()`, fail-safe on errors) is
  checked in `risk` and again just before `execute`; withheld orders make the run `blocked`.
* Planner orders must match the run's `TradingMode`; strategy instruments must match the market.
* Reconciliation breaks alert and (by default) fail the run.

## Scheduling

One periodic, idempotent **tick** (`python -m trading_system scheduler --once`)
is the only thing the OS runs: Windows Task Scheduler task `\TradingSystem\Tick`
(every 15 min + at logon + on resume from sleep + at startup when installed
elevated), a systemd timer (`*:0/15`, `OnBootSec`, `Persistent=true`), or the
long-running `scheduler` loop in Docker. Each tick asks the exchange calendars
what is due, runs those market sessions, then runs the due maintenance jobs.
Trigger times therefore do not matter and the machine may be in any time zone.
`scheduler --once` exits with the worst outcome of the tick (0 ok/skipped/not due,
1 failed, 2 blocked e.g. kill switch or official data still pending), so the
task's "Last Run Result" and `task-Tick.log` show problems even if every alert
channel fails.

Each session runs at the first `run_time` (wall clock in `run_timezone`) at or
after the session's close (the configured `session_close` in the exchange zone,
or the calendar's actual close if later). Defaults:

| Market | Session close | Run (IST) | Catch-up until (IST) | Next open (IST) |
|---|---|---|---|---|
| IN (NSE) | 15:30 IST (Muhurat 2026: 16:15) | 19:00 same day (after bhavcopy) | 08:00 next day (`max_catchup_hours = 13`) | 09:15 |
| US (NYSE) | 16:00 ET = 01:30 IST (EDT, Mar-Nov) / 02:30 IST (EST, Nov-Mar); 13:00 ET early closes | 09:00 the next morning | 18:00 (`max_catchup_hours = 9`) | 19:00 (EDT) / 20:00 (EST) |

**DST**: close times are exchange-local and converted with the tz database
(`zoneinfo`; `tzdata` on Windows), so when the U.S. switches (2nd Sunday of March,
1st Sunday of November) the close moves between 01:30 and 02:30 IST while the
run stays at 09:00 IST, always after the close and well before the next open.
Nothing is hard-coded as an IST offset; nothing needs changing twice a year.
`tests/ops/test_schedule_dst.py` checks every U.S. session 2026-2028 and every NSE
session 2026 (incl. early closes, Muhurat and Budget-day sessions);
`tests/ops/test_scheduler_sleep.py` simulates 15-minute ticks through the
2027-03-14 switch.

**Calendars**: sessions come from `trading_system.data.calendars` (official NSE
holiday list + special sessions, rule-based NYSE holidays/early closes). Years
not yet covered (e.g. the next NSE year before the calendar-sync job fetches it)
fall back to weekdays with a warning. `schedule.<M>.holidays_file` adds extra
closed dates; `Components.calendar` is re-checked at run time.

**Due rule** (`scheduler --once`, `run-daily --if-due`): the latest session whose
run time has passed, still inside its catch-up window, not yet succeeded and
without submitted orders. Consequences:

* Laptop asleep across a run time: the first tick inside the window (resume
  trigger, 15-minute repetition, logon) runs it exactly once.
* Woken after the window: the session is **not** traded (stale data, too close to
  the next open); the `missed_runs` job alerts once and the next session
  rebalances per the strategy cadence.
* Failed/blocked attempts that sent no orders (data source outage, data-quality
  gate, kill switch) are retried automatically with backoff 15, 30, 60, 120 min
  inside the window; sessions with submitted orders are never retried
  automatically.
* **Official data not published yet** (today's NSE bhavcopy, a special/Muhurat
  session filed late, or every required symbol still missing the session bar):
  the attempt ends `blocked` with `data_pending` (not `failed`), is retried every
  `data_retry_minutes` (default 30) until the catch-up cutoff (IN 08:00 IST, US
  18:00 IST), and alerts **once** per session ("Waiting for official data ...") –
  no failure alert or daily summary per retry. If the data is still missing at
  the cutoff, `missed_runs` alerts once that the session was not traded.
  While the core ETFs/benchmark are themselves pending, stale holdings are not
  frozen (it is the same publication delay). Retry waits allow 2 minutes of
  timer jitter, so a 15-minute tick that fires a few seconds "early" still retries.
* A **sleeping laptop** cannot retry: on 2026-11-08 no tick ran between 19:15 and
  01:41 IST. Install with `-WakeToRun` (or enable "Wake the computer to run this
  task" on `\TradingSystem\Tick`) and allow wake timers in the power plan if the
  machine sleeps in the evenings.
* Overlapping ticks (resume + timer, or two processes) cannot both run a session:
  the SQLite run lock (`in_progress`) refuses the second; the Windows task also
  uses `MultipleInstancesPolicy=IgnoreNew`.

### Sandbox companion: the U.S. strategy on IBKR paper alongside the simulator

`[companion] environments = ["sandbox"]` (set in the user's `config.paper.toml`, next to the user
`config.toml`) makes every paper tick, **after** its own market runs, maintenance and heartbeat, start
`python -m trading_system --env sandbox scheduler --once` as a separate process. Nothing else changes for
paper: the companion has its own `var/sandbox/` (state, OMS ledger, risk state, kill switch, run locks,
logs, `market_data.sqlite`), its output goes to `var/sandbox/logs/task-companion.log`, and its result never
changes the paper tick's exit code. A crash or config error of the companion is only logged; a companion
still running after `[companion] timeout_minutes` (60) is killed (the next tick reaps its run as abandoned).
Only `sandbox` can be a companion (never `live`), and a companion never starts companions itself.

* **What runs**: the sandbox environment with `[trading] markets = ["US"]` (user `config.sandbox.toml`) and
  the user app config `ibkr-sandbox-app.toml` (`[US] broker = "ibkr_paper"`, paper account `DUR346129`,
  `fx_mode = "convert_base"`, no fallback broker, whole shares only because the IBKR API refuses
  fractional orders). Same strategy, sleeves and `risk_us.toml` limits as paper; orders are sized from the
  IBKR account's own equity.
* **When**: the sandbox U.S. run time is **09:10 IST** (packaged `environments/sandbox.toml`), so the first
  paper tick after the 09:00 paper run (normally the 09:15 tick) runs it for the same completed session.
  Catch-up until 18:10 IST, before the next U.S. open (19:00 / 20:00 IST).
* **IB Gateway not running / logged out**: the run is `skipped` (no orders, no other broker tried), one
  WARNING per session ("Run skipped: broker unavailable"), retried on every tick until 18:10 IST; if it is
  still unavailable then, one "not traded: broker still unavailable" alert. The paper runs are unaffected.
* **Inspect**: `python -m trading_system --env sandbox status`, `... --env sandbox schedule`,
  `python -m trading_system report --compare` (IBKR vs simulator) and the dashboard's Performance page.
  Halt only the IBKR side with `python -m trading_system --env sandbox kill-switch on --reason "..."`
  (the paper kill switch does not stop the sandbox and vice versa). Turn the companion off by removing
  `config.paper.toml` (or `environments = []`).

See [brokers-onboarding.md](brokers-onboarding.md#24-running-the-us-strategy-on-ibkr-paper-alongside-the-simulator)
for sizing, fractional/min-size rules, the INR-base cash handling and the IB Gateway login routine.

## Maintenance jobs (self-health)

Every tick runs the due jobs registered in `trading_system/app/jobs/*`
(auto-discovered). State (last success/error, failure streak) is kept in
`var/<env>/state/maintenance.json`, so cadences survive restarts and catch up
after sleep. Jobs never place or modify orders. A failing job is retried every
tick but alerted once per failure streak (then at most daily) and once on
recovery. Inspect with `maintenance --list` or `status`; run one now with
`maintenance --job NAME`; disable with `[maintenance] skip_jobs = ["name"]` (or
`enabled = false` to run none from the scheduler).

| Job | Cadence | What it does |
|---|---|---|
| `missed_runs` | hourly | For each market, any session (since the first check) whose whole run window passed with no recorded run -> one WARNING "missed run for <market> <session> (machine asleep/off?) - not traded; next session will rebalance per schedule". Never trades. |
| `backup` | daily | Verified backup of state/logs/`paths.backup_extra` (`.env` only if `include_env_file`) with retention (`[backup] keep_last`, `max_age_days`, hard cap `max_archives`), copied and re-verified in `[backup] secondary_dir`; failure alerts. |
| `disk_space` | daily | WARNING when the `var/` volume has less than `[health] min_free_gb` (2) free. |
| `daily_heartbeat` | daily | INFO "still alive" summary: last/next run per market, kill switch, free disk. |
| calendar / rate jobs | per module | Calendar sync and rate-staleness checks owned by the data/reference packages. |
| `universe_refresh` | 30 days | Official NSE/Nasdaq listings + NSE symbol changes -> snapshots, diffs, held-symbol alerts (now with official delisting evidence from the reference data below). |
| `reference_data_refresh` | daily tick, per-source cadence | Free, no-signup reference data under `var/<env>/state/reference/`: NSE `delisted.xlsx` (30 d), BSE corporate actions + scrip master (7/30 d), Nifty 50/200/200 Momentum 30 TRI (official when niftyindices allows, else labelled estimate from official NSE snapshots; daily), S&P 500 point-in-time membership (30 d), SEC ticker->CIK history and Form 25 delistings (7 d, only with `TS_SEC_CONTACT`). Failed sources back off 1 day (3 days after an access denial) and keep their cached copy; stale sources alert WARNING once a day. Never trades. See [data.md](data.md#free-reference-data-survivorship-corporate-actions-benchmarks-fundamentals). |
| `corporate_action_watch` | daily | Complex corporate actions on **held** symbols -> review queue `markets/<M>/corporate_action_review.json` + one alert per new item: BSE mergers/demergers/rights/capital reductions/resolution plans (freeze) and buy-backs (review) mapped by ISIN (`universe/IN/isins.json`, refreshed weekly from the official NSE lists); SEC filings of the last 30 days (DEFM14A, SC 14D9, 8-K 5.01 freeze; class-specific Form 25, 15-12B/G, SC TO-T, 8-K 3.01 and 8-K 2.01 review; needs the SEC contact; ≤ 120 companies). Freezes take effect in the next daily run and stay until `review-actions resolve`. Never trades. See [data.md](data.md#complex-corporate-actions-review-queue-and-freeze-appaction_reviewpy-corporate_action_watch). |

The tick also writes `heartbeat.json` (`last_tick`, outcomes, jobs run, next
runs); `health` fails when it is older than `[health] stale_after_minutes` (30).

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
* `heartbeat.json` is updated at each step and by every scheduler tick (`last_tick`).
* Logs: JSON lines in `var/<env>/logs/trading-system.jsonl` (rotating) with
  `run_id`, `market`, `step`, `session_date`, `mode` on every record.
* Windows scheduled tasks also append console output to `var/<env>/logs/task-<TaskName>.log`
  (rotated at 10 MB, 5 generations). If that file is held open (editor,
  `Get-Content -Wait`, antivirus) rotation is skipped with a `WARNING` line and the
  tick still runs; if it cannot be opened at all, output goes to the console only.

## Alerts

| Event | Level | Channel min-level defaults |
|---|---|---|
| Run/step failure, abandoned run, scheduler error, backup failure | ERROR | all |
| Kill switch engaged / released | CRITICAL / WARNING | all |
| Orders withheld by kill switch | WARNING | all |
| Risk rejections | WARNING | all |
| Data-quality gate failed | ERROR | all |
| Waiting for official data (once per session; retried every 30 min) | WARNING | all |
| Session not traded: official data still missing at the cutoff | WARNING | all |
| Run skipped: broker unavailable, e.g. IB Gateway logged out (once per session; retried every tick) | WARNING | all |
| Session not traded: broker still unavailable at the cutoff | WARNING | all |
| Strategy target(s) withheld by the target data-quality check | WARNING | all |
| Reconciliation breaks | ERROR | all |
| Daily summary | INFO (WARNING if not succeeded) | console/file; email/webhook from WARNING |
| Missed run (window passed with no run), low disk space | WARNING | all |
| Maintenance job failed (once per streak, then daily) | ERROR | all |
| Maintenance job recovered, daily heartbeat | INFO | console/file |

Channels fail independently; if every channel fails the alert is written to
stderr. All alerts are also stored as events (dashboard) and in `alerts.jsonl`.

## Dashboard

**Live web dashboard (recommended):** `python -m trading_system ui` (or
`deploy\windows\open-dashboard.ps1`) serves a read-only console on
<http://127.0.0.1:8787/>: overview, positions, order lifecycle and fills,
performance vs benchmark, risk & data quality, runs & alerts, and the research
forward tests (India V2, V4, LV low-volatility and U.S. V2 ledgers from `[paths] research_dir`)
and backtests. Auto-refresh 60 s, IST times, lakh/crore INR. It opens
every database read-only, has GET routes only and binds 127.0.0.1, so it can never
trade or touch the kill switch. Needs the `[ui]` extra
(`pip install -c requirements.lock -e ".[ui]"`). Keep it running with
`deploy\windows\register-dashboard-task.ps1` (not registered by the installer): the
`\TradingSystem\Dashboard` task starts it at logon, on resume from sleep and every
5 minutes as a watchdog that restarts it if `/healthz` fails (a hung dashboard of this
system is stopped first; other programs on the port are never touched).
Details and screenshots: [ui.md](ui.md).

`report` (and every finished run) writes `var/<env>/reports/dashboard.html`:
equity vs benchmarks rebased to 100, drawdown, positions, data-quality status,
risk/kill-switch/reconcile events and run history. It is static, script-free
(strict CSP) and HTML-escaped. Optional interactive view:
`pip install ".[dashboard]"; streamlit run trading_system/ops/streamlit_app.py`
(opens SQLite read-only).

## Runbook

### Start / stop

* **Windows**: `scripts\install.ps1` (or `deploy\windows\install-tasks.ps1`) registers
  `\TradingSystem\Tick`; pause with `Disable-ScheduledTask -TaskPath \TradingSystem\ -TaskName Tick`
  (resume with `Enable-ScheduledTask`); remove with `deploy\windows\uninstall-tasks.ps1`.
* **Docker**: `docker compose -f deploy/docker/docker-compose.yml up -d` / `down`.
* **systemd**: `scripts/install.sh` (per-user) or `sudo deploy/systemd/install.sh`
  (system-wide); pause with `systemctl [--user] stop trading-system-tick.timer`.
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
| Reconciliation breaks | The run engages the kill switch automatically (reason lists the breaks; CRITICAL alert) and every later session is blocked. Compare broker statement with positions; fix ledger via OMS tools; `reconcile --market M` until clean; then release the kill switch manually. |
| Missed run (machine off) | Within the catch-up window the next tick runs it automatically. After the window you get one "missed run" alert and nothing is traded; usually do nothing (the next session rebalances). To trade it anyway: `run-daily --market M --date YYYY-MM-DD --force` (consider `--dry-run` first). |
| Maintenance job failing | `maintenance --list` / `status` show the error; fix, then `maintenance --job NAME`. |
| Corrupted/lost state | Stop and disable the `Tick` and `Dashboard` scheduled tasks, engage kill switch, `restore <archive> --target <staging dir>`, inspect, then copy into `var/<env>/state` (or restore there with `--overwrite`); `reconcile`; re-enable the tasks; release. |
| Alerts not arriving | `config validate`; check `alerts.jsonl` (always written when `file` channel is on) and stderr for `ALL NOTIFIERS FAILED`. |

### Broker token refresh

Broker tokens (e.g. daily Indian broker access tokens) are owned by the broker
package (names and sources: [broker.md](broker.md#credentials)). Note the two keyring
services: alert secrets (`TS_SMTP_*`, `TS_WEBHOOK_URL`) use `trading-system`; broker and
data credentials use `trading_system`.

1. Generate the new token per the broker's login flow.
2. Dhan sandbox: `python -m trading_system secrets set dhan_access_token` (or `TS_DHAN_ACCESS_TOKEN`).
   Kite: `python -m keyring set trading_system KITE_ACCESS_TOKEN` or export `KITE_ACCESS_TOKEN`
   (or update `.env` / the compose `env_file` / `/etc/trading-system/env`).
3. Docker/systemd scheduler loops read env at start: restart the service. Windows
   tasks start a fresh process each run, so no restart is needed.
4. `python -m trading_system reconcile --market IN` to verify connectivity.

If the token cannot be refreshed before the run, engage the kill switch so the
run reports `blocked` instead of failing mid-way.

### IB Gateway login routine (IBKR paper sandbox)

The IBKR side needs IB Gateway running and logged into the **paper** account; this system never stores or
types your IBKR password (no IBC / auto-login).

* **Daily, before 09:10 IST**: make sure IB Gateway is running and logged in (paper, API port 4002). With
  *Configure → Settings → Lock and Exit → Auto restart* enabled, the Gateway restarts itself once a day without
  a new login; set the restart time to **10:30 IST** (after the 09:10 run, before the U.S. open). This is a
  precaution: the run reads the previous U.S. session's fills through the API's execution reports, which only
  cover recent executions, so it is best not to restart the Gateway between the U.S. open and the 09:10 run.
  Fills the API no longer reports show up as a position mismatch in reconciliation (kill switch of the
  sandbox only), never as silent errors.
* **Weekly (after IBKR's weekend reset, typically Sunday), and after any 2FA prompt**: IBKR requires a full
  manual login: start IB Gateway → *IB API* + *Paper Trading* → username/password (+ 2FA). Do it on Sunday or
  Monday before 09:10 IST.
* **Check** at any time (no orders): `python -m trading_system broker check --market US --env sandbox`.
* **If you forgot**: the run is skipped with one WARNING and retried every 15 minutes until 18:10 IST; logging
  in any time before then still trades that session. Paper runs never wait for the Gateway.

### Backups

`backup` writes `var/backups/trading-backup-<env>-<UTC>.zip` with SQLite files
copied via the online backup API, a SHA-256 manifest verified on creation, and
retention (`backup.keep_last` newest kept unless over the cap; older than
`backup.max_age_days` pruned; **hard cap** `backup.max_archives = 30` per
location, primary and secondary, whatever their age). Runs daily as the `backup` maintenance job of the
tick (no separate task/timer); `backup` / `maintenance --job backup` run it now.

**Contents:** `var/<env>/state` (OMS/broker/risk/ops ledgers, calendars,
universes, reference data), `var/<env>/logs`, the alert log and
`paths.backup_extra` (default: the frozen research forward ledgers in the separate research repository
next to this checkout: `../trading-research/honest-test/india-forward`, `…/india-forward-v4`,
`…/india-forward-lv` and `…/us-forward`; archived under `india-forward/`, `india-forward-v4/`,
`india-forward-lv/`, `us-forward/`). `<home>/.env` is
**not** included unless `[backup] include_env_file = true`. Re-creatable caches (`__pycache__`,
`.pytest_cache`, `*-cache`/`*_cache` directories, `*.pyc`, SQLite WAL/SHM,
lock and temp files) are excluded.

**Second local copy (no cloud):** every verified archive is also copied to
`[backup] secondary_dir`/`<env>/<installation id>/` (default
`~/TradingSystemBackups`, i.e. `%USERPROFILE%\TradingSystemBackups` on Windows,
outside the repo; the installation id is `<repo folder>-<hash of its path>`, so
several checkouts never mix or prune each other's archives), verified again from
the copy and pruned with the same retention. If the copy fails (drive unplugged,
disk full, permissions) no partial file is left, the job fails **after** the
primary archive is complete and alerts (once per failure streak, then daily);
later ticks retry copying *that* archive (no new primary archive per tick) until
the drive is back. `backup --no-secondary` skips
the copy for one run; `secondary_dir = ""` disables it.

A folder in your profile protects against a deleted/corrupted repo, not against a
failed disk. **Current setup: the secondary copy is on the same drive (C:) as the
repo**; moving it to a USB disk or a cloud-synced folder is a planned follow-up. If a second physical drive (or a USB disk that stays plugged in) is
available, point the copy there, e.g. in your user config file (`TS_CONFIG_FILE` / `--config`):

```toml
[backup]
secondary_dir = "D:/TradingSystemBackups"     # or "E:/TradingSystemBackups"; %VARS% and ~ expand
```

or `setx TS__BACKUP__SECONDARY_DIR "D:\TradingSystemBackups"` (new shells pick it up;
sign out and in once so the scheduled task sees it). Check the drive letter is stable (Disk Management →
assign a fixed letter to a USB disk). Docker and the systemd units disable the
copy by default (container HOME is temporary; `ProtectHome=true`): mount/allow a
path and set `TS__BACKUP__SECONDARY_DIR` to enable it there.

> **Backups may contain secrets.** `.env` is excluded by default (secrets live in
> the OS keyring); `include_env_file = true` adds it. Logs/state can contain account ids. Keep
> `var/backups` and the secondary folder private (not in a synced/shared folder
> unless you trust it).

**Restore** into an empty directory, then copy back what you need:
`python -m trading_system restore <archive.zip> --target <dir>` (checksums are
verified first; existing files are never overwritten without `--overwrite`).
Each file is written to a temporary name and then moved into place; restored
SQLite databases must pass `PRAGMA integrity_check`, and the target's stale
`-wal`/`-shm`/`-journal` files are removed so SQLite cannot replay them onto the
restored database. Before restoring over live state, stop and disable the `Tick`
and `Dashboard` scheduled tasks (`Disable-ScheduledTask -TaskPath \TradingSystem\ -TaskName Tick`,
same for `Dashboard`, and close any open dashboard/CLI), then re-enable them afterwards.
`restore --overwrite` refuses to replace a state database that has a run in
progress (heartbeat younger than 2 h) and fails if another process still has a
target file open.

Backup archives are written as `*.zip.tmp`, verified and only then renamed to
`*.zip`; a failed attempt leaves nothing behind and leftovers of a killed process
older than a day are deleted by the next backup. Files are snapshotted before
hashing, so logs or ledgers appended to during a backup cannot fail verification.

## Development

```powershell
python scripts/ci.py          # lock check + ruff + mypy + pytest (same as .github/workflows/ci.yml)
pre-commit install            # optional hooks (.pre-commit-config.yaml)
```

## Known limitations

* Fractional shares are U.S.-only (`[US.planner] fractional_shares`, packaged default `true` for paper
  and sandbox; set it to `false` in a user app config to go back to whole shares). After switching it on,
  the next run where the strategy is not due buys the names the latest rebalance skipped as
  "whole shares only" (buy-only completion, see [broker.md](broker.md#fractional-shares)). Alpaca
  executes fractional MOO orders as DAY market orders right after the open, not in the opening auction.

* Exchange calendars come from the data package; a year it does not cover yet
  (e.g. next year's NSE list before calendar sync fetches it) falls back to
  weekdays (warning logged); `Components.calendar` still skips holidays at run time.
* A session whose catch-up window passed while the machine was off is not traded
  automatically (alerted instead).
* SQLite state assumes a single host; use one scheduler per environment.
* The scheduler loop and the OS tick timer are alternatives; running both is safe
  (locks) but noisy.
* The static dashboard is regenerated after runs, not live; use Streamlit for ad-hoc views.
* Email/webhook delivery is best-effort with retries; there is no paging escalation.
