# Trading system architecture

A paper-first, production-grade personal trading system for Indian (NSE) and U.S. equities/ETFs.
It runs the frozen research strategies as **separate paper accounts** (the research forward ledgers
in the separate research repository are never touched), with real free market data, a risk engine, an order management
system, a local paper broker, scheduling, alerting and dashboards.

> **Paper only.** LIVE trading is not wired in this build: no packaged configuration or factory path
> creates a live broker, risk configs exclude the `LIVE` mode, and every live path needs explicit,
> multi-step user action (see [Going live](#going-live-not-wired)). Nothing here is investment advice;
> the strategies are research ports with **no proven edge**.

## Package ownership

`trading_system/core` owns the shared immutable models and structural protocols (standard library
only; market-data frames have a date index and `open, high, low, close, adj_close, volume`; order
timestamps are timezone-aware). These contracts do not authorize live trading. Keep frozen research
ledger contents and strategy versions in the research repository (`../trading-research/honest-test/`) unchanged.

| Package | Responsibility | Docs |
|---|---|---|
| `trading_system/core` | Frozen contracts: `Instrument`, `Order`, `Fill`, `AccountSnapshot`, `TargetWeight`, `RiskDecision`; protocols `MarketDataProvider`, `Broker`, `RiskEngine`, `Strategy` | — |
| `trading_system/data` | Free data providers (official-first NSE bhavcopy adjusted from verified actions, Yahoo, Nasdaq; optional keyed Tiingo / Alpaca market data), verified exchange calendars (+ auto-sync), SQLite bar store, data-quality engine with cross-checks, universes; free reference data (NSE delisted list + bhavcopy archives -> point-in-time universe, BSE corporate actions, Nifty TRI, S&P 500 PIT membership, SEC EDGAR fundamentals/delistings, NSE XBRL quarterly financials) | [data.md](data.md) |
| `trading_system/strategies` | Ports of the frozen research strategies + `SleeveAllocator`; parity-tested against the research runners (in the research repository) | [strategies.md](strategies.md) |
| `trading_system/oms` | Planner (targets → orders), order state machine, idempotency, risk forwarding, ledger, reconciliation, EOD statements | [broker.md](broker.md) |
| `trading_system/broker` | `PaperBroker` (next-open fills, Indian/U.S. statutory costs), `DhanBroker` (DhanHQ sandbox / dry-run), `KiteBroker` (dry-run), `AlpacaBroker` (paper), `IBKRBroker` (paper via IB Gateway), audit log, rate limiters | [broker.md](broker.md) |
| `trading_system/risk` | `DefaultRiskEngine` (pre-trade + portfolio controls, latching kill switch, hash-chained audit), LRS tracker | [risk.md](risk.md) |
| `trading_system/ops`, `deploy/` | Config, orchestrator, scheduler, maintenance jobs, alerts, dashboard, backup, CLI, OS packaging | [ops.md](ops.md) |
| `trading_system/ui` | Read-only local web dashboard (`python -m trading_system ui`, 127.0.0.1, GET-only, `mode=ro` SQLite) | [ui.md](ui.md) |
| `trading_system/app` | **Integration**: `components_factory` wiring everything per market; packaged app/risk configs; maintenance jobs | this file |
| `trading_system/live_guard.py` | The single LIVE confirmation secret (`TS_LIVE_CONFIRM`) | — |
| research repository (`C:\Users\harshkedia\Downloads\trading-research`) | Research, backtests and the **frozen** forward paper ledgers in its `honest-test/`; separate Git repo and venv; production never imports it (the dashboard reads `[paths] research_dir`, backups include `paths.backup_extra`) | its `README.md` |

## System diagram

```mermaid
flowchart TB
  subgraph Sched["Scheduling (ops)"]
    T["OS timer / Task Scheduler tick<br/>every 15 min: scheduler --once"] --> O[Orchestrator<br/>run locks, catch-up, idempotency]
    O --> J[Maintenance jobs<br/>calendar sync, universe, rate staleness,<br/>missed runs, backup, disk, heartbeat]
  end
  subgraph Pipe["Daily pipeline per market (IN 19:00 IST, US 09:00 IST)"]
    D[data_refresh<br/>Yahoo + NSE bhavcopy / Nasdaq<br/>SQLite cache + provenance] --> Q[quality_gate<br/>required ETFs, benchmark, holdings]
    Q --> S[settle<br/>SOD equity pin; paper: simulate the open<br/>for earlier MOO orders; OMS sync -> risk]
    S --> ST[strategy_targets<br/>SleeveAllocator: research ports<br/>month-end / initial build]
    ST --> TQ[target_quality<br/>reconciled gate on new buys, capped;<br/>candidate exclusions reported]
    TQ --> P[order_planning<br/>OMS planner: whole shares (IN) / fractional (US), cash buffer,<br/>deterministic client_order_ids; skips reported]
    P --> R[risk<br/>DefaultRiskEngine: limits, drawdown,<br/>daily loss, kill switch]
    R --> X[execute<br/>OMS: rate limit, audit, idempotent submit]
    X --> B[(Broker<br/>paper SQLite / Dhan sandbox / Kite dry-run / Alpaca paper / IBKR paper)]
    X --> RC[reconcile<br/>broker vs OMS ledger + EOD statement]
    RC --> K[enforce_kill_switch<br/>cancel open orders while halted]
    K --> RP[report<br/>equity, benchmark, positions -> dashboard]
  end
  O --> D
  KS[(Single kill switch<br/>var/env/state/KILL_SWITCH.json<br/>+ KILL flag file)] -.checked.-> R
  KS -.checked.-> X
  KS -.read by.-> S
  R -. drawdown / reconciliation latch .-> KS
  RP --> H[var/env/reports/dashboard.html<br/>statements/M/*.json, *.md]
  O --> A[AlertManager<br/>console / file / email / webhook]
```

## Daily flow and timing

| Market | Run (IST) | Why |
|---|---|---|
| IN (NSE) | 19:00 on each NSE session day | NSE closes 15:30 (Muhurat by 16:15); bhavcopy published; next open 09:15 |
| US (NYSE/Nasdaq) | 09:00 the morning after each U.S. session | U.S. close is 01:30 IST (EDT) / 02:30 IST (EST); next open 19:00 / 20:00 IST |

Run times are computed from `Asia/Kolkata` and `America/New_York` session times with `zoneinfo`
(`tzdata` is a dependency on Windows), so U.S. daylight saving needs no change. Signals use the
session's close; orders are market-on-open (MOO) for the **next** session. The paper broker fills them
at that session's real open (plus slippage and statutory costs) when the next run settles. If the
machine slept through a run, the next run replays the missed sessions in order (up to 5 sessions), as
a real broker would have filled the orders at their intended open; orders older than that horizon are
cancelled, never filled late. Rebalances happen at the last session of each month (and an initial build when an account
holds nothing); other days only settle, mark and report.

Accounts (packaged `trading_system/app/config/paper.toml`; override with `pipeline.app_config`):

| Market | Paper capital | Sleeves (allocation) |
|---|---|---|
| IN | ₹10,00,000 | buffered top-30 stock momentum (50%), NIFTYBEES re-weighted to 50% at each month end (50%) |
| US | USD 100,000 | 80% SPY / 20% top-50 stock momentum core-satellite (100%) |

The sleeves above are active from the 2026-11-30 month-end rebalance (dated sleeves, `effective_from` /
`effective_until`; [decisions/2026-11-strategy-mix.md](decisions/2026-11-strategy-mix.md)). Before it the
ETF dual momentum sleeves (LIQUIDBEES / BIL hurdle) held 50% of each account and U.S. core-satellite 50%.

The benchmarks (NIFTYBEES, SPY buy-and-hold) are recorded daily and shown on the dashboard; the
`in_buy_hold`/`us_buy_hold` strategies can also be configured as sleeves.

Per environment, state lives under `var/<env>/state/`:

| Path | Content |
|---|---|
| `ops.sqlite` | run locks/history, steps, alerts, equity and positions for the dashboard |
| `KILL_SWITCH.json`, `KILL`, `kill_switch_audit.jsonl` | the single system kill switch (+ operator flag file, audit) |
| `market_data.sqlite` | cached bars, fetch provenance, revisions, source documents |
| `markets/<M>/paper_broker.sqlite` | paper account (cash, positions, orders, fills, marks) |
| `markets/<M>/oms.sqlite`, `oms_audit.jsonl` | OMS orders/events/ledger, hash-chained audit |
| `markets/<M>/risk/state.json`, `audit.jsonl` | risk engine state and hash-chained decision audit |
| `../reports/statements/<M>/` | end-of-day statements (JSON + Markdown) |

## Safety model

* **Paper first, LIVE impossible by default.** Brokers by environment: `paper`/`backtest` →
  `PaperBroker` (no network writes); `sandbox` → IN: **DhanHQ sandbox** (fallback Zerodha Kite
  **dry-run**: payloads audited, never sent), US: Alpaca **paper** (or IBKR **paper** via IB Gateway when
  configured). A broker without credentials/connectivity is *skipped* with a clear message; the first
  usable one binds the market's state (`markets/<M>/broker_binding.json`) so the OMS ledger never mixes
  accounts. `live` → the factory refuses (`LiveNotWiredError`); the Dhan and IBKR adapters refuse LIVE
  outright, and IBKR also refuses the live ports 4001/7496 and non-paper (`D…`) accounts.
* **One LIVE confirmation mechanism** (`trading_system/live_guard.py`): `TS_LIVE_CONFIRM` must equal
  `I_UNDERSTAND_LIVE_RISK` in addition to `allow_live` in every layer (ops config, broker adapters).
* **One kill switch.** The risk engine's latching kill-switch file *is* the ops kill switch. It is set
  by `python -m trading_system kill-switch on`, by creating the `KILL` flag file, by risk portfolio
  controls (25% drawdown) or by fill-reconciliation failures. While active, planned orders are
  withheld (runs end `blocked` and stay retryable), the OMS cancels every open order (settle and the
  always-run `enforce_kill_switch` step), and the risk engine rejects everything. A corrupt or
  vanished state file counts as active; resetting needs a reason.
* **Risk limits (packaged, per market):** long-only, no leverage (gross ≤ 100%), ≤ 10% per stock,
  ≤ 40% per ETF (cash-equivalent LIQUIDBEES/BIL up to 100%; NIFTYBEES index sleeve ≤ 55%, SPY as the 80/20 core ≤ 85%), daily loss
  3% → no new buys that day, drawdown de-risking (10% → gross 70%, 15% → 40%, 25% → kill switch),
  orders/day, turnover, MOO timing windows, max positions, stale-order and stale-snapshot checks,
  durable audited state. Files: `trading_system/app/config/risk_in.toml`, `risk_us.toml`.
* **Data quality fails closed.** Required instruments (benchmark, all sleeve ETFs, every holding) must
  pass the quality engine and be current; otherwise the run is `blocked` and no orders are planned.
  Candidate stocks failing quality are excluded and reported, never replaced by guesses.
* **Idempotency and crash safety.** Deterministic `client_order_id`s; the OMS never resends known
  orders; a session with submitted orders is never auto-retried; a crash after the broker accepted an
  order is recovered without duplicates (tested). The scheduler never auto-retries order submission;
  data fetches are retried with backoff.
* **Rate limit** below SEBI's 10 orders/second threshold (8/s sliding window) on every submit/cancel.
* **Audit:** OMS, risk and kill-switch logs are SHA-256 hash chains (`verify()` detects edits).

## How to run daily

```powershell
python -m pip install -c requirements.lock -e ".[dev]"  # pinned versions; or the installer (README)
python -m trading_system config validate
python -m trading_system run-daily --market IN        # latest completed NSE session
python -m trading_system run-daily --market US        # latest completed U.S. session
python -m trading_system status                       # kill switch, last runs, next runs, jobs
python -m trading_system report                       # var\paper\reports\dashboard.html
python -m trading_system kill-switch on --reason "..."   # halt; `off --reason "..."` to resume
```

In normal operation the scheduler tick (`scheduler --once`, registered by the installer) decides what
is due; manual commands are only for inspection or recovery. Runbook: [ops.md](ops.md).

## Going to sandbox

Nothing here needs real money or a bank link; step-by-step account setup is in
[brokers-onboarding.md](brokers-onboarding.md). India keeps running on the built-in `PaperBroker` in the
`paper` environment either way.

1. `TS_ENV=sandbox` (or `--env sandbox`). State goes to `var/sandbox/`.
2. India: **DhanHQ sandbox** - getting sandbox credentials now requires a KYC'd Dhan trading account
   (Dhan Cloud login), so without one India sandbox is **not configured** and its sandbox runs are skipped.
   With an account: `python -m trading_system secrets set dhan_client_id` and `... dhan_access_token`
   (24-hour token). Fallback: Zerodha Kite dry-run with `KITE_API_KEY` / `KITE_ACCESS_TOKEN`.
3. U.S.: Alpaca **paper** keys (`secrets set alpaca_key_id` / `alpaca_secret_key`, or
   `ALPACA_API_KEY_ID` / `ALPACA_API_SECRET_KEY`). Orders go to `https://paper-api.alpaca.markets` only.
   Optional: IBKR **paper** through IB Gateway on `127.0.0.1:4002` (`[US] broker = "ibkr_paper"` in a user
   app config; see [broker.md](broker.md)).
4. Verify without placing orders: `python -m trading_system broker check --market IN --env sandbox`
   (and `--market US`). Exit 0 = the broker the next run would use passed every read-only check.
5. Without credentials the sandbox run for that market is recorded as `skipped` with the reason.

## Going live (not wired)

Deliberately absent. Enabling it requires code changes (a live broker path in
`trading_system/app/factory.py`, a risk config that allows `LIVE`), plus `trading.allow_live = true`
in a user config, `TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`, broker approval and everything in the
checklist below.

## Production-readiness checklist (what remains)

| Item | Status |
|---|---|
| 6–12 months of paper evaluation of each sleeve vs. its benchmark (no parameter tuning; compare with the frozen research forward ledgers) | **Not started** — first paper fills at the next sessions (IN 2026-11-08 Muhurat, US 2026-11-09) |
| Static public IP for order APIs (SEBI retail-algo framework; broker IP whitelisting; Dhan: register on web.dhan.co) | Not done (options in [brokers-onboarding.md](brokers-onboarding.md)) |
| Zerodha Kite Connect paid plan (API + market data); replace free Yahoo data for execution-critical prices | Not done |
| Broker live approval: self-developed algos below 10 orders/sec need no exchange registration, but the broker tags them as algo orders; confirm with Zerodha | Not done |
| 2FA/TOTP login and **daily logout**/token expiry handling (Kite tokens expire ~06:00 IST) | Manual login flow only |
| U.S. live broker (Alpaca live or IBKR) under LRS rules — IBKR adapter is PAPER-only; LIVE not wired | Not done |
| Fractional shares (U.S.): paper and Alpaca sandbox plan fractional quantities (`qty_step` 0.000001, USD 1 minimum); Alpaca sends fractional MOO as DAY market orders (no opening auction). India stays whole shares | Done (paper); verify Alpaca fractionable flags before live |
| Chartered accountant review: tax treatment, Schedule FA, Form 67, TCS on LRS remittances | Not done |
| Cost/tax/fee registry (`trading_system/reference/rates.toml`) is hand-maintained; monthly staleness/source-change alerts only | In place; needs periodic human review |
| Off-machine backups (OneDrive/NAS) of `var/backups` | Two local copies: `var/backups` + `[backup] secondary_dir` (point it at a second drive) |
| Corporate actions beyond splits/bonuses/cash dividends (rights, spin-offs, mergers) | Detected on holdings (BSE, SEC filings) by `corporate_action_watch`: the holding is frozen, alerted and listed on the dashboard for manual review (`review-actions resolve`); their terms are never booked automatically |
| Survivorship bias in universes (current listings only) | Production still ranks current listings. Research now has point-in-time NSE (incl. delisted) and S&P 500 universes; bias quantified in the research repository's `honest-test/survivorship-bias/`. U.S. delisted-stock prices still need a paid/signup source |

## Compliance and tax notes (informational — verify with your broker and a CA)

* **SEBI retail algorithmic trading framework** — SEBI circular of **4 February 2025**, effective
  **1 August 2025**. Retail investors may use APIs through their broker; self-developed algorithms
  below **10 orders per second** do not need exchange registration, but the broker tags the orders as
  algo orders; API access requires a **static IP** and **2FA**, and sessions are logged out daily.
  This system rate-limits to 8 orders/second and tags Kite orders (Dhan: `correlationId`; Dhan order APIs
  are also capped at 200/min, 900/h, 6500/day here, below Dhan's 250/1000/7000).
* **Zerodha has no official sandbox**; the Kite adapter's non-live mode is a local dry-run. **Dhan has an
  official developer sandbox** (`https://sandbox.dhan.co/v2`), which the Dhan adapter uses.
* **RBI Liberalised Remittance Scheme**: up to **USD 250,000 per financial year** per resident
  individual across all purposes; **no margin/leverage overseas** — the U.S. book is cash-only
  (enforced by the risk config). TCS applies to remittances above the threshold (tracked by
  `trading_system/risk/lrs.py`; rates flagged unverified).
* **Indian equity taxes** (listed shares/equity ETFs, from 23 July 2024): STCG **20%**; LTCG **12.5%**
  above an annual exemption of **₹1.25 lakh**. **U.S. shares** held by an Indian resident become
  long-term after **24 months** (LTCG 12.5%; short-term at slab rates). Report foreign assets in
  **Schedule FA** and claim foreign tax credit (e.g. U.S. dividend withholding) with **Form 67**.
* Taxes are not modelled in the paper accounts (costs are statutory trading charges only).
