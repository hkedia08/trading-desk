# Web dashboard (read-only)

A local trading-desk terminal for the paper trading system and the research ledgers:
**<http://127.0.0.1:8787/>**. Dense multi-panel dark layout (light theme too) with monospace tabular
numbers, auto-refresh every 60 s, every timestamp in IST, INR in lakh/crore grouping
(₹10,00,000 · ₹12.34 L · ₹1.25 Cr) and USD normally. The top bar carries an unmistakable **PAPER ·
SIMULATED · NO REAL MONEY** flag and a **READ-ONLY** flag on every view.

**Honest numbers only.** Everything comes from the existing state files and ledgers. Prices are
end-of-day marks; nothing is simulated, interpolated or "live-ticking" — only the wall clocks and
countdowns tick (browser clock). Market open/closed status comes from the exchange calendars
(holidays, special sessions, early closes); without a calendar the cell shows "—". Any value that is
not available is shown as "—". P&L direction is never shown by colour alone: values carry a sign and
▲/▼ arrows, and statuses carry ✓/✕/! glyphs (colour-blind safe).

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
python -m trading_system ui --port 8790 --no-browser --refresh-seconds 30 --research-dir D:\trading-research\honest-test
```

The Research views read the separate research repository: `[paths] research_dir` (default
`../trading-research/honest-test`, relative to the checkout; `TS__PATHS__RESEARCH_DIR` or `--research-dir`
override). If the folder is missing the header shows `research —` and the research panels show empty states.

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
Charts use Apache ECharts 5.6.0, vendored under `trading_system/ui/static/vendor/` (Apache-2.0 licence
and NOTICE included) — no CDN, no external fonts (system monospace stack), works offline. The CSP allows
only `'self'`.

## Keyboard and layout

| Key | Action |
|---|---|
| `1`…`7` | Desk, Positions, Orders & Trades, Performance, Risk & Data, Runs & Alerts, Research |
| `D` | compact / expanded density (remembered) |
| `T` | dark / light theme |
| `R` / `P` | refresh now / pause auto-refresh |
| `/` | focus the first table filter |
| `?` / `Esc` | shortcut help |

The grid reflows for laptop screens (1366×768 and up) and stacks into one column on narrow windows.

## Performance

View models are cached in memory (never on disk) and rebuilt as soon as any input file changes
(mtime/size fingerprint of the state databases, their `-wal` files, risk/statement folders and the
research ledgers), and at most every 45 s (research: 15 min) so "today" and staleness stay current.
Results computed while a database was locked are not cached. The exchange calendar is loaded in a
background thread (pages fall back to the heartbeat's next-run times until it is ready), and the
launcher pre-builds the Desk, Research and Positions views at startup. Each page response carries a
`Server-Timing` header. Measured on the real `var\paper` state (12 Nov 2026, 32 IN + 54 US positions,
86 orders): previously the first Overview took 6.7 s (exchange-calendar build) and Research 1.5–2.2 s
on every visit; now `/healthz` answers in ~12 ms, the first visit of each view takes 0.1–0.9 s and
repeat visits 40–250 ms.

## Views

| View | What it shows | Source (read-only) |
|---|---|---|
| **Desk** (`/`) | Per market (IN/US): equity, today's P&L, return since start, benchmark (NIFTYBEES/SPY) and excess return, drawdown, unrealised/realised P&L; limit gauges (gross exposure vs the drawdown-adjusted cap, largest single name vs its cap, cash vs the minimum buffer, drawdown vs the first de-risk level, daily loss vs its limit); equity vs benchmark, underwater chart and holdings treemap (size = weight, colour = unrealised P&L %, labels with ▲/▼); top-10 concentration and effective N. Order blotter with status chips, alerts, data-freshness (held prices vs the exchange's latest completed session), run feed timeline, maintenance job health grid, kill-switch state, and the four forward research ledgers as small multiples | broker/OMS DBs, `ops.sqlite`, `market_data.sqlite`, risk `state.json` + packaged `risk_<m>.toml`, `KILL_SWITCH.json`, `heartbeat.json`, `maintenance.json`, exchange calendars, `[paths] research_dir` |
| **Positions** | Sortable/filterable blotter: symbol, type, exposure group, strategy, qty, avg cost, last (+ date, source), market value, weight, unrealised amount and %, **days held** (calendar days since the fill that opened the position; "—" when no opening fill is recorded). Holdings treemap, sector/ETF exposure bars (U.S. stocks by GICS sector from the cached S&P 500 list; ETFs by what they track; NSE industry data is not cached, so India stocks are one group), top-1/5/10 weight, HHI and effective N | `paper_broker.sqlite` positions + marks, latest bars, OMS fills/orders, `reference/US/sp500/sp500-current.csv` |
| **Orders & Trades** | Filters (market, strategy, status incl. *open*, side, date range, symbol/order id); status chart; pending next-open (MOO) orders with the session they fill at; per-order lifecycle timeline, risk decision and broker ids; fills with price, notional, fees (fee breakdown on hover) and realized P&L; reconciliation and EOD statements | `oms.sqlite` orders/order_events/fills/reconciliations, broker fills `fee_items`, risk `audit.jsonl`, `reports/statements/<M>/eod_*.json` |
| **Performance** | Equity vs benchmark (rebased to 100), drawdown, monthly-returns heatmap, daily P&L, attribution by strategy and sleeve (ETF vs stock); **IBKR paper vs simulator (U.S.)**: return % since the IBKR start, IBKR vs simulated fill price per fill (bp), rejected/unfilled IBKR orders, holdings weight differences (hidden when the U.S. is not enabled) | `ops.sqlite` equity series, bars, fills; `var/sandbox/state` (`ops.sqlite`, `markets/US/oms.sqlite`, read-only) for the comparison |
| **Risk & Data** | Kill switch, limit usage bars (as on the Desk, plus positions and orders today), risk engine state, approvals/rejections/downsizes, skipped targets (e.g. whole-share skips), quality gate results, data-quality warnings, market-data cache coverage, source coverage of the latest data refresh, corporate actions under review, optional sources configured / not configured, kill-switch audit | risk `state.json`/`audit.jsonl`, packaged `risk_<m>.toml`, `steps` outputs, `events`, `market_data.sqlite`, `markets/<M>/corporate_action_review.json` |
| **Runs & Alerts** | Run timeline (one mark per run, shape + colour = status; click to inspect), run history, duration chart, step timeline (Gantt) and outputs for any run, retries and data-pending runs, missed runs, maintenance job health grid, data sources per market, optional sources, alert/event log with severity filter | `ops.sqlite` runs/steps/events, `maintenance.json`, `missed_runs.json` |
| **Research** | Small multiples of the forward paper tests — India V2, India **V4 test vs V0 control vs NIFTYBEES**, India **LV (low volatility) vs V0 control vs NIFTYBEES** (`india-forward-lv`), U.S. V2 — each rebased to 100 at its starting capital and labelled **SEPARATE RESEARCH LEDGERS**; before a ledger's first marked day its returns show "—" (uninvested cash, no curve yet); per test: accounts vs benchmark, pending first fill, trades, latest report; earlier versions listed as **archived / superseded**. Backtests (`india-momentum`, `momentum-improvements`, `survivorship-bias`, `us-strategy-research` holdout), all marked **BACKTEST · HYPOTHETICAL** with caveats | `[paths] research_dir` = research repo `honest-test/*` (CSV/JSON/ledger.sqlite, read-only) |

Empty states explain what will appear and when (e.g. "No fills yet — first fills are expected when
the next run settles the 32 pending market-on-open orders"). If a database is locked or unreadable the
page still renders what it can, shows a banner and retries on the next refresh; a locked database is
skipped for the rest of that request so pages never stall. A JSON API mirrors every page:
`/api/overview`, `/api/positions`, `/api/orders?status=OPEN&market=IN`, `/api/performance`,
`/api/risk`, `/api/runs?run=<id>`, `/api/research`; `/healthz` for liveness.

## Screenshots

Taken from the real `var\paper` state on 12 Nov 2026 (read-only; IN account 32 positions, US account
54 positions, India V4 ledger frozen and awaiting its first fill):

| | |
|---|---|
| Desk ![desk](ui/overview.png) | Desk, light theme ![desk light](ui/overview-light.png) |
| Desk on a 1366×768 laptop ![laptop](ui/overview-laptop-1366.png) | Desk, expanded density ![expanded](ui/overview-expanded.png) |
| Positions ![positions](ui/positions.png) | Orders & Trades ![orders](ui/orders.png) |
| Performance ![performance](ui/performance.png) | Risk & Data ![risk](ui/risk.png) |
| Runs & Alerts ![runs](ui/runs.png) | Research ![research](ui/research.png) |
| Narrow window ![mobile](ui/overview-mobile.png) | |

Before the trading-desk redesign (same data, previous card layout): `docs/ui/before/*.png`.
Rendered from **synthetic sample data** (test fixture, not the real account):
[positions](ui/sample-positions.png), [performance](ui/sample-performance.png), [orders](ui/sample-orders.png).

## Code

`trading_system/ui/`: `readonly.py` (read-only SQLite/JSON/CSV access), `production.py` (paper system
view models), `research.py` (research-repository view models), `pages.py` (per-page data), `cache.py`
(in-memory fingerprint/TTL cache), `app.py` (FastAPI,
GET-only, security headers), `server.py` (loopback-only launcher), `templates/` (Jinja2),
`static/` (CSS, JS, vendored ECharts). The older static `report` dashboard and the optional Streamlit
view remain available ([ops.md](ops.md#dashboard)).
