# Product & System Design Document — Trading System (NSE + U.S.)

*This is the narrative design doc for `paper-trading-demo`. If you want the concise reference manual for a specific subsystem, see [`ARCHITECTURE.md`](ARCHITECTURE.md), [`ops.md`](ops.md), [`data.md`](data.md), [`strategies.md`](strategies.md), [`risk.md`](risk.md), [`broker.md`](broker.md), or [`ui.md`](ui.md). Read this file first when coming back to the project after six months and asking "why is it built like this?"*

---

## 1. Why This Exists & Product Overview

### The actual problem

Running a systematic equity strategy by hand is easy for two weeks and quietly falls apart by month three. On a personal Windows laptop, three things go wrong in practice:

1. **Operational drift.** You trade two exchanges on opposite sides of the clock — NSE (closes 15:30 IST) and NYSE/Nasdaq (closes 01:30 IST in EDT, 02:30 IST in EST). The laptop sleeps through an evening run, U.S. daylight saving shifts by an hour, NSE declares a special weekend Budget session or Muhurat session, or bhavcopy arrives late. Without an exchange-calendar-aware scheduler, idempotent order IDs, and bounded catch-up, you either miss rebalances or accidentally double-submit orders.
2. **Self-deception from sloppy backtests.** Free market data breaks silently: Yahoo returns `close=None` rows on the latest session, unadjusted splits look like -50% crashes, delisted companies vanish from today's stock lists (survivorship bias), and running 100 parameter tweaks guarantees something looks great in hindsight.
3. **Accidental real-money risk.** Prototyping a paper simulator in the same codebase that holds broker credentials or a `live` switch is how people send real orders by mistake.

This system exists to run end-of-day (EOD) systematic equity and ETF portfolios across India (NSE) and the U.S. (NYSE/Nasdaq) **hands-off on a single machine, strictly in paper mode**, with real free market data, realistic statutory costs and slippage, strict data-quality gates, crash-safe order management, and an honest audit trail. You install it once (`scripts/install.ps1` on Windows or `scripts/install.sh` on Linux), let the 15-minute scheduler tick drive everything, and inspect what happened in a read-only local web dashboard.

### Explicit non-goals

