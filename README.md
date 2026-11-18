# Paper-first personal trading system (NSE + U.S.)

This repository contains **`trading_system/` — a production-grade, paper-first trading system** for Indian (NSE) and
U.S. equities/ETFs: free market data with quality gates, verified exchange calendars, ports of the
frozen research strategies, an order management system, a risk engine with a single kill switch,
a local paper broker (plus Kite dry-run / Alpaca paper for sandbox), scheduling, alerts and a
dashboard. Architecture, safety model, readiness checklist and compliance notes:
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

The research (scans, backtests, the *frozen* forward paper ledgers and the early one-off index
studies) lives in a **separate local repository**, `C:\Users\harshkedia\Downloads\trading-research`, with its own venv and CI
(see its `README.md`). Production never imports it and never modifies it; it runs its own separate paper
accounts. The dashboard shows the research forward tests read-only from `[paths] research_dir` and the daily
backup includes their ledgers (`paths.backup_extra`).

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
| IN | 19:00 each NSE session | ₹10,00,000 | buffered top-30 momentum 50% + NIFTYBEES 50% (vs NIFTYBEES)¹ |
| US | 09:00 after each U.S. session | USD 100,000 | 80% SPY / 20% momentum core-satellite 100% (vs SPY)¹ |

¹ From the 2026-11-30 month-end rebalance (orders at the 2026-12-01 open). Until then: IN momentum 50% +
ETF dual momentum 50%; US core-satellite 50% + ETF dual momentum 50%. Why and how to roll back:
[docs/decisions/2026-11-strategy-mix.md](docs/decisions/2026-11-strategy-mix.md).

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
  research forward ledgers from the research repository; caches and `.env` excluded) is written to `var\backups` and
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

Survivorship-bias measurement for the frozen momentum research: `honest-test\survivorship_bias.py` in the
research repository (results and summary there).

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
python scripts\ci.py          # lock + ruff + mypy + pytest (all packages); research tests run in the research repo
python -m pytest -m "not slow" -q   # fast inner loop: skips the end-to-end sessions in tests\e2e
```

---

# Research (paper-only, separate repository)

All research moved on 15 November 2026 (history preserved) to `C:\Users\harshkedia\Downloads\trading-research`:
`honest-test/` (studies, backtests and the three frozen forward paper tests: India V2, U.S. V2, India V4),
`all-index-month/`, the root one-off scripts/data (`demo.py`, `check_nifty_*.py`, ...) and the parity tests
that compare `trading_system/strategies` with the frozen research runners. Its README documents the layout,
the forward-runner commands and its CI. The session automation runs the forward runners from there.
