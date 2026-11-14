# Paper-first personal trading system (NSE + U.S.)

This repository contains two things:

1. **`trading_system/` — a production-grade, paper-first trading system** for Indian (NSE) and
   U.S. equities/ETFs: free market data with quality gates, verified exchange calendars, ports of the
   frozen research strategies, an order management system, a risk engine with a single kill switch,
   a local paper broker (plus Kite dry-run / Alpaca paper for sandbox), scheduling, alerts and a
   dashboard. Architecture, safety model, readiness checklist and compliance notes:
   **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.
2. **`honest-test/` and the files below — the research** (scans, backtests and the *frozen* forward
   paper ledgers). The production system never modifies them; it runs its own separate paper accounts.

> **Paper only. LIVE trading is not wired** and stays impossible without deliberate code and
> configuration changes by you. The strategies are research ports with **no proven edge**; nothing here
> is investment, tax or legal advice. Everything stays on this machine: the Git repository has no
> remote and nothing is uploaded.

## Quick start

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1   # venv, install, validate, register the scheduler tick
.\.venv\Scripts\python -m trading_system status
```

Manual operation (normally the scheduler does this):

```powershell
.\.venv\Scripts\python -m trading_system run-daily --market IN   # latest completed NSE session
.\.venv\Scripts\python -m trading_system run-daily --market US   # latest completed U.S. session
.\.venv\Scripts\python -m trading_system report                  # var\paper\reports\dashboard.html
.\.venv\Scripts\python -m trading_system kill-switch on --reason "why"   # halt everything; off --reason to resume
```

**Live web dashboard (read-only)** — overview, positions, order lifecycle and fills, performance vs
benchmark, risk/data quality, runs/alerts and research, auto-refreshing every 60 s at
<http://127.0.0.1:8787/>. It only reads state and can never trade or touch the kill switch
([docs/ui.md](docs/ui.md)):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\open-dashboard.ps1   # starts it and opens the browser
.\.venv\Scripts\python -m trading_system ui                                   # same, from a shell (needs the [ui] extra)
```

| Market | Runs at (IST) | Paper account | Sleeves |
|---|---|---|---|
| IN | 19:00 each NSE session | ₹10,00,000 | buffered top-30 momentum 50% + ETF dual momentum 50% (vs NIFTYBEES) |
| US | 09:00 after each U.S. session | USD 100,000 | 80% SPY / 20% momentum core-satellite 50% + ETF dual momentum 50% (vs SPY) |

