# ◆ Trading Desk

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Paper Only](https://img.shields.io/badge/mode-PAPER%20ONLY%20%C2%B7%20ZERO%20REAL%20MONEY-f59e0b.svg)](#disclaimer)
[![Dashboard: Read-Only](https://img.shields.io/badge/dashboard-READ--ONLY%20%C2%B7%20OFFLINE%20ECHARTS-0ea5e9.svg)](docs/ui.md)
[![Live Demo](https://img.shields.io/badge/live%20demo-Azure%20Container%20Apps-0078D4.svg)](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io)

**Trading Desk** (`trading_system`) is an open-source, paper-first systematic trading and risk workbench for **Indian (NSE)** and **U.S. (NYSE/Nasdaq)** equities and ETFs. It combines fail-closed free market data, verified exchange calendars, crash-safe order management, a latching kill switch, single-file SQLite storage, and a strictly read-only trading-desk UI.

> **Strictly paper-only.** No live broker is wired (`LIVE` is disabled at configuration, risk, and factory layers). Nothing here is investment, tax, or legal advice — see [Disclaimer](#disclaimer).

![Trading Desk overview](docs/assets/desk-overview.png)

---

## Try the interactive demo in 30 seconds

Launch the full dashboard pre-populated with ~60 sessions of deterministic, **100% offline synthetic** India (NSE, INR) and U.S. (NYSE/Nasdaq, USD) paper accounts, orders, fills, risk decisions, and research forward ledgers. It writes only to `var/demo` (never touches `var/paper`) and makes zero external network calls.

### Option 1: Python (Windows / macOS / Linux)

```bash
python -m pip install -c requirements.lock -e ".[ui]"
python -m trading_system demo
```

Opens **<http://127.0.0.1:8787/>** automatically (use `--no-browser`, `--port 8790`, or `--reset` to re-seed cleanly).

### Option 2: Docker Compose (zero Python setup)

```bash
docker compose -f docker-compose.demo.yml up --build
```

Then open **<http://localhost:8787/>** (runs as a non-root user on a read-only container filesystem).

### Option 3: Hosted read-only demo (Azure Container Apps, Vercel, GitHub/Cloudflare Pages, or Render)

* **Azure Container Apps (live — always-warm, zero cold start):** **[trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io)** — built directly from [`deploy/demo/Dockerfile`](deploy/demo/Dockerfile) (`minReplicas=1`, auto-scaling up to `5` replicas).

* **Vercel Hobby (recommended, fast wake-up):** import the repo directly — [`vercel.json`](vercel.json) + [`api/index.py`](api/index.py) boot the native read-only FastAPI demo on cold start.
* **GitHub Pages / Cloudflare Pages (zero cold start):** export a subpath-safe static bundle with `python scripts/export_static_demo.py --out dist/demo`.
* **Render Blueprint:** connect your fork using [`render.yaml`](render.yaml) (backed by [`deploy/demo/Dockerfile`](deploy/demo/Dockerfile)).

Full 2-minute setup steps for all three options are in [`docs/LAUNCH.md`](docs/LAUNCH.md#1-live-demo-deployment-3-no-card-free-options--2-minutes).

---

## Views at a glance

| Positions & Holdings Map | Risk Limits & Data Quality | Research Forward Ledgers |
|---|---|---|
| [![Positions view](docs/assets/positions.png)](docs/assets/positions.png) | [![Risk & Data view](docs/assets/risk-data.png)](docs/assets/risk-data.png) | [![Research view](docs/assets/research.png)](docs/assets/research.png) |

Seven keyboard-driven views (`1`–`7`, dark/light `T`, compact/expanded `D`, filter `/`): **Desk**, **Positions**, **Orders & Trades**, **Performance**, **Risk & Data**, **Runs & Alerts**, and **Research** — plus matching read-only JSON endpoints (`/api/*`, `/healthz`).

---

## What makes this different

* **Fail-closed free market data:** Official-first NSE bhavcopy (`sec_bhavdata_full` + UDiFF/legacy archives) adjusted only by price-confirmed splits and dividends, cross-checked against Yahoo/Nasdaq. Ambiguous corporate actions (mergers, demergers, rights, delistings) **freeze only the affected holding** for manual review rather than guessing terms or halting unrelated names.
* **330+ honest negative research trials:** Across four pre-registered research rounds accounting for statutory Indian/U.S. fees, slippage, taxes, survivorship bias, and trial counts, **zero strategy variants cleared Deflated Sharpe Ratio (DSR) ≥ 0.90**. Rather than hiding negative results or overfitting, the U.S. paper account was simplified to 100% `SPY` and India to `40% NIFTYBEES + 30% low-volatility + 30% SMA200-guarded momentum` ([strategy-mix decision](docs/decisions/2026-11-strategy-mix.md)).
* **Crash-safe OMS & single latching kill switch:** Deterministic `client_order_id`s, a write-ahead `orders_submitted` barrier (data fetches retry; order submission never auto-retries), same-open sell-credit rollback, SHA-256 hash-chained audit logs, an 8 orders/sec rate limiter (below SEBI's 10/sec retail-algo threshold), and a single latching kill switch that trips automatically at 25% drawdown or on any reconciliation break.
* **Strictly read-only web console:** FastAPI + vendored offline Apache ECharts 5.6.0 (zero CDNs or external fonts, `default-src 'self'` CSP), `GET`/`HEAD` only (`405` on every mutating method), SQLite opened with `file:...?mode=ro` + `PRAGMA query_only = ON`, and `127.0.0.1`-only binding for `trading_system ui`.
* **Single-file SQLite portability & zero-maintenance ticks:** No Postgres, Redis, or background daemons to babysit. One idempotent 15-minute tick (`scheduler --once`) drives NSE (`Asia/Kolkata`) and NYSE/Nasdaq (`America/New_York`) via `zoneinfo` DST-aware exchange calendars, plus daily verified backups with SHA-256 manifests.

---

## Architecture & documentation

* **[Product & System Design Document (`docs/DESIGN.md`)](docs/DESIGN.md)** — full design narrative, 330-trial research takeaways, engineering trade-offs, and 5 Mermaid architecture diagrams.
* **[System Architecture & Safety Model (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)** — package ownership, trust boundaries, safety invariants, and production-readiness checklist.
* **Subsystem guides:** [Web Dashboard](docs/ui.md) · [Operations & Runbook](docs/ops.md) · [Data & Calendars](docs/data.md) · [Strategies](docs/strategies.md) · [Orders & Paper Broker](docs/broker.md) · [Risk & Kill Switch](docs/risk.md) · [Fee/Tax Registry](docs/reference-rates.md) · [Deployment](deploy/README.md) · [Launch Kit](docs/LAUNCH.md).

---

## Running your own paper desk (real free market data)

Install once (creates `.venv`, installs pinned dependencies from `requirements.lock`, validates config, and registers the 15-minute scheduler tick — strictly paper-only):

```powershell
# Windows (Task Scheduler)
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
.\.venv\Scripts\python -m trading_system status
```

```bash
# Linux (systemd user timer)
scripts/install.sh
.venv/bin/python -m trading_system status
```

Manual CLI commands (normally driven automatically by `scheduler --once`):

```bash
python -m trading_system run-daily --market IN               # latest completed NSE session
python -m trading_system run-daily --market US               # latest completed U.S. session
python -m trading_system ui                                  # read-only dashboard on 127.0.0.1:8787
python -m trading_system report                              # static var/paper/reports/dashboard.html
python -m trading_system status                              # kill switch, heartbeat, runs, jobs
python -m trading_system kill-switch on --reason "why"       # halt all trading (`off --reason` to resume)
```

### Default paper accounts & schedule

| Market | Runs at (IST) | Catch-up until | Paper account | Sleeves (from 2026-11-30 month-end rebalance)¹ |
|---|---|---|---|---|
| **India (NSE)** | 19:00 each NSE session | 08:00 next day | ₹10,00,000 (`paper-in`) | 40% `NIFTYBEES` + 30% `in_low_vol` (252d low-vol) + 30% `in_momentum_v1` (SMA200 crash guard → `LIQUIDBEES`), whole shares |
| **U.S. (NYSE/Nasdaq)** | 09:00 morning after session | 18:00 same day | $100,000 (`paper-us`) | 100% `SPY` (`us_buy_hold`, month-end), fractional shares (`0.000001`, $1 min) |

¹ Before `2026-11-30`: IN `in_momentum` 50% + `in_etf_dual_momentum` 50%; US `us_core_satellite` 50% + `us_etf_dual_momentum` 50%. Rationale and rollback: [docs/decisions/2026-11-strategy-mix.md](docs/decisions/2026-11-strategy-mix.md). Signals run on session close; Market-on-Open (MOO) orders fill at the next session's real open in `PaperBroker` with statutory fees and slippage.

### Free data coverage (no API key required)

Everything runs out of the box with zero accounts or API keys. Optional keyed sources (`tiingo`, `alpaca_data`, `sec_edgar` contact) can be added via `python -m trading_system secrets set <name>` (OS keyring or env vars).

| Domain | Default free source | Notes |
|---|---|---|
| **India EOD prices** | NSE bhavcopy (`sec_bhavdata_full` + CM archives) primary, Yahoo `.NS` cross-check/fallback | Back-adjusted only from price-confirmed splits & dividends |
| **U.S. EOD prices** | Yahoo Finance primary, Nasdaq fallback & cross-check | Optional Tiingo / Alpaca market data fallbacks wired |
| **Exchange calendars** | Bundled verified NSE & NYSE calendars + automated weekly/Dec–Jan official sync | Unknown dates fail closed — never guessed |
| **Corporate actions & renames** | NSE `symbolchange.csv` auto-migration; splits/dividends auto-booked; BSE & SEC EDGAR complex actions | Mergers/demergers/rights freeze only that holding for review |
| **Survivorship & reference data** | NSE delisted list + archives; vendored point-in-time S&P 500 membership; optional NSE/SEC XBRL | Full breakdown in [docs/data.md](docs/data.md) |

---

## Development & verification

```bash
python -m pip install -c requirements.lock -e ".[dev,ui]"
python scripts/ci.py                   # dependency lock check + ruff + mypy + full pytest suite
python -m pytest -m "not slow" -q      # fast inner loop (skips tests/e2e)
```

Research scans, backtests, and the four frozen SHA-256-pinned forward paper ledgers live in a separate sibling repository (`../trading-research`) so production never imports or mutates research ledgers; the dashboard reads `[paths] research_dir` strictly read-only.

---

## Disclaimer

**Trading Desk is paper-only software provided strictly for educational, simulation, and software-engineering purposes.** No live brokerage execution is wired in this repository. Historical backtests and synthetic demo figures do not predict future returns, none of the research strategies have a proven statistical edge, and nothing in this repository constitutes investment, tax, regulatory, or legal advice. Before ever evaluating real-money trading, review applicable local regulations (including SEBI retail-algo circulars and RBI LRS rules where relevant) with your broker and a qualified advisor.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 Harsh Kedia.
