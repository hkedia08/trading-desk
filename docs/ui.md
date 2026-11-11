# Web dashboard (read-only)

A local operations console for the paper trading system and the research ledgers:
**<http://127.0.0.1:8787/>**. It auto-refreshes every 60 s, shows every timestamp in IST, formats INR
with lakh/crore grouping (₹10,00,000 · ₹12.34 L · ₹1.25 Cr) and USD normally, and has dark and light
themes. Every page carries **PAPER** and **READ-ONLY** badges.

> **It cannot trade.** The dashboard only reads files. SQLite databases are opened with
> `file:…?mode=ro` URIs plus `PRAGMA query_only = ON` and a short busy timeout (a WAL database with no
> active writer is opened `immutable=1`, so no `-wal`/`-shm` files are ever created); there are no write
> routes (anything but GET/HEAD returns 405); it binds `127.0.0.1` only (with a Host-header check and
> a strict Content-Security-Policy). It never places, cancels or modifies orders and never changes the
> kill switch — use the CLI for that (`python -m trading_system kill-switch on|off --reason "…"`).
> Tests enforce all of this (`tests/ui/test_ui_dashboard.py`).

## Start it

```powershell
# Windows: start (or reuse) the server and open the browser
powershell -ExecutionPolicy Bypass -File deploy\windows\open-dashboard.ps1
deploy\windows\open-dashboard.ps1 -Background          # hidden window; log in %TEMP%\trading-dashboard-paper.log
deploy\windows\open-dashboard.ps1 -Install             # first time: pip install -c requirements.lock -e ".[ui]"

# Any OS, from the repository root (TS_HOME / TS_ENV / --env work as for every command)
python -m pip install -c requirements.lock -e ".[ui]"
python -m trading_system ui                    # opens the browser
python -m trading_system ui --port 8790 --no-browser --refresh-seconds 30 --research-dir D:\honest-test
```

Optional: keep it running (not registered automatically; run it yourself if you want it). The task starts
the dashboard at logon, on resume from sleep and every 5 minutes as a watchdog: if `/healthz` does not
answer it is (re)started; a hung dashboard of this system on the port is stopped first, any other program
on the port is left alone.

```powershell
deploy\windows\register-dashboard-task.ps1             # \TradingSystem\Dashboard, runs open-dashboard.ps1 -Background
deploy\windows\register-dashboard-task.ps1 -WatchdogMinutes 10
deploy\windows\register-dashboard-task.ps1 -Unregister
```

Dependencies are the optional `[ui]` extra (FastAPI, Uvicorn, Jinja2), pinned in `requirements.lock`.
Charts use Apache ECharts 5.6, vendored under `trading_system/ui/static/vendor/` (Apache-2.0 licence
included) — no CDN, works offline.

## Pages