Signals use the session close; market-on-open orders fill at the next session's real open in the
paper broker (with statutory costs and slippage). Rebalances happen at month-end (plus an initial build).
India trades whole shares (targets below one share are skipped and reported). The U.S. account trades
**fractional shares** (0.000001 share, USD 1 minimum) like the research, so 0.2% satellite names priced
above their ~USD 200 target are bought instead of skipped. Alpaca does not accept fractional
market-on-open (`opg`) orders: in the Alpaca sandbox a fractional MOO is sent as a DAY market order that
executes at the next open, just after the opening auction ([docs/broker.md](docs/broker.md#fractional-shares)).

* Daily operation and runbook: [docs/ops.md](docs/ops.md) · strategies: [docs/strategies.md](docs/strategies.md)
* Data and calendars: [docs/data.md](docs/data.md) · orders/brokers: [docs/broker.md](docs/broker.md) · sandbox/paper broker accounts (no money): [docs/brokers-onboarding.md](docs/brokers-onboarding.md)
* Risk and kill switch: [docs/risk.md](docs/risk.md) · cost/tax registry: [docs/reference-rates.md](docs/reference-rates.md)
* Code quality review, open refactoring proposals: [docs/code-quality-review.md](docs/code-quality-review.md)
* Sandbox (Kite dry-run, Alpaca paper): [docs/ARCHITECTURE.md#going-to-sandbox](docs/ARCHITECTURE.md#going-to-sandbox)

## Zero-maintenance operation

Install once; after that nothing has to be changed or run by hand.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1     # Windows (default)
scripts/install.sh                                              # Linux (systemd timer)
```

The installer creates `.venv`, installs the package with the pinned versions in `requirements.lock`, validates the config, creates `var/`, registers
one scheduled task `\TradingSystem\Tick` (every 15 minutes, at logon and on resume from sleep; Linux:
a 15-minute systemd timer), runs one tick as a smoke test and prints `status`. It is paper-only and
never enables live trading. Re-running it is safe.

Each tick (`python -m trading_system scheduler --once`) decides from the exchange calendars what is due:

| Market | Runs at | Catch-up until | Why |
|---|---|---|---|
| India (NSE) | 19:00 IST | 08:00 IST next day | after the 15:30 close and bhavcopy (Muhurat closes by 16:15) |
| US (NYSE/Nasdaq) | 09:00 IST, morning after | 18:00 IST | close was 01:30 IST (EDT) / 02:30 IST (EST); next open 19:00 / 20:00 IST |

* **Time zones/DST:** all times are computed from `Asia/Kolkata` and `America/New_York` session times
  with `zoneinfo` (`tzdata` bundled for Windows); no IST offsets are hard-coded for the U.S.
  (tested for every session 2026–2028 and each DST switch).
* **Sleep/restart:** the first tick inside the catch-up window runs a missed session exactly once;
  after the window it is not traded and you get one "missed run" alert. Sessions whose orders were sent
  are never re-submitted automatically; data fetches retry with backoff, order submission never does.
  If the machine sleeps in the evening, install with `-WakeToRun` so the 19:00 IST run and its retries
  happen (otherwise they wait until the laptop wakes).
* **Late official data:** if the session's bhavcopy/bars are not published yet (e.g. a Muhurat
  session), the run is retried every 30 minutes until the catch-up cutoff with a single
  "Waiting for official data" alert per session.
* **Reports:** the EOD statement lists every order planned for the session and every order still
  pending at the broker (quantity, side, symbol, estimated notional), plus targets that produced no
  order (e.g. below one whole share); the dashboard shows the same skipped targets per market.
  `status` shows the last completed tick and any run in progress.
* **Calendars sync themselves:** the official NSE holiday list and the NYSE holiday/early-close page
  are fetched weekly (daily from 1 Dec to 15 Jan until next year is published), validated and stored
  with provenance; past NSE sessions are verified against the bhavcopy archive. Next year's missing
  list is alerted from 1 December; unknown dates fail closed — nothing is guessed.
* **Universes, symbol changes and corporate actions:** official stock lists are refreshed monthly
  (and on every rebalance); NSE symbol changes are applied to held paper positions; splits/bonuses
  and cash dividends are applied to paper holdings automatically; delisted or stale holdings are
  frozen at their last price, reported and never traded.
* **Rates that cannot be auto-fetched** (brokerage, STT, stamp duty, SEC/FINRA fees, tax and LRS
  rules) live in one dated registry with source URLs (`trading_system/reference/rates.toml`); a monthly
  job alerts when an entry is overdue for review or a source page changed. Values are never changed
  automatically ([docs/reference-rates.md](docs/reference-rates.md)).
* **Self-health:** heartbeat each tick and a daily summary, missed-run alerts, daily verified backups
  with rotation, low-disk alerts, data-source fallbacks.
* **Backups, two local copies (no cloud):** the daily verified zip (paper state and ledgers, logs, the
  `honest-test` forward ledgers; caches and `.env` excluded) is written to `var\backups` and
  copied + re-verified to `%USERPROFILE%\TradingSystemBackups\<env>\<installation>` with the same retention
  (at most 30 archives per location). That default copy is on the **same drive**; better (planned):
  point `[backup] secondary_dir` (or `TS__BACKUP__SECONDARY_DIR`) at a USB/second physical drive, e.g.
  `D:\TradingSystemBackups`. Keep both folders private (logs/state contain account ids).
  Restore: `python -m trading_system restore <zip> --target <empty dir>` ([docs/ops.md](docs/ops.md#backups)).
* **Pinned dependencies:** installs use `requirements.lock` (exact tested versions) as pip constraints:
  `pip install -c requirements.lock -e ".[dev]"`; `pyproject.toml` keeps `>=` ranges and CI checks that
  every dependency is pinned within range (`scripts/lock_deps.py --check`).

Check on it with `python -m trading_system status` or `python -m trading_system maintenance --list`.
Emergency stop: `python -m trading_system kill-switch on --reason "<why>"` (or create
`var\paper\state\KILL`). Details: [docs/ops.md](docs/ops.md), [deploy/README.md](deploy/README.md).

## Free data sources: what is covered and what still needs a signup

Everything below runs without any account or API key. Optional keyed sources (Tiingo, Alpaca market
data, the SEC contact e-mail) switch on when configured with `python -m trading_system secrets set <name>`
(OS keyring; or env vars) and are shown as *configured / not configured* on the dashboard. The daily
`reference_data_refresh` and `corporate_action_watch` jobs keep reference data and the corporate-action
review queue current with provenance; details and caveats in [docs/data.md](docs/data.md#free-reference-data-survivorship-corporate-actions-benchmarks-fundamentals).

| Gap | Status | Source now used | Needs signup / paid to close fully |
|---|---|---|---|
| India EOD prices (production) | **Official-first** | NSE bhavcopy (`sec_bhavdata_full` + legacy/UDiFF archives) primary, adjusted with verified splits/bonuses/dividends; Yahoo `.NS` fallback and cross-check; parity proven on a copy of production (same holdings/marks/targets, no orders) | Broker-grade feeds (Dhan/Upstox/Kite). |
| India survivorship (delisted names missing from backtests) | **Covered for research** | NSE `delisted.xlsx` + legacy/UDiFF bhavcopy archives -> point-in-time NSE universe incl. delisted, renamed series merged | - (production strategies still rank current listings by design) |
| India corporate actions (splits, bonuses, dividends, rights, mergers) | **Covered (complex ones by manual review)** | Splits/bonuses/dividends applied automatically (verified against official prices); NSE `symbolchange.csv` renames migrated; BSE mergers/demergers/rights/capital reductions on holdings **freeze the holding + alert** (dashboard review queue), buy-backs alerted | Booking the terms of rights/mergers/spin-offs (never guessed). BSE throttles aggressively (cached, backs off). |
| India company financials | **Covered (optional module)** | NSE filed XBRL quarterly results (revenue, net profit, EPS, assets, equity), point-in-time on the broadcast timestamp; capped, degrades to "unavailable" when Akamai blocks | - |
| India total-return benchmarks (Nifty 50/200/200 Momentum 30) | **Estimated** | Official NSE daily index snapshots (price + dividend yield) -> labelled TRI estimate | Official TRI from niftyindices.com now needs a login. |
| U.S. survivorship (historical index membership) | **Covered** | S&P 500 point-in-time membership (fja05680/sp500, MIT, vendored + monthly refresh) | Prices of delisted/acquired U.S. stocks: **Tiingo (free signup) — wired**: set the key and the survivorship research fills them; Norgate/CRSP/Sharadar paid. |
| U.S. EOD prices | **Covered; optional extras wired** | Yahoo primary, Nasdaq fallback + reconciliation | Tiingo and Alpaca market data (free signups) — wired as optional fallbacks/cross-checks. |
| U.S. fundamentals (point-in-time) | **Covered (optional module)** | SEC EDGAR XBRL companyfacts with filing-date joins: gross profitability, ROE, book-to-market inputs (needs the SEC contact e-mail) | FMP (signup) only for convenience/coverage of non-XBRL history. |
| U.S. renames / delistings / mergers | **Covered with SEC contact** | SEC ticker->CIK history + DEFM14A, SC 14D9 and 8-K 5.01 on holdings -> freeze + review; class-specific Form 25-NSE/25, 15-12B/G, SC TO-T, 8-K 3.01 -> review alert; Nasdaq Trader directories (delisted holdings frozen) | A machine-readable rename feed (Nasdaq Trader's page is JS/Incapsula-gated): FMP/Tiingo/Polygon with signup. |
| Execution-grade India prices, intraday | Not covered | NSE bhavcopy + Yahoo (EOD) | Dhan / Upstox (free with account) or Kite Connect (paid). |
| U.S. broker paper/live | Not covered | local paper broker (Alpaca keys are used for market data only) | Alpaca trading API (paper keys). |
| Phone alerts | Not covered | console/file/email/webhook | Telegram bot (account). |
| Always-on host off this PC | Not covered | Windows Task Scheduler on this machine | Oracle Cloud free tier (account). |

Survivorship-bias measurement for the frozen momentum research: `honest-test\survivorship_bias.py`
(results in `honest-test\survivorship-bias\`, summarized in the research section below).

## Production readiness (what remains before any real money)

6–12 months of paper evaluation without parameter changes; static IP, 2FA and daily logout for
broker APIs; Kite Connect paid plan; broker live approval (SEBI retail-algo framework, circular
4 Feb 2025, effective 1 Aug 2025: self-developed algos under 10 orders/sec need no exchange
registration but are algo-tagged); RBI LRS limit USD 250k/FY with no overseas margin; CA review of
taxes (STCG 20% / LTCG 12.5% above ₹1.25 lakh; U.S. shares long-term after 24 months; Schedule FA;
Form 67). Full checklist: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#production-readiness-checklist-what-remains).
These notes are informational — verify with your broker and a chartered accountant.

## Development

```powershell
python scripts\ci.py          # lock + ruff + mypy + pytest (all packages) + research tests
python -m pytest -m "not slow" -q   # fast inner loop: skips the end-to-end sessions in tests\e2e
```

---

# Research (paper-only)

The single local working folder for the Indian and U.S. research is
`C:\Users\harshkedia\Downloads\paper-trading-demo`. It has a local Git
repository with no remote. `.gitignore` excludes local Python environments, caches, secret
configuration, and the independent nested `backtesting.py` clone.
Saved market data and experiment results remain eligible for version control.

The Indian examples are described below, with longer-term experiments, the
daily Nifty 50/SPY/QQQ paper-signal runner, and the whole-U.S.-market
common-stock breadth scanner in `honest-test\README.md`. U.S. snapshots and
reports are in `honest-test\us-market-experiment`; see the U.S. section there
for their contents and reproduction limitations. This is paper-only research:
no broker connection or real trades are involved.

The Indian main-board NSE breadth scanner and three Indian momentum
experiments are `honest-test\india_market_scan.py` and
`honest-test\india_momentum.py`. They use public NSE universe/bhavcopy
snapshots, free `.NS` histories, sourced Indian delivery/ETF charges and
explicit data-quality exclusions. Outputs are separate in
`honest-test\india-market-scan` and `honest-test\india-momentum`.
See `honest-test\README.md` for the fixed designs, sources, limitations and
commands. The existing Nifty 50 daily signal and forward ledger are unchanged.

The corrected-calendar Indian comparison covers July 2023 through
5 November 2026. Adjusted-proxy returns after estimated trading costs are
145.76% for buffered stock momentum, 48.88% for core/satellite and 72.00%
for ETF dual momentum, versus NIFTYBEES 30.72%. The stock portfolio's
32.47% drawdown and current-listing survivorship bias prevent claims of a
proven edge. Unreliable earlier LIQUIDBEES liquidity blocks a trustworthy
longer ETF test. Both price bases, official price-index references, annual
metrics and separate tax sensitivities are preserved in the Indian reports.
The 6 November daily scan found 892 eligible names: 477 BUY and 415 CASH,
with eight missing latest-bhavcopy symbols explicitly reported.

The forward observation runner is `honest-test\india_forward_paper.py`.
It freezes the adjusted-basis stock and ETF designs plus a NIFTYBEES
benchmark into separate versioned INR10 lakh paper accounts, then records
only future pre-signaled next-open fills and daily marks. Run it daily after
close; the session automation is scheduled for 19:00 IST. Config/code hashes,
idempotent ledgers and daily reports live in `honest-test\india-forward`.
The automation runs V2 via `honest-test\india_forward_v2_guard.py`, which
exits 0 with `waiting_for_data` (writing nothing) when the bhavcopy or
provider closes aren't published yet; frozen hashes are unchanged.
See the forward-test section in `honest-test\README.md` for initialization,
calendar handling (including 8 November Muhurat), commands and limitations.

The U.S. counterpart is `honest-test\us_forward_paper.py`, with frozen
ETF dual-momentum, 80% SPY / 20% stock-momentum and SPY benchmark accounts
of USD100,000 each. Its first pending common fill is 9 November 2026.
The same 19:00 IST automation now runs both markets; U.S. processing uses
the latest completed New York session with DST/holiday/early-close handling.
Reports and versioned idempotent ledgers are in `honest-test\us-forward`.
Missing-data limitations and the frozen SHA-256 are documented in the
research README; no broker or real orders are involved.

## Fictional trading experiment

This folder contains a clone of [Backtesting.py](https://github.com/kernc/backtesting.py)
at commit `ca2e2611621e472542ba90f7243a1fa06a7d7108` (AGPL-3.0) and a separate
`demo.py` script. The script generates fictional prices for one fictional stock;
it does not connect to a broker, place orders, or use real market data.

The moving-average strategy buys when the five-day average crosses above the
20-day average and sells when it crosses below. Signals use closing prices, with
trades filled at the following simulated opening price. The final position is
sold at the final simulated opening price. A buy-and-hold comparison uses the
same starting observation period, whole-share sizing, and fees.

Each buy and sell costs an assumed 0.05% of its value. This does not model taxes,
slippage, the bid-ask spread, dividends, or actual Indian exchange holidays.
The results illustrate mechanics only; they are not a forecast or investment advice.

Run from this folder in PowerShell:

```powershell
.\.venv\Scripts\python.exe -B demo.py
```

The local environment reuses this computer's installed NumPy and pandas and
contains Bokeh. Running the script overwrites the generated CSV and JSON files:
the fictional prices, each strategy's trade ledger, and the result summary.

## Real Nifty 50 example

`check_nifty_2026_11_05.py` applies the same crossover rule to Nifty 50 index
history, using the saved Yahoo Finance history and NSE daily index reports.
The NSE reports verify the signal, entry, and 4–5 November values. The test
starts on 1 September 2026 and keeps the position open at the end rather than
artificially closing it on 5 November. Run it from this folder:

```powershell
.\.venv\Scripts\python.exe -B check_nifty_2026_11_05.py
```

Its output is a historical illustration, not a directional forecast. Nifty 50
is an index, not a directly purchasable security; actual index-tracking products
can have different prices, tracking differences, fees, taxes, and slippage.

To see the same rule across the fully completed sessions of 2–5 November:

```powershell
.\.venv\Scripts\python.exe -B .\check_nifty_week_2026_11_02.py
```

The weekly CSV and JSON show the close-to-close index changes, whether a new
signal occurred, and the continuously marked-to-market simulated position.
They exclude 6 November because the session had not opened at the time of this
check.

To compare the strategy with buy-and-hold over one month:

```powershell
.\.venv\Scripts\python.exe -B .\check_nifty_month_2026_11_05.py
```

The one-month test measures the 6 October opening through the 5 November close,
while earlier history is used only to warm up the moving averages. Both
simulations start with the same cash, enter at the next opening price, and
include the same per-side fee assumption.

## All 25 previously explored indexes

```powershell
.\.venv\Scripts\python.exe -B .\collect_index_month_data.py
.\.venv\Scripts\python.exe -B .\compare_all_index_month.py
```

The `all-index-month` folder contains the full comparison, trade ledger, daily
equity, explicit coverage, source URLs and checksums, and methodology summary.
The universe is the 25 indexes in the earlier index workbook, not every Indian
or worldwide index. All 25 have complete data for the required 45 sessions:
24 NSE indexes from official daily reports and Sensex from BSE's official CSV.
The BSE snapshot was saved with PowerShell because its server rejected the
Python HTTP client; cached sources let the comparison rerun without downloads.

The signal rule remains unchanged. Each test begins in cash, with indicators
warmed up using September data. Orders generated from the 5 October close
onward fill at the next trading session's open. Open end-of-window positions
are valued at the 5 November close less an estimated exit fee; this valuation
is not recorded as a genuine sell signal.

The primary comparison uses full-capital fractional notional exposure, so the
arbitrary index point level does not change the amount of unused cash.
Separate whole-unit columns preserve the assumptions of the earlier examples.
Both methods pay 0.05% on each side; cash earns no interest. These are separate
theoretical index accounts, not actual ETF trades or a combined portfolio.
Taxes, slippage, bid-ask spreads, fund fees, and tracking differences are not
included. The indexes overlap heavily, and a single month does not establish
statistical significance or a reliable trading advantage.

## Longer-term model comparison

The separate `honest-test\compare_trend_model.py` evaluates a fixed 200-session
trend filter against the original 5/20 crossover and buy-and-hold across the
same 25 indexes using cached official 2019–2026 history. It uses next-open
fills, cash-funded fractional positions, and an assumed 0.05% fee on each side.
The evaluation period has already been inspected and is not a fresh holdout.
As of 6 November 2026, the latest official close available is 5 November;
`honest-test\trend-model-comparison\latest_signals.csv` records the resulting
paper-only next-open actions, not executed or measured trades. See
`honest-test\README.md` for methodology, limitations, and results.

The fixed six-rule chronological comparison is `honest-test\walkforward_strategy_experiment.py`;
it reports early, later, and combined periods without parameter tuning. Its
historical results are exploratory and do not establish an edge.

The whole-U.S.-market scanner and the separate fixed-rule, 12–1 momentum
portfolio evaluation are documented in `honest-test\README.md`. The latter
compares a monthly top-decile, inverse-volatility paper portfolio with
buy-and-hold SPY and an equal-weight liquid universe, with next-open fills,
liquidity-scaled costs, walk-forward summaries, and an append-only paper
ledger. The safety-rule retest compares a recoverable 21-session/monthly
SPY-regime drawdown stop with the same portfolio without that stop; it counts
the legacy permanent-lock specification in its three-trial DSR. Corporate-
action and equal-weight accounting findings are in the accompanying data
audit and README. Its historical universe is survivorship-biased because free Yahoo
history does not include today's delisted stocks; results are exploratory,
not evidence of an edge or a recommendation.

`honest-test\survivorship_bias.py` now measures that bias with free point-in-time
data (four new counted trials, 78 in total; nothing frozen was changed). Over
1 Dec 2022 - 5 Nov 2026 the Indian buffered top-30 momentum returned 120.20% on an
official-archive universe including later-delisted names versus 119.41% on
survivors only (negligible bias: the liquidity filter rarely admits names that
later delist). The U.S. top-50 momentum restricted to point-in-time S&P 500
members returned 79.02% versus 160.33% when back-testing today's members - about
81 percentage points of survivorship/look-ahead bias (about 3% of historical
members still lack free prices). Details in `honest-test\README.md`.

`honest-test\momentum_improvements.py` separately evaluates four pre-specified
improvement designs: buffered top-50 momentum among the 500 most liquid
eligible stocks, that portfolio with only a SPY regime overlay, ETF dual
momentum, and an 80% SPY / 20% stock-momentum core/satellite portfolio.
It reports SPY and RSP benchmarks on consistent dividend-adjusted-proxy
and price-only bases, plus a longer ETF window. Outputs and source provenance
are in `honest-test\momentum-improvements`; methodology and limitations are
in `honest-test\README.md`. These experiments do not replace the forward
paper strategy or connect to a broker.

The frozen comparison through 5 November 2026 counts 11 inspected trials.
Liquidity/quality filtering and buffering improve the earlier stock results,
but do not establish an edge over SPY: the 80/20 portfolio's adjusted return
is only 0.77 percentage points higher, with worse Sharpe and drawdown.
The ETF design's 2008–2026 window demonstrates a lower-return/lower-drawdown
tradeoff, not a superior forecast. Both price bases and annual accounting
are saved separately. Run from this folder:

```powershell
.\.venv\Scripts\python.exe -B .\honest-test\momentum_improvements.py
```
