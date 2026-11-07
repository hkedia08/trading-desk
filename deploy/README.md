# Deployment

Three supported ways to run the trading-system ops layer unattended. **Pick exactly one per
data directory** — they all use the same idempotent SQLite run locks, but running two schedulers
against the same `var/` only produces skipped duplicates and confusing logs.

| Option | Best for | Scheduling |
| --- | --- | --- |
| [Windows Task Scheduler](#1-windows-task-scheduler) | the current dev/paper machine (IST) | `run-daily --if-due` tasks |
| [Docker Compose](#2-docker-compose) | any Docker host | long-running `scheduler` loop |
| [systemd](#3-systemd-linux) | Linux VM/server | timers (or the `scheduler` loop) |

Schedules (exchange-local, DST handled by the tz database inside the app):

* **India (NSE)** – 16:15 Asia/Kolkata, Mon–Fri.
* **US** – 16:30 America/New_York, Mon–Fri = 02:00 IST Tue–Sat during EDT, 03:00 IST during EST.

`run-daily --if-due` is a no-op (exit 0) unless the market's post-close time has passed for the
latest session and it has not already succeeded, so extra/catch-up triggers are always safe.
Exit codes: `0` succeeded/skipped, `1` failed, `2` blocked (e.g. data-quality gate), `3` config error.

State: `var/<env>/state` (ops.sqlite, KILL_SWITCH.json, heartbeat.json), logs: `var/<env>/logs`,
reports: `var/<env>/reports`, backups: `var/backups` — all relative to `TS_HOME`.

## Secrets

Secrets are **never** stored in config files or images. Provide them only via environment
variables or the OS keyring (service name `trading-system`):

`TS_SMTP_USERNAME`, `TS_SMTP_PASSWORD`, `TS_WEBHOOK_URL`, `TS_LIVE_CONFIRM`
(must equal `I_UNDERSTAND_LIVE_RISK` for `live`), broker credentials such as `TS_BROKER_IN_TOKEN`,
`TS_BROKER_US_KEY`, `TS_BROKER_US_SECRET`.

[`.env.example`](../.env.example) at the repository root is the template for every option. Copies named `.env` are git-ignored —
never commit them. Config overrides use `TS__SECTION__KEY=value` (e.g. `TS__LOGGING__LEVEL=DEBUG`).

Windows Credential Manager (preferred on Windows, Interactive logon type only):

```powershell
.venv\Scripts\python -m pip install ".[keyring]"
.venv\Scripts\python -m keyring set trading-system TS_SMTP_PASSWORD
.venv\Scripts\python -m keyring set trading-system TS_WEBHOOK_URL
```

## 1. Windows Task Scheduler

Prerequisites: Python 3.12 venv at `<repo>\.venv` with the package installed, machine time zone
**India Standard Time** (trigger times are local wall-clock).

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install ".[keyring]"
Copy-Item .env.example .env                  # optional; fill in or use the keyring instead
.\deploy\windows\install-tasks.ps1 -WhatIf  # preview
.\deploy\windows\install-tasks.ps1          # registers in \TradingSystem\ for the current user
```

`install-tasks.ps1` validates that python exists and that `python -m trading_system config validate`
passes, then registers (re-running is idempotent; existing tasks are replaced):

| Task | Command | Triggers (IST) |
| --- | --- | --- |
| `TradingSystem-IN-Daily` | `run-daily --market IN --if-due` | Mon–Fri 16:20, catch-up 18:30, at logon (+3 min) |
| `TradingSystem-US-Daily` | `run-daily --market US --if-due` | Tue–Sat 02:05 **and** 03:05, at logon (+8 min) |
| `TradingSystem-Backup` | `backup` (via `backup.ps1`) | daily 06:00 |
| `TradingSystem-Health` | `health --max-age-minutes 4320` | every 30 min (`-IncludeHealthTask`) |

The US task fires at both 02:05 and 03:05 because Windows triggers cannot follow US DST; whichever
trigger is before the actual US post-close time is a no-op. All tasks: `MultipleInstances=IgnoreNew`,
`StartWhenAvailable` (missed runs start when the PC wakes/boots), execution limit 2 h (backup 1 h),
restart ×2 every 10 min if the task fails to start.

Useful parameters: `-Environment paper|sandbox|live|backtest`, `-RepoRoot`, `-PythonExe`,
`-TaskFolder`, `-LogonType S4U` (run while logged off; needs an elevated shell, adds an at-startup
trigger, and cannot read Credential Manager — use `.env`), `-WakeToRun`, `-BackupKeepLast`,
`-BackupMaxAgeDays`, `-SkipValidation`, `-PowerShellExe` (default: Windows PowerShell 5.1
`powershell.exe`, whose path is stable; pass a `pwsh.exe` path for PowerShell 7).

Every task runs [`windows/run-task.ps1`](windows/run-task.ps1), which loads `<repo>\.env` (existing
process variables win, blank values are ignored), sets `TS_ENV`/`TS_HOME`, appends output to
`var\<env>\logs\task-<TaskName>.log` (rotated at 10 MB) and exits with python's exit code
(Task Scheduler "Last Run Result"). Run it by hand to reproduce a task:

```powershell
.\deploy\windows\run-task.ps1 -TaskName manual -Environment paper run-daily --market IN --if-due --dry-run
.\deploy\windows\backup.ps1 -KeepLast 30 -MaxAgeDays 180
Start-ScheduledTask -TaskPath '\TradingSystem\' -TaskName 'TradingSystem-IN-Daily'
```

### Importing the XML definitions instead

[`TradingSystem-IN-Daily.xml`](windows/TradingSystem-IN-Daily.xml) and
[`TradingSystem-US-Daily.xml`](windows/TradingSystem-US-Daily.xml) are equivalent to what the
script registers (Interactive logon, `paper`). Replace the placeholders first:
`C:\path\to\paper-trading-demo` → your checkout and `DOMAIN\username` → `whoami` output. Then:

```powershell
# PowerShell (accepts the UTF-8 files as-is):
Register-ScheduledTask -TaskPath '\TradingSystem\' -TaskName 'TradingSystem-IN-Daily' `
    -Xml (Get-Content -Raw deploy\windows\TradingSystem-IN-Daily.xml)

# schtasks.exe: the files carry no encoding declaration, so they are valid as UTF-8 and as UTF-16.
# schtasks accepts them directly on current Windows; if an older build reports "task XML is
# malformed", save a UTF-16 copy first:
Get-Content -Raw deploy\windows\TradingSystem-US-Daily.xml | Set-Content -Encoding Unicode us-task.xml
schtasks /Create /TN "\TradingSystem\TradingSystem-US-Daily" /XML us-task.xml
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
  `honest-test/`, research CSV/JSON files and `.env` never enter the build. Requires BuildKit
  (default in current Docker).
* **`scheduler`** – long-running loop, `restart: unless-stopped`, read-only root fs + tmpfs `/tmp`,
  all capabilities dropped, data in the named volume `ts-data`.
* **`dashboard`** – mounts `ts-data` **read-only**; every 5 min it snapshots the state into tmpfs,
  runs `python -m trading_system report` on the snapshot and serves it with the stdlib
  `http.server` at <http://127.0.0.1:8080/> (localhost only).
* **`dashboard-streamlit`** (profile `streamlit`) – optional Streamlit UI at <http://127.0.0.1:8501/>,
  image built with the `dashboard` extra: `docker compose --profile streamlit up -d dashboard-streamlit`.
* **`backup`** (profile `tools`) – one-shot; schedule it from the host, e.g. cron
  `0 6 * * * cd /path/to/deploy/docker && docker compose --profile tools run --rm backup`.
  Archives go to the separate `ts-backups` volume; copy them off-host.

Operate via `docker compose exec scheduler python -m trading_system <command>`, e.g.
`status`, `kill-switch on --reason "maintenance"`.

Uninstall: `docker compose down` (keeps volumes) or `docker compose down -v` (**deletes state**).

## 3. systemd (Linux)

```bash
sudo git clone <repo> /opt/paper-trading-demo
sudo python3.12 -m venv /opt/paper-trading-demo/.venv
sudo /opt/paper-trading-demo/.venv/bin/pip install '/opt/paper-trading-demo[keyring]'
sudo /opt/paper-trading-demo/deploy/systemd/install.sh --dry-run   # preview
sudo /opt/paper-trading-demo/deploy/systemd/install.sh             # timers mode (default)
sudoedit /etc/trading-system/env                                    # secrets, mode 0640 root:trading
```

`install.sh` creates the `trading` system user, `var/` (the only writable path for the units),
`/etc/trading-system/env` from the template, copies the units to `/etc/systemd/system`
(rewriting paths for `--app-dir`), runs `daemon-reload`, validates the config as the service user,
and enables the timers. Options: `--mode timers|scheduler`, `--app-dir`, `--user`,
`--skip-validate`, `--no-start`, `--dry-run`.

| Unit | Schedule / role |
| --- | --- |
| `trading-system-in.timer` → `.service` | `Mon..Fri 16:15 Asia/Kolkata`, `Persistent=true` |
| `trading-system-us.timer` → `.service` | `Mon..Fri 16:30 America/New_York`, `Persistent=true` (DST-correct, one trigger) |
| `trading-system-backup.timer` → `.service` | `06:00 Asia/Kolkata` daily |
| `trading-system-scheduler.service` | alternative long-running loop (`--mode scheduler`) |

**Use either the market timers or the scheduler service, not both** — the units declare
`Conflicts=` so starting one stops the other. Services are `Type=oneshot` with
`TimeoutStartSec=2h`, `--if-due`, and hardening (`NoNewPrivileges`, `ProtectSystem=strict`,
`ReadWritePaths=<app>/var`, `ProtectHome`, `PrivateTmp`, …). Time-zone suffixes in `OnCalendar`
need systemd ≥ 235. Ad-hoc backups: `deploy/linux/backup.sh --keep-last 30`.

Uninstall:

```bash
sudo systemctl disable --now trading-system-{in,us,backup}.timer trading-system-scheduler.service
sudo rm /etc/systemd/system/trading-system-*.{service,timer} && sudo systemctl daemon-reload
```

## Verifying any deployment

```text
python -m trading_system schedule          # next due run per market (exchange + local time)
python -m trading_system status --json     # last runs, locks, kill switch
python -m trading_system health            # exit 0 if the heartbeat is fresh
python -m trading_system config validate   # effective config incl. env overrides (secrets redacted: config show)
python -m trading_system report            # var/<env>/reports/dashboard.html
python -m trading_system run-daily --market IN --dry-run --demo   # end-to-end smoke test
```

With Task Scheduler the heartbeat is only refreshed by runs, so `health` needs a threshold that spans
weekends (the optional health task uses 72 h); with Docker/systemd `scheduler` it is refreshed every
poll (5 min).

Emergency stop on any option: `python -m trading_system kill-switch on --reason "<why>"`.
Restore: `python -m trading_system restore var/backups/<archive> --target <dir>`.
