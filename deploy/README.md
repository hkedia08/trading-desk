# Deployment

**One command, then hands-off**: `scripts\install.ps1` (Windows, default) or `scripts/install.sh`
(Linux) creates the venv, installs, validates the config, registers the scheduler, runs one tick as
a smoke test and prints `status`. Paper by default; the installers cannot enable live trading.

If you only want to try the holdings UI, Backtest Lab or synthetic paper views, use the
[demo quickstart](../README.md#run-the-demo-locally) instead. It doesn't install a scheduler.

There is a single, idempotent scheduler **tick** — `python -m trading_system scheduler --once` —
that the OS runs every 15 minutes (plus at logon/boot/resume). Each tick decides from the exchange
calendars what is due, runs those market sessions, then runs the due maintenance jobs (missed-run
alerts, backups with rotation, disk space, calendar/rate refresh, daily heartbeat). Trigger times
and the machine's time zone do not matter; U.S. DST needs nothing.

| Option | Best for | Scheduling |
| --- | --- | --- |
| [Windows Task Scheduler](#1-windows-task-scheduler) | the laptop/desktop (default) | task `\TradingSystem\Tick` every 15 min + logon/resume |
| [Docker Compose](#2-docker-compose) | any Docker host | long-running `scheduler` loop |
| [systemd](#3-systemd-linux) | Linux VM/server | `trading-system-tick.timer` every 15 min (or the loop) |

**Pick exactly one per data directory** — all use the same SQLite run locks, so a second scheduler
only produces skipped duplicates and noisy logs.

Default run times (from `trading_system/ops/defaults.toml`; see [docs/ops.md](../docs/ops.md#scheduling)):

* **India (NSE)** – 19:00 IST after the 15:30 close (bhavcopy published; Muhurat closes by 16:15);
  catch-up until 08:00 IST.
* **US** – 09:00 IST the morning after the session (close 01:30 IST in EDT / 02:30 IST in EST);
  catch-up until 18:00 IST, before the next open (19:00 / 20:00 IST).

A tick inside a session's catch-up window runs it exactly once; after the window it is not traded
and `missed_runs` alerts once. Failed attempts without submitted orders retry with backoff; sessions
with submitted orders are never retried automatically.

State: `var/<env>/state` (ops.sqlite, KILL_SWITCH.json, heartbeat.json, maintenance.json), logs:
`var/<env>/logs`, reports: `var/<env>/reports`, backups: `var/backups` — relative to `TS_HOME`.

## Secrets

Secrets are **never** stored in config files or images. Provide them only via environment
variables or the OS keyring (service name `trading-system`):

`TS_SMTP_USERNAME`, `TS_SMTP_PASSWORD` and `TS_WEBHOOK_URL`. `TS_LIVE_CONFIRM` is a guard
for the unwired live path, not a way to enable a live broker. Optional data-source keys (`TS_ALPACA_*`
market-data keys, `TS_TIINGO_API_KEY`, `TS_SEC_CONTACT`) use the keyring service `trading_system` (underscore) or
`python -m trading_system secrets set <name>`; see [docs/ops.md](../docs/ops.md#configuration).

[`.env.example`](../.env.example) at the repository root is the template for every option. Copies named `.env` are git-ignored —
never commit them. Config overrides use `TS__SECTION__KEY=value` (e.g. `TS__LOGGING__LEVEL=DEBUG`).

Windows Credential Manager (preferred on Windows, Interactive logon type only):

```powershell
.venv\Scripts\python -m pip install -c requirements.lock ".[keyring]"
.venv\Scripts\python -m keyring set trading-system TS_SMTP_PASSWORD
.venv\Scripts\python -m keyring set trading-system TS_WEBHOOK_URL
```

## 1. Windows Task Scheduler

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1           # everything, paper
# options: -NoDev (runtime deps only), -Environment backtest, -WakeToRun, -SkipSmokeTest
```

Only the task (venv already set up):

```powershell
.\deploy\windows\install-tasks.ps1 -WhatIf     # preview
.\deploy\windows\install-tasks.ps1             # registers \TradingSystem\Tick for the current user
```

`install-tasks.ps1` validates the config, renders [`TradingSystem-Tick.xml`](windows/TradingSystem-Tick.xml)
and registers it (re-running replaces it; legacy per-market tasks from older versions —
`TradingSystem-IN-Daily`, `-US-Daily`, `-Backup`, `-Health` — are removed):

| Trigger | Why |
| --- | --- |
| every 15 minutes, indefinitely | normal ticks (runs at 09:00 / 19:00 IST land on a tick) |
| at logon (+2 min) | first tick after boot/login |
| on resume from sleep (+1 min) | System log, `Microsoft-Windows-Power-Troubleshooter`, EventID 1 |
| at startup (+3 min) | only when installed from an elevated shell (Windows restriction) |

Settings: `MultipleInstancesPolicy=IgnoreNew`, `StartWhenAvailable`, `ExecutionTimeLimit` 2 h, runs on
battery, interactive token of the current user (no password stored). The action is wrapped in
`conhost.exe --headless` so no console window flashes every 15 minutes (`-ShowConsole` to disable).

Parameters: `-Environment`, `-RepoRoot`, `-PythonExe`, `-TaskFolder`, `-TaskName`, `-IntervalMinutes`,
`-LogonType S4U` (runs while logged off; elevated shell; cannot read Credential Manager — use `.env`),
`-WakeToRun`, `-ShowConsole`, `-SkipValidation`, `-KeepLegacyTasks`, `-PowerShellExe`,
`-OutXml <file>` (write the rendered XML, register nothing).

The task runs [`windows/run-task.ps1`](windows/run-task.ps1), which loads `<repo>\.env` (existing
process variables win, blank values are ignored), sets `TS_ENV`/`TS_HOME` and appends output to
`var\<env>\logs\task-Tick.log` (rotated at 10 MB). Run a tick by hand or reproduce one:

```powershell
Start-ScheduledTask -TaskPath '\TradingSystem\' -TaskName 'Tick'
.\deploy\windows\run-task.ps1 -TaskName manual -Environment paper scheduler --once
.\deploy\windows\run-task.ps1 -TaskName manual -Environment paper run-daily --market IN --dry-run
.\deploy\windows\backup.ps1 -KeepLast 30 -MaxAgeDays 180      # ad-hoc backup (daily one is automatic)
```

Read-only web dashboard ([docs/ui.md](../docs/ui.md)): `.\deploy\windows\open-dashboard.ps1` loads
`<repo>\.env` via [`windows/common.ps1`](windows/common.ps1) (matching `run-task.ps1`), starts the server on
<http://127.0.0.1:8787/> and opens the browser (`-Background`, `-Install`, `-Port`). Optional logon
start: `.\deploy\windows\register-dashboard-task.ps1` (`-WhatIf`, `-Unregister`); the installer does
not register it.

### Importing the XML instead

Replace `C:\path\to\paper-trading-demo` (checkout) and `DOMAIN\username` (`whoami`) in
[`TradingSystem-Tick.xml`](windows/TradingSystem-Tick.xml); delete the `<BootTrigger>` unless
importing from an elevated shell. Then:

```powershell
Register-ScheduledTask -TaskPath '\TradingSystem\' -TaskName 'Tick' -Xml (Get-Content -Raw deploy\windows\TradingSystem-Tick.xml)
# or render it for schtasks (UTF-16):  .\deploy\windows\install-tasks.ps1 -OutXml tick.xml; schtasks /Create /TN "\TradingSystem\Tick" /XML tick.xml
```

### Uninstall

```powershell
.\deploy\windows\uninstall-tasks.ps1        # removes every task in \TradingSystem\ and the folder
```

State, logs and backups under `var\` are left untouched.

## 2. Docker Compose

```bash
cd deploy/docker
cp ../../.env.example .env              # fill in secrets; never commit
docker compose up -d --build           # scheduler + dashboard
docker compose ps                      # scheduler health = `python -m trading_system health`
```

* **Image** ([`Dockerfile`](docker/Dockerfile)): `python:3.12-slim`, multi-stage, non-root user
  `trading` (uid 10001), `tzdata`, `pip install .[keyring]`, `TS_HOME=/data`, `TS_ENV=paper`,
  `VOLUME /data`, `HEALTHCHECK` = `health --max-age-minutes 15`, default `CMD` = `scheduler`.
  Build context is the repo root, filtered by [`Dockerfile.dockerignore`](docker/Dockerfile.dockerignore)
  (allow-list: `pyproject.toml`, `README.md`, `trading_system/`), so `.git`, `.venv`, `var/`,
  research files and `.env` never enter the build. Requires BuildKit
  (default in current Docker).
* **`scheduler`** – long-running loop (same tick logic: due market runs + maintenance jobs),
  `restart: unless-stopped`, read-only root fs + tmpfs `/tmp`, all capabilities dropped, data in the
  named volume `ts-data`.
* **`dashboard`** – mounts `ts-data` **read-only**; every 5 min it snapshots the state into tmpfs,
  runs `python -m trading_system report` on the snapshot and serves it with the stdlib
  `http.server` at <http://127.0.0.1:8080/> (localhost only).
* **`dashboard-streamlit`** (profile `streamlit`) – optional Streamlit UI at <http://127.0.0.1:8501/>,
  image built with the `dashboard` extra: `docker compose --profile streamlit up -d dashboard-streamlit`.
* **`backup`** (profile `tools`) – optional one-shot backup into the separate `ts-backups` volume
  (the `scheduler` loop already makes a daily rotated backup as a maintenance job, under `var/backups` in `ts-data`);
  copy archives off-host.

Operate via `docker compose exec scheduler python -m trading_system <command>`, e.g.
`status`, `kill-switch on --reason "maintenance"`.

Uninstall: `docker compose down` (keeps volumes) or `docker compose down -v` (**deletes state**).

## 3. systemd (Linux)

Per-user (no root; like the Windows task):

```bash
scripts/install.sh                       # venv, deps, validate, ~/.config/systemd/user tick timer, smoke tick
loginctl enable-linger "$USER"           # once: keep ticking while logged out
```

System-wide, hardened (service user `trading`):

```bash
sudo git clone <repo> /opt/paper-trading-demo
sudo python3.12 -m venv /opt/paper-trading-demo/.venv
sudo /opt/paper-trading-demo/.venv/bin/pip install -c /opt/paper-trading-demo/requirements.lock '/opt/paper-trading-demo[keyring]'
sudo /opt/paper-trading-demo/deploy/systemd/install.sh --dry-run   # preview
sudo /opt/paper-trading-demo/deploy/systemd/install.sh             # tick mode (default)
sudoedit /etc/trading-system/env                                    # secrets, mode 0640 root:trading
```

(`scripts/install.sh --system` does the venv/deps steps and then calls `deploy/systemd/install.sh`.)
`deploy/systemd/install.sh` creates the `trading` user, `var/` (the only writable path),
`/etc/trading-system/env` from the template, installs the units (rewriting paths for `--app-dir`),
removes legacy per-market/backup units, validates the config as the service user and enables the
timer. Options: `--mode tick|scheduler`, `--app-dir`, `--user`, `--skip-validate`, `--no-start`,
`--dry-run`.

| Unit | Schedule / role |
| --- | --- |
| `trading-system-tick.timer` → `.service` | `OnCalendar=*:0/15`, `OnBootSec=2min`, `Persistent=true` (catches up after suspend/off) → `scheduler --once` |
| `trading-system-scheduler.service` | alternative long-running loop (`--mode scheduler`) |

**Use either the tick timer or the scheduler service, not both** (`Conflicts=`). The tick service is
`Type=oneshot`, `TimeoutStartSec=2h`, hardened (`NoNewPrivileges`, `ProtectSystem=strict`,
`ReadWritePaths=<app>/var`, `ProtectHome`, `PrivateTmp`, …). Backups are a maintenance job (no
backup timer); ad-hoc: `deploy/linux/backup.sh --keep-last 30`.

Uninstall:

```bash
sudo systemctl disable --now trading-system-tick.timer trading-system-scheduler.service
sudo rm /etc/systemd/system/trading-system-*.{service,timer} && sudo systemctl daemon-reload
# per-user: systemctl --user disable --now trading-system-tick.timer; rm ~/.config/systemd/user/trading-system-tick.*
```

## Verifying any deployment

```text
python -m trading_system status            # kill switch, health, last tick, last/next run, maintenance jobs
python -m trading_system schedule          # run zone, close, catch-up, next due run per market (IST)
python -m trading_system maintenance --list
python -m trading_system health            # exit 0 if the heartbeat (last tick) is < 30 min old
python -m trading_system config validate   # effective config incl. env overrides (secrets redacted: config show)
python -m trading_system report            # var/<env>/reports/dashboard.html
python -m trading_system run-daily --market IN --dry-run --demo   # end-to-end smoke test
```

Every tick refreshes the heartbeat, so `health` works with the default 30-minute threshold on all
three options (the old 72-hour Task Scheduler workaround is gone).

Emergency stop on any option: `python -m trading_system kill-switch on --reason "<why>"`.
Restore: `python -m trading_system restore var/backups/<archive> --target <dir>`.