* **No intraday or high-frequency trading.** Signals are computed from daily closes; orders are Market-on-Open (MOO) for the next session. There is no tick feed, no streaming websocket execution, and no intraday risk loop.
* **No derivatives, shorting, or margin.** Both accounts are long-only cash (delivery/CNC in India; cash-only in the U.S. because RBI's Liberalised Remittance Scheme forbids overseas margin).
* **No live broker wired.** No external broker adapter ships in this build. `PaperBroker` is a local SQLite simulator with zero outbound broker traffic. Trying to run `--env live` raises `LiveNotWiredError` in `trading_system/app/factory.py`.
* **No alpha claims.** None of the 330+ historical strategy trials cleared a strict Deflated Sharpe Ratio (DSR) >= 0.90 hurdle. The strategies running here are ports of frozen research designs being evaluated forward on paper, not proven money-makers.

### Why two separate local repositories

On 15 November 2026 we split the codebase into two sibling Git repositories:

| Repository | Purpose | Virtual env & CI | Touching the other repo |
|---|---|---|---|
| `paper-trading-demo` (this repo) | Production paper-trading runtime, data quality, OMS, risk, scheduler, backups, read-only UI | Own `.venv` (`requirements.lock`), strict `ruff` + `mypy` + `pytest` | Never imports `../trading-research`. Reads `../trading-research/honest-test/` **read-only** for the Research dashboard tab (`[paths] research_dir`) and includes the four forward ledgers in daily backup zips (`paths.backup_extra`). |
| `../trading-research` | Exploratory scans, backtests, survivorship studies, parity tests, and the **four frozen SHA-256-pinned forward paper ledgers** (`india-forward`, `us-forward`, `india-forward-v4`, `india-forward-lv`) | Own venv, relaxed lint on research scripts, parity tests importing `trading_system.strategies` | Holds the frozen ground truth; production never writes into it. |

Keeping research and production in one repo had become actively noisy: 40+ frozen provenance copies under `honest-test/*/versions/*/code/` swamped repo-wide grep and refactors, exploratory scripts needed looser lint rules than OMS/risk code, and mixing research ledgers with production paper accounts made it too easy to accidentally edit a frozen forward test while refactoring the daily pipeline. Splitting them gave production a clean trust boundary and kept the research forward tests immutable.

---

## 2. System Context & Trust Boundaries

The whole system runs locally on one machine. Outbound network traffic is strictly **read-only HTTP GETs** to public/optional market-data endpoints (plus optional alert notifications if configured). Nothing ever opens a broker socket or accepts a mutating HTTP request.

```mermaid
flowchart LR
  subgraph SG_Feeds["External Data Sources (Read-Only HTTP GET)"]
    NSE["NSE Official<br/>Bhavcopy, CM Archives,<br/>Holiday API, Listings, Renames"]
    BSE["BSE India<br/>Corporate Actions and Scrip Master"]
    YFH["Yahoo Finance v8<br/>Daily Bars + Split/Div Events"]
    NDQ["Nasdaq<br/>Quotes, Screener, Trader Directories"]
    OPT["Optional Keyed Sources<br/>Tiingo / Alpaca Market Data<br/>SEC EDGAR (contact header)"]
  end

  subgraph SG_Prod["paper-trading-demo (Local Machine)"]
    SCHED["OS Timer / Task Scheduler<br/>scheduler --once (every 15 min)"]
    PIPE["Daily Pipeline + Maintenance Jobs<br/>Orchestrator → 11 Steps"]
    STATE[("Local State (var/paper/state/)<br/>ops.sqlite, market_data.sqlite<br/>markets/IN and US paper_broker.sqlite, oms.sqlite<br/>risk/state.json, KILL_SWITCH.json")]
    UI["Trading Desk Web UI<br/>127.0.0.1:8787 (FastAPI)<br/>GET/HEAD only, SQLite mode=ro<br/>Offline ECharts + strict CSP"]
    BK[("Verified Backups<br/>var/backups/ + secondary_dir<br/>SHA-256 MANIFEST.json")]
    ALERTS["AlertManager<br/>console / alerts.jsonl / email / webhook"]
  end

  subgraph SG_Research["Sibling Repo: ../trading-research/honest-test/"]
    FWD[("4 Frozen SHA-256 Forward Ledgers<br/>india-forward, us-forward<br/>india-forward-v4, india-forward-lv")]
  end

  subgraph SG_AirGap["Hard Air-Gap (Not Wired)"]
    LIVE["Live Broker APIs<br/>DISABLED: LiveNotWiredError<br/>allowed_modes excludes LIVE<br/>Zero broker network writes"]
  end

  SG_Feeds -->|"polite HttpClient<br/>cache + provenance"| PIPE
  SCHED --> PIPE
  PIPE -->|"atomic writes / SQLite tx"| STATE
  PIPE --> ALERTS
  STATE -.->|"SQLite .backup() copy"| BK
  FWD -.->|"read-only backup_extra"| BK
  STATE -->|"mode=ro / query_only=ON"| UI
  FWD -->|"read-only research_dir"| UI
  PIPE --x|"blocked at factory and risk"| LIVE
```

Four trust boundaries matter here:

1. **Data ingestion boundary:** Every external HTTP response is treated as untrusted. Responses are parsed with strict schema checks, cached with URL/timestamp/SHA-256 provenance, and gated by `QualityGate` before touching strategy or settlement logic.
2. **State write boundary:** Only the CLI / scheduled pipeline writes to `var/paper/state/`. Single-writer locks live in `ops.sqlite` (per-run lock with stale-lock reaping) and in `DefaultRiskEngine` (`state.json.engine.lock`).
3. **UI read-only boundary:** `trading_system/ui/app.py` binds exclusively to `127.0.0.1` (`TrustedHostMiddleware` enforces `127.0.0.1`/`localhost`), rejects every HTTP method except `GET`/`HEAD` with `405`, ships a `default-src 'self'` CSP with vendored ECharts (zero CDN calls), and opens SQLite databases via `file:...?mode=ro` (plus `immutable=1` when no `-wal`/`-shm` exists so a reader never even creates sidecar files) with `PRAGMA query_only = ON`.
4. **Live-execution air-gap:** `trading_system/app/config/risk_in.toml` and `risk_us.toml` exclude `LIVE` from `allowed_modes`; `build_broker()` raises `LiveNotWiredError` for `TradingMode.LIVE` or any broker other than `"paper"`; and even if someone later wires a broker adapter, `trading_system/live_guard.py` requires `trading.allow_live = true` plus `TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`.

---

## 3. Strategy & Product Decisions (What 330+ Trials Actually Taught Us)

Before touching production config, we ran four structured research rounds in `../trading-research/honest-test/` — over 330 historical trials total — tracking trial counts, after-tax returns, statutory Indian/U.S. transaction costs, and Deflated Sharpe Ratios (DSR). **Not a single variant cleared DSR >= 0.90.** That negative result is the most valuable thing the research produced, because it drove every simplification in the `2026-11-30` portfolio mix (`docs/decisions/2026-11-strategy-mix.md`).

### What each research round showed

* **U.S. equities & SEC fundamentals (`us-strategy-research`, `us-sec-research`, 101+ trials):** After costs and short-term capital-gains drag, nothing beat plain `SPY` total return with a credible statistical edge. Running a 50-stock momentum satellite (`us_core_satellite`) plus an ETF rotation sleeve (`us_etf_dual_momentum`) added 50+ tickers of data-quality exposure, fractional-share complexity, and taxable churn without beating the index. Conclusion: retire both active U.S. sleeves and move `paper-us` to 100% `SPY` (`us_buy_hold`, rebalanced at month-end to reinvest dividend cash).
* **India intraday (`0/8` passed holdout):** Eight intraday rule sets were pre-registered and tested on NSE intraday bars. Seven of the eight lost money outright net of brokerage, STT, stamp duty, exchange fees, and realistic slippage; zero passed holdout. That permanently killed any plan to build intraday infrastructure or pay for live tick feeds.
* **India ETF dual momentum (`india-momentum`, 74 trials, DSR 0.81):** The weakest of the India ideas. In practice, a top-3 ETF rotation over a small 7-ETF menu turns into concentrated theme bets — e.g. holding `GOLDBEES`, `MON100`, and `PHARMABEES` at ~15–17% each — and lagged `NIFTYBEES` in the frozen forward test. Conclusion: retire it.
* **India Momentum V2 — adding a simple crash guard (`india-momentum-v2-research`, 106 trials, holdout DSR 0.29):** Unprotected buffered top-30 momentum (`in_momentum` V0) makes good money in bull markets, but it is brutal in crashes: **-73.0%** max drawdown in 2008 and **-36.9%** in COVID 2020. Adding the pre-registered V1 rule — when `NIFTYBEES` split-adjusted close drops below its 200-session SMA, park the sleeve in `LIQUIDBEES` — cut the 2008 drawdown from **-73.0% to -42.3%**, COVID 2020 from **-36.9% to -7.6%**, and 2024–25 to **-14.2%**. On the 2006–2022 holdout, after-tax CAGR rose from 9.6% to 11.9% and Calmar doubled from 0.13 to 0.26.
* **India Multi-Factor — Low Volatility (`india-factors-research`, 118 trials, DSR 0.68):** Among price-only and fundamental factors, plain **252-session Low Volatility** (`in_low_vol`, buffered top-30 from the top-200 ADV63 universe) produced the best risk-adjusted profile without depending on fragile XBRL fundamentals feeds: **12.3%** after-tax CAGR and **-47.3%** max DD across 2006–2022 (vs. V0 9.6% / -73.0% and `NIFTYBEES` 10.5% / -59.7%), and **15.2%** after-tax CAGR / **0.72** Sharpe / **-29.8%** max DD / **0.51** Calmar over 2009–2022 (vs. `NIFTYBEES` 12.6% / 0.44 / -36.3% / 0.35), with low 1.4x/year turnover. Its weakness is lagging sharp momentum rallies (2022–2026: 12.0% vs. V0 21.4% after tax) — which is exactly why pairing it alongside momentum and an index core makes structural sense.

### Strategy mix: before vs. from `2026-11-30`

Both paper accounts transition cleanly at the **2026-11-30** month-end signal session (orders fill MOO at the `2026-12-01` open):

| Market (Account) | Pre-`2026-11-30` mix (`effective_until = 2026-11-30`) | From `2026-11-30` mix (`effective_from = 2026-11-30`) | Benchmark |
|---|---|---|---|
| **IN** (`paper-in`, ₹10,00,000) | `in_momentum` (50%) + `in_etf_dual_momentum` (50%) | **40% `NIFTYBEES`** (`in_buy_hold`, month-end) + **30% `in_low_vol`** (252d low-vol, buffered top-30) + **30% `in_momentum_v1`** (buffered top-30 + `NIFTYBEES < SMA200` → `LIQUIDBEES`) | `NIFTYBEES` |
| **US** (`paper-us`, $100,000) | `us_core_satellite` (50%) + `us_etf_dual_momentum` (50%) | **100% `SPY`** (`us_buy_hold`, month-end) | `SPY` |

### Dated sleeves & per-sleeve incumbent isolation

Two subtle engineering problems showed up when designing the changeover:

1. **Switching mixes without disturbing active November runs.** `Sleeve` in `trading_system/strategies/allocator.py` carries half-open signal-session bounds `[effective_from, effective_until)`. Before `2026-11-30`, the new sleeves are invisible to `SleeveAllocator`, so their initial-build rule cannot fire early and `required_symbols` (`app/factory.py`) only checks the active sleeves plus existing holdings. Every run during the changeover month also verifies on the synced exchange calendar that the changeover date is actually the last session of that month; if an exchange adds a late holiday on 30 Nov, the run fails closed with zero orders rather than drifting off-schedule.
2. **Preventing two stock sleeves from polluting each other's rank-60 buffer.** Both `in_low_vol` and `in_momentum_v1` live inside one account (`paper-in`) and both use a buffered top-30 / keep-within-rank-60 rule. If both strategies read raw account holdings from `PaperBroker`, a low-volatility defensive stock like `ITC` or `HINDUNILVR` would look like an "incumbent" to `in_momentum_v1` and grab a rank-60 retention slot (and vice versa). To solve this cleanly:
   * `SleeveAllocator` emits `last_diagnostics["sleeve_targets"]` (`{sleeve_id: [symbols]}`), which `step_strategy_targets` persists inside each succeeded daily run's summary in `ops.sqlite`.
   * On the next run, `SleeveIncumbentResolver` (`trading_system/app/incumbents.py`) queries `StateStore.succeeded_runs()` (ordered strictly by `session_date DESC` so blocked retries or `--force` replays of older dates never shadow newer targets) and intersects each sleeve's latest target list with live non-frozen broker holdings, walking NSE `symbolchange.csv` via `rename_chain()` if a stock renamed in between.
   * `SLEEVE_PREDECESSORS = {"in_momentum_v1": "in_momentum"}` gives momentum smooth incumbent continuity on `2026-11-30`, while `in_low_vol` starts clean with an empty incumbent set (`set()`) for its first build.

---

## 4. Layered Package Architecture

The codebase is organized in four layers with strict downward dependencies. A November 2026 cleanup (`docs/code-quality-review.md`, P5/P6) centralized all on-disk paths in `trading_system/core/layout.py` and broke apart four oversized modules (`app/factory.py`, `ops/cli.py`, `data/calendar_sync/`, and `ui/production.py`).

```mermaid
flowchart TB
  subgraph SG_UI["Presentation Layer (Read-Only)"]
    UIPKG["trading_system/ui/<br/>app · pages · production · config<br/>market_data · broker_views · research · readonly · server"]
  end

  subgraph SG_Runtime["Integration and Operations Layer"]
    OPS["trading_system/ops/<br/>orchestrator · pipeline · schedule · state<br/>backup · killswitch · notify · maintenance · cli"]
    APP["trading_system/app/<br/>factory · incumbents · runtime · corporate_actions<br/>action_review · completion · data · execution · jobs/ · config/"]
  end

  subgraph SG_Domain["Domain Subsystems"]
    DATA["trading_system/data/<br/>providers/ · calendar_sync/ · quality · store<br/>nse_archive · bse · sec_edgar · universe · symbol_changes"]
    STRAT["trading_system/strategies/<br/>momentum · etf · allocator · signals · registry"]
    OMS["trading_system/oms/<br/>planner · manager · store · state · reconcile · statement"]
    BRK["trading_system/broker/<br/>paper · costs · audit · ratelimit · rounding"]
    RISK["trading_system/risk/<br/>engine · rules · portfolio · kill_switch · lrs · market_hours"]
  end

  subgraph SG_Core["Foundation (Stdlib-Only Contracts and Layout)"]
    CORE["trading_system/core/<br/>models · interfaces · clock · fsutil · layout · quantity"]
    GUARD["live_guard.py · secrets.py · reference/rates.toml"]
  end

  UIPKG -->|"reads SQLite/JSON via StateLayout"| CORE
  UIPKG -.->|"read-only schedule/calendar helpers"| OPS
  OPS -->|"components_factory()"| APP
  APP --> DATA
  APP --> STRAT
  APP --> OMS
  APP --> BRK
  APP --> RISK
  OMS --> BRK
  OMS --> RISK
  SG_Domain --> CORE
  OPS --> CORE
  APP --> CORE
  OPS --> GUARD
  APP --> GUARD
```

Key ownership rules that keep this maintainable:

* **`trading_system/core`** imports only the Python standard library. It owns frozen dataclasses (`Instrument`, `Order`, `Fill`, `AccountSnapshot`, `TargetWeight`, `RiskDecision`), structural protocols (`MarketDataProvider`, `Broker`, `RiskEngine`, `Strategy`), `utc_now`, retrying atomic writes (`fsutil`), quantity math, and the side-effect-free filesystem map (`core/layout.py`: `StateLayout` / `MarketLayout`). Because `core/layout.py` never calls `mkdir()`, the read-only UI and dry-run scripts share the exact same path definitions as the writers without risking accidental directory creation.
* **`trading_system/app`** is the **single composition root**. Domain packages never know about `paper.toml`, `ops.sqlite`, or each other's concrete implementations — `app/factory.py` (`assemble` / `components_factory`) wires them together per market and hands a `Components` bundle to `ops`.
* **`trading_system/app/jobs/`** auto-discovers maintenance jobs via `pkgutil.iter_modules` (`health`, `calendars`, `universe`, `reference_data`, `action_watch`, `rates`). A broken job module is logged and skipped rather than taking down the rest of the scheduler tick.
* **`trading_system/strategies`** never reads files, network, or databases directly — it takes a `MarketDataProvider`, a `universe_provider` callback, and a `holdings_provider` callback. That lets parity tests in `../trading-research` run the exact same production strategy classes against offline historical frames.

---

## 5. Daily Pipeline & Cross-Timezone Schedule

One scheduled task (`\TradingSystem\Tick` on Windows Task Scheduler, or a systemd timer on Linux) runs `python -m trading_system scheduler --once` every 15 minutes, plus at logon and resume from sleep. There is no long-running daemon to monitor or restart on Windows.

All session windows are computed from `Asia/Kolkata` and `America/New_York` via `zoneinfo` (`tzdata` bundled for Windows) using synced official exchange calendars (`ExchangeTradingCalendar`). No U.S. IST offset is hard-coded anywhere, so spring/fall DST transitions happen automatically.

```mermaid
flowchart TB
  subgraph SG_Cadence["Cross-Timezone Cadence (IST Wall Clock via zoneinfo)"]
    IN["India (NSE)<br/>Close 15:30 IST (Muhurat by 16:15)<br/>Run at 19:00 IST | Catch-up until 08:00 IST (13h)<br/>Next Open 09:15 IST (MOO cutoff 09:08 IST)"]
    US["U.S. (NYSE / Nasdaq)<br/>Close 16:00 ET (01:30 EDT / 02:30 EST IST)<br/>Run at 09:00 IST next day | Catch-up until 18:00 IST (9h)<br/>Next Open 09:30 ET = 19:00/20:00 IST (MOO cutoff 09:28 ET)"]
  end

  TICK["15-min Tick: scheduler --once<br/>due_decision() + stale lock reap<br/>Retry DataPendingError every 30 min"]
  IN --> TICK
  US --> TICK

  subgraph SG_Pipe["11-Step Daily Pipeline per Market (ops/pipeline.py)"]
    S1["1. data_refresh<br/>Warm bar store + provenance"]
    S2["2. quality_gate<br/>Required ETFs, benchmark, holdings"]
    S3["3. settle<br/>SOD equity pin, renames/actions,<br/>replay up to 5 missed paper opens"]
    S4["4. strategy_targets<br/>SleeveAllocator + FractionalCompletion<br/>persist sleeve_targets"]
    S5["5. target_quality<br/>Reconciled gate on new buys (cap 100)"]
    S6["6. order_planning<br/>Deterministic client_order_id<br/>whole IN / fractional US, 2% cash buf"]
    S7["7. risk<br/>DefaultRiskEngine + stale approval release"]
    S8["8. execute<br/>Write-ahead orders_submitted barrier<br/>sells first, 8/s rate limit, OMS submit"]
    S9["9. reconcile<br/>Broker vs OMS ledger + EOD statement"]
    S10["10. enforce_kill_switch (always_run)<br/>Cancel all open orders if halted"]
    S11["11. report (always_run)<br/>Equity, benchmark, positions → ops.sqlite"]
    S1 --> S2 --> S3 --> S4 --> S5 --> S6 --> S7 --> S8 --> S9 --> S10 --> S11
  end

  TICK --> S1
  S2 -.->|"stale/unpublished → BLOCKED<br/>(no orders, auto-retried)"| S10
  S9 -.->|"break → latch KILL_SWITCH"| S10
  TICK -.->|"after market runs"| MAINT["Maintenance Jobs<br/>calendar_sync, calendar_verify, universe_refresh,<br/>reference_data_refresh, corporate_action_watch,<br/>rates_staleness, missed_runs, backup, disk_space, daily_heartbeat"]
```

A few details worth remembering about the 11 steps:

* **Why `settle` comes after `quality_gate` and before `strategy_targets`:** `settle` simulates the open for yesterday's MOO orders (or replays up to `MAX_CATCHUP_SESSIONS = 5` missed sessions in chronological order if the laptop was off for a few days), migrates NSE symbol renames, books splits/bonuses/cash dividends with ex-dates up to `session_date`, syncs fills to the OMS and risk engine, and pins start-of-day equity. Only after holdings and cash reflect today's actual state do strategies compute new targets.
* **Non-rebalance days are cheap:** On regular mid-month sessions, `strategy_targets` returns `[]` (unless `FractionalCompletion` has leftover whole-share-skipped buys to finish), so steps 5–8 cleanly short-circuit as `skipped`, while `settle`, `reconcile`, and `report` still mark the portfolio and benchmark every day.
* **`always_run` tail steps:** Even when an earlier step fails or blocks, `enforce_kill_switch` and `report` still run (`critical=False, always_run=True`), so a kill-switch engagement during `reconcile` immediately cancels open orders on the very same run.
* **Sleep & missed runs:** If the laptop sleeps past the catch-up cutoff (`08:00 IST` for IN, `18:00 IST` for US), the session is **not** traded on stale data — `missed_runs` emits a single alert, and any pending MOO orders from earlier days still replay cleanly at their intended session opens during the next run's `settle` step.

---

## 6. Data Quality, Fallback & Corporate-Action Flow

Free market data is usable for paper trading only if you treat every source as fallible and design the fallback, cross-check, and corporate-action boundaries explicitly.

```mermaid
flowchart TB
  subgraph SG_India["India EOD Bars (Official-First)"]
    NSEB["NseBhavcopyProvider<br/>sec_bhavdata_full + CM archive"]
    YIN["YahooProvider (.NS)<br/>Bars + split/dividend events"]
    OFF["OfficialAdjustedProvider (nse_official)<br/>Official prices adjusted only by<br/>price-confirmed splits and dividends"]
    NSEB --> OFF
    YIN -->|"events"| OFF
    OFF -->|"unavailable / unconfirmed split"| YIN
    XIN["SourceAwareReference<br/>nse_official checked vs Yahoo<br/>Yahoo checked vs raw bhavcopy"]
    OFF --> XIN
    YIN --> XIN
  end

  subgraph SG_US["U.S. EOD Bars"]
    YUS["YahooProvider (primary)"]
    TII["TiingoProvider (optional key)"]
    ALP["AlpacaDataProvider (optional keys)"]
    NDQP["NasdaqProvider (fallback + reference)"]
    YUS -->|"fail"| TII
    TII -->|"fail"| ALP
    ALP -->|"fail"| NDQP
    XUS["Reconcile vs Nasdaq<br/>(+ non-blocking Tiingo/Alpaca checks)"]
    YUS --> XUS
    TII --> XUS
    ALP --> XUS
    NDQP --> XUS
  end

  CACHE[("BarStore (market_data.sqlite)<br/>StoreBackedProvider: 5-session overlap<br/>coverage.end stops at last finite close")]
  XIN --> CACHE
  XUS --> CACHE

  subgraph SG_Gating["Tiered Gating and Holdings Protection"]
    TIER["TieredProvider"]
    REQ["Required Symbols<br/>benchmark, active sleeve ETFs, holdings"]
    CAND["Candidate Pool Scan<br/>NseLiquidityUniverse (300)<br/>NasdaqScreenerUniverse (700)"]
    QG["QualityGate (reconciled)<br/>Core fail → BLOCK run<br/>Held stock fail → HoldingsGuard"]
    TQ["step_target_quality<br/>Reconciled check on new buys (cap 100)<br/>Bad buy withheld; holdings untouched"]
    CACHE --> TIER
    TIER --> REQ
    REQ --> QG
    TIER --> CAND
    CAND -->|"single-source checks;<br/>exclude bad (over 20% fails run)"| TQ
  end

  subgraph SG_Guard["HoldingsGuard and CorporateActionProcessor"]
    REN["NSE symbolchange.csv<br/>Auto-migrate position, OMS,<br/>risk books, frozen.json"]
    SD["Verified Splits / Bonuses /<br/>Cash Dividends<br/>Auto-booked before open (paper)"]
    CMPX["Complex Actions and Delistings<br/>BSE mergers/demergers/rights<br/>SEC DEFM14A / SC 14D9 / 8-K 5.01<br/>Missing listings / stale data"]
    FREEZE["Freeze Holding (frozen.json +<br/>corporate_action_review.json)<br/>Valued at last mark, excluded from<br/>strategies and planner; account keeps running"]
    QG --> REN
    QG --> SD
    QG --> CMPX
    CMPX --> FREEZE
  end
```

### Concrete details that prevent silent corruption

* **Why India is official-first (`OfficialAdjustedProvider`):** Yahoo's `.NS` feed occasionally misses splits, reports weird zero-volume bars, or skips special NSE sessions (like the Sunday `2026-02-01` Budget session). `nse_official` takes raw OHLCV directly from NSE's `sec_bhavdata_full` (with the UDiFF/legacy CM archive as fallback) and back-adjusts historical closes using Yahoo corporate-action events **only when** `previous close / ex-date open` confirms the split ratio (`nse_archive.adjustment_factors`). If a split is unconfirmed, `nse_official` refuses the symbol rather than emitting a half-adjusted series, and `FallbackProvider` drops down to Yahoo (reconciled against the raw bhavcopy).
* **The Yahoo partial-bar (`close=None`) trap:** After NSE closes, Yahoo sometimes publishes today's row with valid timestamps/OHL stubs and `close=None`. Earlier, two things went wrong at once: `reconcile_closes()` treated `NaN` vs. NSE's real close as a hard mismatch (failing the quality check on a completely healthy official bar), and `StoreBackedProvider` advanced `coverage.end` to that date, permanently caching the partial row so it never re-fetched! The fix (commit `5e82cc3`) drops non-finite reference closes inside `reconcile_closes()` (so a missing Yahoo close merely warns as unreconciled instead of failing) and makes `StoreBackedProvider._last_complete_date()` cap `coverage.end` at the last bar with a finite close.
* **Required vs. candidate vs. `target_quality`:** Running cross-source reconciliation on 300–700 candidate stocks every rebalance would hammer free APIs and get rate-limited. `TieredProvider` solves this in two passes: required symbols (benchmark, active sleeve ETFs, and every current holding) always take the reconciled path; candidate scans use the single-source quality-gated provider (bad candidates are excluded and logged; if >20% fail, the strategy aborts); then `step_target_quality` runs full reconciled checks on the actual **new buy** targets (up to 100, largest weights first) and withholds any failing buy without touching existing holdings.
* **Automatic vs. manual corporate actions (`HoldingsGuard`):**
  * **Automatic:** NSE symbol renames (`symbolchange.csv`) migrate holdings, marks, OMS ledgers, risk books, and `frozen.json` entries while cancelling open orders under the old ticker. Splits/bonuses and cash dividends whose ex-date falls after the holding opened are applied atomically before the simulated open so a sell at the ex-date open still receives the dividend.
  * **Freeze for human review:** Mergers, demergers, rights issues, capital reductions, resolution plans (from BSE cached corporate actions), and U.S. mergers/tender offers/changes in control (SEC EDGAR `DEFM14A`, `SC 14D9`, `8-K 5.01`) have cash/stock election terms this code must never guess. `corporate_action_watch` writes them to `corporate_action_review.json`, and `HoldingsGuard` freezes just that single holding in `frozen.json` (valued at its last mark, excluded from strategies and order planning) while letting the rest of the account trade normally. Core instruments (`NIFTYBEES`, `LIQUIDBEES`, `SPY`, active sleeve ETFs) are **never** frozen — if a core instrument has bad data, the whole run fails closed.

---

## 7. Order Lifecycle, Risk Sizing & Crash Safety

Every order flows through one state machine (`trading_system/oms/state.py`), one `OrderManager`, and one `DefaultRiskEngine`.

```mermaid
stateDiagram-v2
  [*] --> NEW : plan_rebalance() + deterministic client_order_id
  NEW --> SUBMITTED : risk approved + orders_submitted barrier + 8/s rate limit + broker ok
  NEW --> REJECTED : risk rejected / kill switch / withdrawn absent at broker
  NEW --> CANCELLED : withdrawn before reaching broker
  SUBMITTED --> PARTIALLY_FILLED : partial MOO fill (max_participation cap)
  SUBMITTED --> FILLED : full MOO fill at next session open
  SUBMITTED --> CANCELLED : kill switch / rename / operator / catch-up horizon passed
  SUBMITTED --> REJECTED : broker RMS rejects unfunded buy at fill time
  SUBMITTED --> EXPIRED : unfilled MOO day order expired at close
  PARTIALLY_FILLED --> FILLED : remainder filled at subsequent open
  PARTIALLY_FILLED --> CANCELLED : cancelled before completion
  PARTIALLY_FILLED --> EXPIRED : day order expired
  FILLED --> [*]
  CANCELLED --> [*]
  REJECTED --> [*]
  EXPIRED --> [*]
```

### Crash safety & idempotency invariants

1. **Deterministic `client_order_id` (`oms/planner.py`):** Derived from `(strategy_id, as_of, symbol, side, quantity, run_tag)`. Re-running a session after a crash generates the exact same order IDs; `OmsPlanner` skips IDs already recorded in `oms.sqlite`, and refuses to plan (`PlanningError`) if stray open orders from a different plan exist.
2. **Write-ahead `orders_submitted` barrier (`ops/pipeline.py`, `ops/state.py`):** Right before `step_execute` hands orders to `OmsExecutor`, it atomically sets `orders_submitted = 1` on the run row in `ops.sqlite` (verifying it still holds the active run lock — if the lock was reaped as stale, approvals are withdrawn and `LockLostError` aborts with nothing sent). Once `orders_submitted = 1`, the orchestrator **never** auto-retries that session. Data fetches retry with backoff; order submission never does.
3. **Stale-approval withdrawal on crash recovery (`release_stale_approvals`):** If the process dies *between* `step_risk` (which reserved cash/limits in `risk/state.json`) and `step_execute` (before the OMS persisted anything), a recovery run would normally see every deterministic order ID rejected as a duplicate and leave stale open reservations blocking future trades. On retry, `step_risk` checks `oms.sqlite`: because `OrderManager` persists every order *before* calling the broker, an absent OMS record proves the order never left the process, so `DefaultRiskEngine.withdraw_approval()` safely releases those reservations.
4. **Same-open sell proceeds (`credit_pending_sells`) with failure rollback:** In the paper simulator, MOO sells execute before MOO buys at the same open (`PaperBroker.process_session`), and an unfunded buy is rejected at fill time (never negative cash); likewise a sell whose fees exceed cash plus its proceeds is rejected (or, after a partial fill, cancelled) with reason `insufficient cash to cover sell fees`, leaving cash and holdings unchanged. When `limits.credit_pending_sells = true` (explicitly restricted to `SELL_CREDIT_BROKERS = frozenset({"paper"})` in `app/factory.py` and forced off for any non-paper broker), MOO sells approved in the same planning run credit buys at `ref_price * (1 - 1% buffer) - estimated fees`. `OmsExecutor` always submits sells first; if any sell is not accepted, it calls `risk.revoke_sell_credit()` and re-runs every subsequent unsent buy through a fresh `risk.check()` via `_recheck_buy()` so buys are trimmed or rejected instead of left unfunded.
5. **Reconciliation break → latching kill switch:** After execution (and on settle), `OmsReconciler` compares the OMS internal ledger against broker cash, positions, and fills. Any discrepancy outside `cash_tolerance` (`₹1.00` IN / `$0.50` US) — or any unknown/late/overfilled execution reported to `DefaultRiskEngine.on_fill()` — latches the single system kill switch (`KILL_SWITCH.json`), halts all subsequent sessions, and triggers `enforce_kill_switch` to cancel open orders. A corrupt or missing `KILL_SWITCH.json` fails closed as engaged.
6. **Hash-chained audit trails & rate cap:** `oms_audit.jsonl`, `risk/audit.jsonl`, and `kill_switch_audit.jsonl` are SHA-256 hash chains verified on startup (`verify_audit_on_start = true`). Every broker submit/cancel goes through `RateLimiter` capped strictly at **8 orders/second** (hard-validated below SEBI's 10 orders/second retail algo threshold).

### Packaged risk limits (`risk_in.toml` & `risk_us.toml`)

Verified directly against `trading_system/app/config/risk_in.toml` and `risk_us.toml`:

| Control | India (`risk_in.toml`) | U.S. (`risk_us.toml`) | Why this number |
|---|---|---|---|
| `allowed_modes` | `BACKTEST`, `PAPER`, `SANDBOX` | `BACKTEST`, `PAPER`, `SANDBOX` | `LIVE` intentionally absent; factory enforces it |
| `max_gross_exposure` | `1.0` (100%) | `1.0` (100%) | Long-only cash; RBI LRS prohibits overseas margin |
| `max_position_weight` (single stock) | `0.10` (10%) | `0.10` (10%) | Stock sleeves size names at ~1–2% |
| Position overrides (ETFs / core) | `IN:NIFTYBEES = 0.55`, `IN:LIQUIDBEES = 1.0`, other ETFs `0.40` | `US:SPY = 1.0`, `US:BIL = 1.0`, sector/asset ETFs `0.40` | Covers 40% NIFTYBEES core + drift, 100% SPY, and 100% defensive cash ETF |
| `max_positions` | `130` | `60` | IN holds up to 62 steady-state + up to 60 pending new buys before same-open sells settle |
| `max_orders_per_day` | `150` | `120` | 3-pillar IN month-end rebalance can emit ~124 orders (sells + trims + buys) |
| `max_order_pct_equity` | `0.55` | `1.0` | Allows building 40% NIFTYBEES / 50% LIQUIDBEES (IN) or 98% SPY + 1% buffer (US) |
| `max_order_notional` / `min_order_notional` | ₹6,00,000 / ₹1,000 | $150,000 / $10 | Headroom for full index-sleeve build with account growth |
| `max_turnover_pct_per_day` | `2.0` (200%) | `2.0` (200%) | Covers full sell + full buy on a strategy changeover |
| `market_order_price_buffer_pct` / `price_collar_pct` | `0.01` / `0.05` | `0.01` / `0.05` | MOO buys sized at close + 1%; 5% collar on limit orders |
| `allow_downsize` / `credit_pending_sells` | `true` / `true` (paper only) | `true` / `true` (paper only) | Monotone sizing rules binary-search largest valid lot; sell credit locked to `paper` |
| Daily loss limit | `-3%` (`block_buys`, 06:00 IST boundary) | `-3%` (`block_buys`, 06:00 IST boundary) | 06:00 IST boundary avoids splitting the overnight U.S. session |
| Drawdown de-risking | `10% -> 0.70`, `15% -> 0.40`, `25% -> 0 + kill_switch` | `10% -> 0.70`, `15% -> 0.40`, `25% -> 0 + kill_switch` | Progressive gross caps from HWM; 25% latches the kill switch |
| MOO cutoff / max lead / `stale_order_hours` | 7 min (09:08 IST) / 120 h / 120 h | 2 min (09:28 ET) / 120 h / 120 h | 120 h covers long holiday weekends; unresolved orders beyond 120 h block trading |
| `allow_inferred_start_of_day` / `verify_audit_on_start` | `false` / `true` | `false` / `true` | Prior-close equity must be pinned; tampered audit logs latch the engine |

---

## 8. Key Engineering Trade-offs ("Why We Built It This Way")

### SQLite everywhere instead of Postgres or Parquet

Every durable store (`ops.sqlite`, `market_data.sqlite`, `reference.sqlite`, `paper_broker.sqlite`, `oms.sqlite`) is a plain SQLite file using Python's stdlib `sqlite3`.

* **Why:** Zero services to install or keep running on a Windows ARM64 laptop, full ACID transactions, WAL mode for concurrent reads from the dashboard, and one-line consistent hot snapshots via `sqlite3.Connection.backup()` (`trading_system/ops/backup.py`). You can zip `var/paper/` onto a USB stick or restore it onto another machine with no database dump/restore dance.
* **What we gave up:** Multi-host concurrency and columnar analytics speed. Neither matters for two EOD equity accounts with ~60–100 positions and <500 KB/day of writes.

### Read-only localhost dashboard instead of an admin control panel

`trading_system/ui` renders seven views (`Desk`, `Positions`, `Orders & Trades`, `Performance`, `Risk & Data`, `Runs & Alerts`, `Research`) at `http://127.0.0.1:8787/` with offline vendored Apache ECharts 5.6.0, in-memory `SnapshotCache` keyed on file mtime/size fingerprints, and zero write endpoints.

* **Why:** As soon as a browser UI can flip the kill switch, trigger orders, or resolve corporate actions, you inherit CSRF, session auth, accidental double-clicks, and stale browser tab state. Keeping every mutating action in the CLI (`kill-switch`, `run-daily`, `review-actions resolve`) means the web UI has zero blast radius — it literally cannot alter state even if there were a template bug.
* **What we gave up:** One-click buttons in the browser. For a personal EOD system you check once or twice a day, running a CLI command for rare state mutations is a welcome speed bump.

### Frozen research ledgers kept out of production databases

Production runs its own paper accounts (`paper-in`, `paper-us`) while `../trading-research/honest-test/` runs four independent SHA-256-pinned forward ledgers (`india-forward`, `us-forward`, `india-forward-v4`, `india-forward-lv`).

* **Why:** Production needs operational features the frozen research scripts deliberately omit (kill switch, risk caps, whole-share rounding in India, dated strategy changeovers, corporate-action freezes). Running both lets us compare production paper returns against the untouched research benchmark on the dashboard and immediately spot implementation drift or friction drag.

### Real bugs caught during dogfooding & audits

Several non-obvious pieces of this design exist purely because we hit real failures on live paper data:

1. **Whole-share rounding vs. fractional U.S. shares (`app/completion.py`):** Early U.S. runs had 50 satellite stocks at 0.2% weight each (~$200 target on a $100k account). With whole shares, every stock trading above $200 was silently skipped. Enabling fractional shares (`qty_step = 0.000001`, `$1` minimum) fixed future plans, and `FractionalCompletion` finished buying the previously skipped names without forcing an unplanned mid-month sell-off. In India, NSE stays whole-share — on the `2026-11-24` dry run for the 40/30/30 mix (~₹9,462/stock target), high-priced shares like `BAJAJ-AUTO` (₹10,643) and `ULTRACEMCO` (₹12,650) still fall below one share and are explicitly reported as skipped targets rather than hidden.
2. **The 48% cash trap on strategy changeover (`credit_pending_sells`):** Before commit `0476cb7`, the `2026-11-30` changeover dry run sold retired ETFs and satellite stocks (~47% of IN equity, ~48% of US equity), and the risk engine rejected or downsized the matching buys because it only counted pre-open cash (~4–5%). The account would have sat nearly half in cash for a full month. Adding `credit_pending_sells` (strictly gated to `PaperBroker`, with sell-first ordering and `_recheck_buy()` rollback if any sell fails) brought dry-run approval to 64/64 IN orders and 54/54 US orders.
3. **Yahoo `close=None` partial bars (`commit 5e82cc3`):** During the changeover audit, 8 India buy targets were falsely withheld because Yahoo had returned a stub latest-session bar with `close=None`, which broke `reconcile_closes()` against healthy NSE bhavcopy data and got pinned into `StoreBackedProvider`'s coverage range. Filtering non-finite reference closes and holding `coverage.end` at the last finite close dropped withheld targets from 8 to 0.
4. **One delisted stock halting the entire book (`HoldingsGuard`):** Early fail-closed quality gating meant a single suspended or delisted small-cap holding blocked `quality_gate` for the whole market every day until manual intervention. Splitting *core* symbols (always fail closed) from *held individual stocks* (freeze at last mark in `frozen.json` + alert; auto-unfreeze if clean data returns) kept safety intact without bricking the daily pipeline.
5. **Changeover audit edge cases (`commit 5e82cc3`):** Auditing the `2026-11-30` transition caught four more quiet traps: retired ETFs staying in `required_symbols` forever after being sold (fixed by scoping `required_symbols` to `allocator.active_sleeves(session_date)`), blocked retries or `--force` replays shadowing `latest_sleeve_targets()` in `ops.sqlite` (fixed via `succeeded_runs()` ordered by `session_date DESC`), India `max_positions` (90) and `max_orders_per_day` (120) being too tight for a simultaneous 60-stock rebalance (raised to `130` and `150`), and `Pages.risk()` crashing when `order_planning` stored `"skipped": "no targets"` on quiet mid-month days.

---

## 9. On-Disk State Layout & Operator Quick Reference

### Directory layout (`var/paper/`, defined in `trading_system/core/layout.py`)

```text
var/
├── backups/                              # Primary verified zip archives (MANIFEST.json + SHA-256, max 30)
└── paper/
    ├── logs/
    │   ├── trading-system.jsonl          # Structured JSON logs (rotated 10 MB x 10; secrets redacted)
    │   ├── alerts.jsonl                  # File alert channel history
    │   └── task-*.log                    # Windows Task Scheduler wrapper output
    ├── reports/
    │   ├── dashboard.html                # Static HTML summary report
    │   └── statements/
    │       ├── IN/eod_YYYY-MM-DD_paper.{json,md}
    │       └── US/eod_YYYY-MM-DD_paper.{json,md}
    └── state/
        ├── ops.sqlite                    # Run locks, run/step history, sleeve_targets, equity & position snapshots
        ├── market_data.sqlite            # Cached OHLCV bars, provenance, revisions, bhavcopy documents (re-fetchable)
        ├── KILL_SWITCH.json              # Single authoritative kill switch (corrupt/missing fails closed)
        ├── KILL                          # Optional operator flag file (creating it engages kill switch)
        ├── kill_switch_audit.jsonl       # SHA-256 hash-chained kill-switch log
        ├── heartbeat.json                # Last scheduler tick timestamp & status
        ├── maintenance.json              # Per-job last run & status
        ├── missed_runs.json              # Alerted missed-session tracker
        ├── calendars/                    # Synced NSE/NYSE snapshots (nse.json, nyse.json, history/, raw/)
        ├── universe/
        │   ├── IN/                       # Official EQUITY_L / ETF listings, isins.json, symbolchange.csv, removed.json
        │   └── US/                       # Nasdaq Trader listings snapshots, removed.json
        ├── reference/
        │   ├── reference.sqlite          # Cached reference tables (Nifty TRI snapshots, etc.)
        │   ├── IN/                       # delisted.xlsx, bse/ corporate actions, tri/
        │   └── US/                       # sp500/ PIT membership, sec/ filings (if TS_SEC_CONTACT set)
        └── markets/
            ├── IN/
            │   ├── paper_broker.sqlite   # Paper cash, positions, orders, fills, marks (DO NOT DELETE)
            │   ├── oms.sqlite            # OMS order state machine, fills, internal ledger (DO NOT DELETE)
            │   ├── oms_audit.jsonl       # SHA-256 hash-chained OMS audit log
            │   ├── frozen.json           # Currently frozen holdings (delisted / stale / under review)
            │   ├── corporate_action_review.json  # Pending complex corporate actions for human review
            │   └── risk/
            │       ├── state.json        # HWM, SOD equity, open reservations, strategy books (DO NOT DELETE)
            │       └── audit.jsonl       # SHA-256 hash-chained risk decision log
            └── US/                       # Same per-market structure as markets/IN/
```

**What is sacred vs. rebuildable:**

* **Never delete manually (always backed up):** `ops.sqlite`, `markets/*/paper_broker.sqlite`, `markets/*/oms.sqlite`, `markets/*/risk/state.json`, `KILL_SWITCH.json`, `*_audit.jsonl`, `frozen.json`, `corporate_action_review.json`.
* **Safe to wipe/re-fetch if corrupted:** `market_data.sqlite`, `calendars/`, `reference/`, `universe/`, `reports/dashboard.html` (recreated on the next run / maintenance tick).
* **Backups:** Daily `backup` job writes verified zips to `var/backups/` and copies + re-verifies them to `[backup] secondary_dir` (default `~/TradingSystemBackups/<env>/<repo-hash>/`, max 30 archives per location). Point `secondary_dir` at a second physical/USB drive so a single disk failure cannot wipe both copies.

### Operator cheat sheet

All commands run from the repository root using `.venv\Scripts\python` (Windows) or `.venv/bin/python` (Linux):

| Task | Command |
|---|---|
| Check overall health, kill switch, last & next runs | `python -m trading_system status` |
| List maintenance jobs & last results | `python -m trading_system maintenance --list` |
| Open the read-only Trading Desk web UI (`127.0.0.1:8787`) | `powershell -ExecutionPolicy Bypass -File deploy\windows\open-dashboard.ps1` (or `python -m trading_system ui`) |
| Run a manual daily catch-up (only if due) | `python -m trading_system run-daily --market IN --if-due` (or `--market US`) |
| Dry-run a session without sending orders | `python -m trading_system run-daily --market IN --dry-run` |
| Emergency halt (stops all orders, cancels open ones) | `python -m trading_system kill-switch on --reason "<why>"` (or create empty `var\paper\state\KILL`) |
| Resume after resolving an incident | `python -m trading_system kill-switch off --reason "<what was verified>"` |
| Inspect / resolve frozen corporate actions | `python -m trading_system review-actions list` / `review-actions resolve --market IN --symbol XYZ --reason "..."` |
| Dry-run a strategy changeover on a copy of `var/paper` | `python -B scripts\changeover_dry_run.py --source var\paper --work <empty_dir>` |
| Create or restore a verified backup | `python -m trading_system backup` / `python -m trading_system restore <archive.zip> --target <empty_dir>` |
| Run full local CI (lockfile, ruff, mypy, pytest) | `python scripts\ci.py` (fast loop: `python -m pytest -m "not slow" -q`) |

**Rolling back a strategy mix:** Before the changeover session runs, `git revert` (or shifting `effective_from`/`effective_until` in `trading_system/app/config/paper.toml` to a later month-end) is clean because nothing has traded yet. **After** a changeover has filled, do *not* simply delete the new sleeves — retired sleeves holding zero positions would trigger their initial-build rule mid-month. Instead, schedule a fresh month-end changeover using `effective_until` / `effective_from` (see [`docs/decisions/2026-11-strategy-mix.md`](decisions/2026-11-strategy-mix.md#rollback)).

### Before any real money (short gate)

This repo is intentionally paper-only. Moving even a small real-money account off the simulator requires clearing an explicit gate first: **6–12 months of untouched paper evaluation** (comparing both production accounts and the four frozen research ledgers against `NIFTYBEES` and `SPY` without parameter tinkering), wiring a real broker adapter with **static IP whitelisting, 2FA/TOTP, and daily logout**, verifying **broker-grade market data** and **SEBI retail-algo order tagging** (circular of 4 Feb 2025, effective 1 Aug 2025; self-developed algos under 10 orders/s need no exchange registration), confirming **RBI LRS** rules (USD 250k/FY, no overseas margin), and getting a **Chartered Accountant review** of Indian/U.S. capital-gains tax, Schedule FA, and Form 67. See [`docs/ARCHITECTURE.md#production-readiness-checklist-what-remains`](ARCHITECTURE.md#production-readiness-checklist-what-remains) for the full checklist and compliance notes.