| Page | What it shows | Source (read-only) |
|---|---|---|
| **Overview** | Equity per account (IN in INR, US in USD), today's P&L vs start-of-day equity, return since start vs NIFTYBEES/SPY, drawdown, exposure, open orders, kill switch & heartbeat, next scheduled runs (IST, from the exchange calendars), recent runs, alerts, research V2 snapshot | broker/OMS DBs, `ops.sqlite`, `market_data.sqlite`, risk `state.json`, `KILL_SWITCH.json`, `heartbeat.json`, `maintenance.json` |
| **Positions** | Holdings with quantity, average cost, last price (+ date and source), market value, unrealized P&L, weight, strategy, ETF/stock; allocation donuts | `paper_broker.sqlite` positions + marks, latest bars, OMS orders |
| **Orders & Trades** | Filters (market, strategy, status incl. *open*, side, date range, symbol/order id); status chart; pending next-open (MOO) orders with the session they fill at; per-order lifecycle timeline, risk decision and broker ids; fills with price, notional, fees (fee breakdown on hover) and realized P&L; reconciliation and EOD statements | `oms.sqlite` orders/order_events/fills/reconciliations, broker fills `fee_items`, risk `audit.jsonl`, `reports/statements/<M>/eod_*.json` |
| **Performance** | Equity vs benchmark (rebased to 100), drawdown, monthly-returns heatmap, daily P&L, attribution by strategy and sleeve (ETF vs stock) | `ops.sqlite` equity series, bars, fills |
| **Risk & Data quality** | Kill switch, limit usage bars (gross exposure vs drawdown-adjusted cap, largest position vs its cap, positions, orders today, drawdown vs de-risk levels, daily loss), risk engine state, approvals/rejections/downsizes, skipped targets (e.g. whole-share skips), quality gate results, data-quality warnings, market-data cache coverage, **source coverage** of the latest data refresh (provider per instrument, reconciliation reference, fallbacks, cross-check mismatches), **corporate actions under review** (frozen/review items with evidence links and the resolve command), optional sources configured / not configured, kill-switch audit | risk `state.json`/`audit.jsonl`, packaged `risk_<m>.toml`, `steps` outputs, `events`, `market_data.sqlite`, `markets/<M>/corporate_action_review.json` |
| **Runs & Alerts** | Run history (status, duration, attempts, orders sent), duration chart, step timeline (Gantt) and outputs for any run, retries and data-pending runs, missed runs, maintenance jobs, **data sources per market** (which provider served, fallbacks, cross-check mismatches) and optional sources (Tiingo, Alpaca, SEC: configured / not configured — presence only, as recorded by the latest run), alert/event log with severity filter | `ops.sqlite` runs/steps/events, `maintenance.json`, `missed_runs.json` |
| **Research** | Forward paper tests `india-forward` / `india-forward-v4` / `us-forward`: the active version's accounts vs their buy-and-hold benchmark account (`india-forward-v4` = pre-registered V4 regime filter + vol target vs a V0 control), pending first fill, trades, latest report; earlier versions listed as **archived / superseded** with the reason. Backtests (`india-momentum`, `momentum-improvements`, `survivorship-bias`, `us-strategy-research` holdout) with equity charts and tables, all marked **BACKTEST · HYPOTHETICAL** with caveats | `honest-test/*` (CSV/JSON/ledger.sqlite, read-only) |

Empty states explain what will appear and when (e.g. "No fills yet — first fills are expected when
the next run settles the 32 pending market-on-open orders"). If a database is locked or unreadable the
page still renders what it can, shows a banner and retries on the next refresh; a locked database is
skipped for the rest of that request so pages never stall. A JSON API mirrors every page:
`/api/overview`, `/api/positions`, `/api/orders?status=OPEN&market=IN`, `/api/performance`,
`/api/risk`, `/api/runs?run=<id>`, `/api/research`; `/healthz` for liveness.

## Screenshots

Taken from the real `var\paper` state on 9 Nov 2026 (read-only), when the IN account had placed its
first 32 market-on-open orders (no fills yet) and the US account had not run:

| | |
|---|---|
| Overview ![overview](ui/overview.png) | Overview, light theme ![overview light](ui/overview-light.png) |
| Positions ![positions](ui/positions.png) | Orders & Trades ![orders](ui/orders.png) |
| Performance ![performance](ui/performance.png) | Risk & Data quality ![risk](ui/risk.png) |
| Runs & Alerts ![runs](ui/runs.png) | Research ![research](ui/research.png) |
| Mobile ![mobile](ui/overview-mobile.png) | |

How populated pages look, rendered from **synthetic sample data** (temporary test fixture, not the real
account): [positions](ui/sample-positions.png), [performance](ui/sample-performance.png),
[orders](ui/sample-orders.png).

## Code

`trading_system/ui/`: `readonly.py` (read-only SQLite/JSON/CSV access), `production.py` (paper system
view models), `research.py` (honest-test view models), `pages.py` (per-page data), `app.py` (FastAPI,
GET-only, security headers), `server.py` (loopback-only launcher), `templates/` (Jinja2),
`static/` (CSS, JS, vendored ECharts). The older static `report` dashboard and the optional Streamlit
view remain available ([ops.md](ops.md#dashboard)).
