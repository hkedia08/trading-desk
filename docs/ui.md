# Web dashboard (read-only)

A read-only holdings workspace at **<http://127.0.0.1:8787/>**, with separate optional paper
trading and research tools. Home starts empty and reads your actual broker CSV only in the browser.
It does not show the server's paper balances or synthetic results by default.

The optional **paper desk at `/paper`** uses a dense multi-panel dark layout (light theme too) with monospace tabular
numbers, auto-refresh every 60 s, every timestamp in IST, INR in lakh/crore grouping
(₹10,00,000 · ₹12.34 L · ₹1.25 Cr) and USD normally. The top bar carries an unmistakable **PAPER ·
SIMULATED · NO REAL MONEY** flag and a **READ-ONLY** flag on ledger/research views. Home instead
shows **READ-ONLY · YOUR HOLDINGS** and snapshot-only provenance.

**Honest ledger numbers only.** The paper views read existing state files and ledgers. Prices are
end-of-day marks; nothing is simulated, interpolated or "live-ticking" — only the wall clocks and
countdowns tick (browser clock). Market open/closed status comes from the exchange calendars
(holidays, special sessions, early closes); without a calendar the cell shows "—". Any value that is
not available is shown as "—". P&L direction is never shown by colour alone: values carry a sign and
▲/▼ arrows, and statuses carry ✓/✕/! glyphs (colour-blind safe).

> **It cannot trade.** The dashboard only reads paper and research ledgers. SQLite ledgers are opened with
> `file:…?mode=ro` URIs plus `PRAGMA query_only = ON` and a short busy timeout (a WAL database with no
> active writer can be opened `immutable=1` without creating `-wal`/`-shm` sidecars). The optional,
> stateless `POST /api/lab/ai/draft` route does not write to trading state. When configured, the
> [Research Workspace](accounts.md) also accepts a narrow allowlist of writes to its separate
> account database. The local `python -m trading_system ui` command binds to `127.0.0.1`;
> [hosted demos](LAUNCH.md#demo-deployment) use a separate entry point or explicit public mode.
> The dashboard never places, cancels or modifies orders and never changes the
> kill switch — use the CLI for that (`python -m trading_system kill-switch on|off --reason "…"`).
> Tests enforce all of this (`tests/ui/test_ui_dashboard.py`).

## Your actual holdings: private CSV workflow

Home (`/`) starts with **no portfolio loaded**. It does not read the paper overview/status builders,
load the paper auto-refresh/chart/theme scripts or send a file to any API. Choose a local UTF-8,
comma-separated `.csv` from your broker's settled holdings page. The file, mapping and calculated
positions remain only in this tab's memory/DOM: no upload, cookies, analytics, URL payloads,
`localStorage`, `sessionStorage` or IndexedDB. No account login, credentials, live quotes or orders.
Ordinary page/static-asset requests still occur when loading the application. Browser extensions,
screenshots and files you explicitly download are outside this in-page privacy boundary.

1. Choose **Choose CSV** (keyboard accessible), or drop a single CSV onto the file area. File help
   is available on demand. Column mapping, currency, date and confirmation appear after a valid
   file is read; the first mapping receives focus. Then explicitly select **INR or USD**, one currency for the entire file. There is
   no inference or currency conversion. Enter the broker's snapshot date; this is user-supplied,
   not verified against a broker, and must not be a future date.
2. Review four column mappings. Zerodha Kite-style `Instrument,Qty.,Avg. cost,LTP` and common
   `Ticker/Shares/Average Price/Current Price` variants are suggested only if unique. Missing or
   competing matches require an explicit choice; every field must map to a different source column.
3. Confirm settled, long-only cash equities (shares/equity ETFs) and review. Invested cost is
   `quantity × average_price`, value is `quantity × last_price`, unrealized P&L is value minus cost,
   and weight/largest exposure use only the imported holdings' value. Positive fractional
   quantities are accepted. There is no return history or account reconciliation; cash, realized
   gains, dividends, fees and taxes are excluded.
4. **Download canonical holdings CSV** creates a local file with exactly
   `symbol,quantity,average_price,last_price` and no other columns. Symbols are trimmed/uppercased,
   not translated or merged. Currency and snapshot date are in the filename
   (`holdings-INR-YYYY-MM-DD.csv`), **not the schema**: select that same currency in TradeGate and
   carry the date separately. Review its ticker conventions before using the export. Nothing is
   automatically handed to TradeGate or authorized for trading.
5. **Clear file and results**, reloading or leaving discards the in-tab contents. Returning through
   browser history also resets them. Editing an input or choosing a different file invalidates
   the old summary/export until all rows pass again. Previously downloaded files are not deleted.

The summary leads with portfolio value, recorded cost and unrealized P&L (amount and percentage
of invested cost). The concentration panel shows up to five holdings with labeled value
weights and accessible meters, with accurate counts for the full portfolio or a largest-five
subset. The full table retains every position; its scroll hint appears only when columns overflow.
Clearing also
removes the allocation and returns keyboard focus to the chooser. Navigation stays visible at
320px, 390px and desktop widths; reduced-motion preferences disable animations and smooth scrolling.
The holdings page uses no external fonts, new dependencies or persistence.

Limits are 1 MiB, 5,000 holdings, 100 columns and 512 characters per CSV cell. Standard quoted
commas, escaped quotes, CRLF and a UTF-8 BOM are supported. Quantity/prices must be positive
decimals with at most eight decimal places, not exponent notation, currency symbols, formulas,
percentages or missing marks. Correctly grouped Western/Indian thousands separators are
accepted in quoted numeric fields. Exact scaled-integer arithmetic is used before displaying
amounts rounded to cents; independently rounded rows/totals can differ by a cent and rounded
weights may not sum to exactly 100%. Aggregate cost/value is capped at one trillion currency units.

Invalid rows block **all totals and export**, with source row numbers (first 20 errors displayed).
This includes missing/zero/negative prices or quantities, duplicate normalized symbols, malformed
or inconsistent rows, duplicate/blank headers and unsafe/ambiguous symbols. Zero-cost gifted or
transferred lots require a resolved cost basis at source; closed holdings must be removed.
Tickers must start with an ASCII letter, then use letters/digits, `.`, `_`, `-` or `&` (32 characters
maximum). Exchange-prefixed, numeric-only and formula-like symbols are not guessed or rewritten.
Non-ASCII symbols are rejected before uppercasing, so lookalike characters cannot turn into a
different ASCII ticker in the summary or canonical export.
Duplicate lots/accounts/exchanges must be reconciled in the source file, not silently aggregated.

Recognized currency, asset/security/instrument type, segment, exchange and product columns
are checked even if not selected for mapping. Conflicting currency, derivatives, intraday/margin
products and unsupported asset labels block import. Options, futures, bonds, mutual funds,
crypto, short positions and leveraged positions are outside scope. **There is no broker/security
master lookup**: a ticker alone cannot prove asset class, price freshness or account ownership.
The user must confirm asset scope, including the underlying type of any ETF.

Focused checks use generated fixtures only, never real customer files:

```powershell
python -m pytest tests\ui\test_holdings_csv.py tests\ui\test_holdings_browser.py -q
# Pure arithmetic/parser checks (Node, no packages):
node --test tests\ui\holdings-csv.test.cjs
```

Chromium coverage exercises 390px mobile and 1440px desktop review/download/clear/reload,
mapping ambiguity, invalid rows, stale-summary prevention, text-safe rendering and file-read
races. Network requests and persistence are blocked/observed during the private workflow.
This does not certify every broker CSV variant, real-device browser or live broker reconciliation.

## Start it

To try the UI with synthetic state first, follow the [local demo quickstart](../README.md#run-the-demo-locally).
Use `ui`, below, to inspect a local paper installation instead.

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

The Research views read local ledgers from the separate
[Trading Research repository](https://github.com/hkedia08/trading-research). Set `[paths] research_dir`
with `TS__PATHS__RESEARCH_DIR` or `--research-dir`; the default is `../trading-research/honest-test`,
relative to the checkout. A public clone includes selected historical snapshots, not every local forward ledger.
If the folder is missing the header shows `research —` and the research panels show empty states.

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
| `1` / `9` | My holdings / separate Paper desk |
| `2`…`8` | Positions, Orders & Trades, Performance, Risk & Data, Runs & Alerts, Research, Backtest Lab |
| `D` | compact / expanded density (remembered) |
| `T` | dark / light theme |
| `R` / `P` | refresh now / pause auto-refresh |
| `/` | focus the first table filter |
| `?` / `Esc` | shortcut help |

These shortcuts and auto-refresh apply to paper/research views only, not the private holdings page.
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
| **My holdings** (`/`) | Actual imported cost, snapshot value, unrealized P&L, weights, largest exposure and local canonical CSV download for TradeGate | User-selected CSV only, in-browser; no persistence or prices fetched |
| **Paper desk** (`/paper`) | Per market (IN/US): equity, today's P&L, return since start, benchmark (NIFTYBEES/SPY) and excess return, drawdown, unrealised/realised P&L; limit gauges (gross exposure vs the drawdown-adjusted cap, largest single name vs its cap, cash vs the minimum buffer, drawdown vs the first de-risk level, daily loss vs its limit); equity vs benchmark, underwater chart and holdings treemap (size = weight, colour = unrealised P&L %, labels with ▲/▼); top-10 concentration and effective N. Order blotter with status chips, alerts, data-freshness (held prices vs the exchange's latest completed session), run feed timeline, maintenance job health grid, kill-switch state, and the four forward research ledgers as small multiples | broker/OMS DBs, `ops.sqlite`, `market_data.sqlite`, risk `state.json` + packaged `risk_<m>.toml`, `KILL_SWITCH.json`, `heartbeat.json`, `maintenance.json`, exchange calendars, `[paths] research_dir` |
| **Positions** | Sortable/filterable blotter: symbol, type, exposure group, strategy, qty, avg cost, last (+ date, source), market value, weight, unrealised amount and %, **days held** (calendar days since the fill that opened the position; "—" when no opening fill is recorded). Holdings treemap, sector/ETF exposure bars (U.S. stocks by GICS sector from the cached S&P 500 list; ETFs by what they track; NSE industry data is not cached, so India stocks are one group), top-1/5/10 weight, HHI and effective N | `paper_broker.sqlite` positions + marks, latest bars, OMS fills/orders, `reference/US/sp500/sp500-current.csv` |
| **Orders & Trades** | Filters (market, strategy, status incl. *open*, side, date range, symbol/order id); status chart; pending next-open (MOO) orders with the session they fill at; per-order lifecycle timeline, risk decision and broker ids; fills with price, notional, fees (fee breakdown on hover) and realized P&L; reconciliation and EOD statements | `oms.sqlite` orders/order_events/fills/reconciliations, broker fills `fee_items`, risk `audit.jsonl`, `reports/statements/<M>/eod_*.json` |
| **Performance** | Equity vs benchmark (rebased to 100), drawdown, monthly-returns heatmap, daily P&L, attribution by strategy and sleeve (ETF vs stock) | `ops.sqlite` equity series, bars, fills |
| **Risk & Data** | Kill switch, limit usage bars (as on the Desk, plus positions and orders today), risk engine state, approvals/rejections/downsizes, skipped targets (e.g. whole-share skips), quality gate results, data-quality warnings, market-data cache coverage, source coverage of the latest data refresh, corporate actions under review, optional sources configured / not configured, kill-switch audit | risk `state.json`/`audit.jsonl`, packaged `risk_<m>.toml`, `steps` outputs, `events`, `market_data.sqlite`, `markets/<M>/corporate_action_review.json` |
| **Runs & Alerts** | Run timeline (one mark per run, shape + colour = status; click to inspect), run history, duration chart, step timeline (Gantt) and outputs for any run, retries and data-pending runs, missed runs, maintenance job health grid, data sources per market, optional sources, alert/event log with severity filter | `ops.sqlite` runs/steps/events, `maintenance.json`, `missed_runs.json` |
| **Research** | Small multiples of the forward paper tests — India V2, India **V4 test vs V0 control vs NIFTYBEES**, India **LV (low volatility) vs V0 control vs NIFTYBEES** (`india-forward-lv`), U.S. V2 — each rebased to 100 at its starting capital and labelled **SEPARATE RESEARCH LEDGERS**; before a ledger's first marked day its returns show "—" (uninvested cash, no curve yet); per test: accounts vs benchmark, pending first fill, trades, latest report; earlier versions listed as **archived / superseded**. Backtests (`india-momentum`, `momentum-improvements`, `survivorship-bias`, `us-strategy-research` holdout), all marked **BACKTEST · HYPOTHETICAL** with caveats | `[paths] research_dir` = research repo `honest-test/*` (CSV/JSON/ledger.sqlite, read-only) |

Empty states explain what will appear and when (e.g. "No fills yet — first fills are expected when
the next run settles the 32 pending market-on-open orders"). If a database is locked or unreadable the
page still renders what it can, shows a banner and retries on the next refresh; a locked database is
skipped for the rest of that request so pages never stall. A JSON API mirrors every page:
`/api/overview`, `/api/positions`, `/api/orders?status=OPEN&market=IN`, `/api/performance`,
`/api/risk`, `/api/runs?run=<id>`, `/api/research`; `/healthz` for liveness.
`/api/holdings` returns only an empty browser-only capability descriptor, never customer data.
`/api/overview` remains the paper-ledger API.

## Backtest Lab: saved runs and cost reconciliation

From home choose the optional **Backtest Lab**, or choose **Set up my first backtest** on the
separate `/paper` page. The starter settings use RELIANCE.NS,
two years and INR 1,000,000 of simulated starting capital; all are editable examples, not
recommendations or an account balance. Home separates actual CSV holdings from these optional
tools, and `/paper` labels the demo portfolio as synthetic, not the visitor's holdings.
There is no mandatory tour, login, deposit or real order.

Unlike the ledger views, `/lab` runs hypothetical simulations. Until a run completes (or a saved
snapshot is opened), the result area shows an empty state, not precomputed sample performance.
Choose **Run Simulation** to get a plain-language explanation of the net gain/loss after costs,
the gap to buying and holding the benchmark in percentage points, and the largest fall from an
earlier peak. The source and covered dates are explicit; the buy-and-hold benchmark excludes
transaction costs. Results are hypothetical, not forecasts or future loss limits.

**Compare two strategies** opens an editable research plan. Edit the Lab form for the first strategy and shared inputs, then choose a second
strategy and **Run comparison**. Auto uses ^NSEI or SPY. Choose a cost model and benchmark
in the ticker's market. Both read-only requests must return matching price fingerprints,
dates, engine, rates and assumptions. A selected benchmark must cover every ticker date.
Live ticker rows that repeat the prior close with flat OHLC and zero volume block
simulation. The Lab lists the exact dates; choose a lookback or ticker with valid prices,
or explicitly use synthetic Offline mode. No prices are filled in or rows dropped.
If the ticker is clean but benchmark prices are missing, the assistant lists the dates
and withholds the comparison. **Review
plan without benchmark** sets the existing Benchmark control to None without making a
request. Review **No benchmark**, then explicitly run both strategies again. This retains
all ticker rows and makes no benchmark or excess-return claim. The report and JSON flag
provisional last rows when Yahoo reports a quote during the regular session.
For Yahoo data, both symbols must match the response metadata and have a recognized
Indian exchange with INR or US exchange with USD. Missing or unsupported evidence stops
the run; no currency conversion is assumed. Opening a saved run restores the preview.
If inputs change without refreshing it, review the updated plan before retrying.

**Draft on device** is optional. Example: “Compare Dual EMA and RSI on AAPL for 2 years
against SPY with US zero commission and 5 bps slippage.” Use two names (Dual EMA, RSI,
MTF, Bollinger or Vol-Target), `on TICKER`, a 1, 2 or 5 year period, `against` a listed
benchmark or `no benchmark`, delivery, intraday or US zero commission, and exact slippage
from 0–200 bps (for example, `5 bps slippage`). A fee amount or inequality is not a slippage setting.
Use `.NS` or `.BO` for Indian listings. Verify the editable settings, especially capital,
risk controls and source, which drafting never changes. Only **Run comparison** starts the pair.

Drafting requires an already available browser `LanguageModel` Prompt API. Each click
allows one local structured prompt (360 characters of English input, 15-second timeout).
Draft on device never initiates a download or uses a remote model. If the browser reports
`downloadable`, **Set up on-device AI** is a separate opt-in. This may use several GB
of data and disk space; skip it to keep working manually. Only this button requests
browser setup, with progress when provided. Cancel aborts the app's request, not
necessarily a shared browser download. For an existing download, check again later.
Setup never prompts the model or runs a simulation. Once ready, choose Draft separately.
Cancel a draft or edit inputs to discard a pending proposal.
Ambiguous, unsupported or unverified settings leave the manual controls intact. On-device
goals are not sent to the server, price provider or export. The model never
receives the portfolio or computes performance. Toggle gross/net in the report to compare
ending equity on a common scale without fetching prices again. Drawdown describes past
loss from a peak, not a bound on future risk.

**Configured AI** is a separate, optional cross-browser action. To enable it, set
`TRADING_DESK_AI_BASE_URL` to an OpenAI-compatible API base (for example
`http://127.0.0.1:8000/v1`), `TRADING_DESK_AI_MODEL` to its model identifier, and
`TRADING_DESK_AI_API_KEY` in the server environment, then restart the Lab. Keep the key
out of source and browser configuration. Plain HTTP is allowed only on loopback; HTTPS
providers must resolve to public addresses or be loopback. Redirects are not followed.
`GET /api/lab/ai/status` reports whether it is configured without contacting the provider.
Only clicking **Draft with configured AI** posts the goal to `POST /api/lab/ai/draft`.
The Lab neither stores nor logs the goal. It rejects ambiguous goals before sending only
the grounded plan fields, including the public ticker, to the provider. The model must
return exactly those fields; it cannot change the source, risk settings or numbers or run
a simulation. This path has a 15-second deadline, bounded responses and five attempts
per minute per client IP per server process. Use manual controls if unavailable.
Enable only on a trusted or access-controlled deployment: access to the page grants
access to this endpoint's provider requests, which may incur provider costs.

After CSV review, select one public ticker beside concentration insights and **Review in
Backtest Lab**. Check the exchange yourself; suggested `.NS` and `.BO` listings are not
verified. A new tab receives only the selected symbol via a URL fragment, removed on
load. No CSV rows, weights, dates, prices or account values are passed. Market-mode Run
uses the displayed public symbol and optional benchmark for the usual Yahoo lookup.

Each strategy needs enough sessions for its first eligible close and the next open:
slow window + 2 for Dual EMA and volatility targeting, max(60, slow window) + 2 for
multi-timeframe momentum, RSI period + 2 for reversion and fast window + 2 for Bollinger.
A single run or comparison with fewer sessions is rejected (HTTP 400) rather than reported as a
zero-trade result, so it cannot be saved. The multi-timeframe SMA is causal: on each session it
spans one third of the sessions seen so far, bounded to 60–200, so appending a newer bar never
changes earlier signals or trades. The report and JSON count next-open buy attempts while flat, including
retries, fills, orders exceeding cash after costs and quantities rounded to zero. No attempts
means no eligible entry; a filled buy can still be open with no completed trades. If every
attempt fails for either strategy, the report warns instead of ranking. The assistant checks return,
cost and risk figures and won't rank partial or incompatible results. Cancel stops waiting and prevents
the next request; an in-flight server simulation may finish. Retry runs both again.

The report is separate from single-run saves and disappears on reload. **Download research
JSON** retains the resolved parameters, rules, applied cost model, metrics, benchmark
coverage, instrument metadata (null for synthetic data) and source fingerprints locally, not
raw price history or imported holdings. Reuse the parameters with the same source mode
(`offline=1` for synthetic samples); rolling dates or revised prices may change results.
Compare fingerprints before treating a rerun as a reproduction.

Market-data requests **never silently fall back to generated prices**, including when only the
benchmark is unavailable. The API returns HTTP 503 with `code: market_data_unavailable`; no
completed run is counted. Use **Retry market data**, check the ticker, or explicitly choose
**Run synthetic sample instead**. The latter runs both the instrument and its benchmark on
generated prices with an **Offline Synthetic Preview** badge. The checkbox also explicitly
selects this mode. If an attempt fails after an earlier success, the old result is labeled as
previous and its save buttons are disabled until a successful run or saved-snapshot open.
Static HTML exports still show an explicitly labeled synthetic example and cannot run simulations.

Malformed market bars (non-finite or inconsistent OHLC prices, negative volume or invalid dates)
also return the actionable data-unavailable response, not a completed simulation. Integer settings
reject fractions and non-finite values rather than truncating them. Every result shows its basis next to
the figures: tested period and sessions, price source with SHA-256 fingerprint, engine version, cost
model with slippage and fee-rate date, starting capital and, when known, the release commit. The same
basis appears in comparison tables, the PNG summary and as one `# Basis:` comment line in the exported
policy (a comment, so the YAML TradeGate reads is unchanged). Saved results from older engines stay
readable and are labeled as older; they are never ranked against current results (see below). A saved
result whose engine (blank or not a published Lab engine), price fingerprint (or required benchmark fingerprint)
or period is missing or invalid
is also kept but never shown as matching or ranked; basis rows list "not recorded" for whichever run lacks
an item, in either order, and the run's settings can be loaded to recalculate.

Engine `lab-v3.5` simulation rules on `main` (results from earlier engines differ; see the
[README version note](../README.md) before comparing with the hosted demo):

* **Sizing follows the target.** Signals are computed on the close and traded at the next open.
  When the target weight of a held position falls (for example volatility targeting cutting
  exposure), the position is trimmed at the next open once the change exceeds a band of 20% of the
  held weight (at least 0.5 and at most 5 percentage points), so a 10% → 5% change resizes. A
  reduction that rounds to zero whole shares closes the position. Fractional quantities are
  rounded down to an affordable size; with zero costs, gross and net equity are identical.
* **Exits.** If the open gaps through the take-profit or stop level, the position exits at the
  open; intrabar stop and take-profit levels are checked only after that.
* **Trades.** Each round trip is one trade record. Its quantity is the total bought, entry and
  exit prices are averages over all buy and sell legs (including trims), and its return is gross
  P&L divided by the cost basis.
* **Indicators.** Wilder RSI is seeded with the simple average of the first period's gains and
  losses, then smoothed; rising-only prices read 100 after warm-up and flat prices stay at 50.
* **Benchmarks are never back-filled.** A benchmark missing any ticker session gets no return,
  excess return or chart line, and its coverage flag is false; prices from later sessions are
  never used to fill earlier gaps.
* **Costs must match the ticker's market.** India cost models (delivery, intraday) are accepted
  only for `.NS`/`.BO` tickers and US models only for US tickers, online and offline, in runs
  and in TradeGate policy exports (whose default cost mode is resolved per market). A mismatch
  is rejected with HTTP 400 before any data is fetched; when the ticker changes market the Lab
  switches a mismatched cost model to that market's default. An explicit `market` (IN or US) in
  a run or policy request must agree with the ticker; a contradicting one is rejected with HTTP 400
  instead of re-pricing the ticker in the other market's currency and fees. India delivery charges the DP fee
  once per ticker per day, however many sells occur that day.

After a successful run, **Save this result** (or **Save completed run**) stores the displayed snapshot in
`localStorage` under `trading-desk.lab.runs.v1`. **Saved runs & compare** opens the saved-run
list: use **Open** to restore its metrics, charts, trade summary, policy and composer settings
without fetching prices again. Unsaved composer edits do not change the result being saved
or the policy being exported. Choose two different snapshots in **Compare run A/B** for a
metric table and all input/data differences. On phones each metric stacks labeled **Run A** and
**Run B** values without sideways scrolling, retaining table and row-header semantics. Saved-run
selectors use concise numbered options with the full selected descriptions wrapping beneath
them; the strategy selector likewise has a short option and a wrapping full name and explanation.
Two saved runs are preselected when available; either selection can be changed. Different currencies, periods,
market versus synthetic sources, data fingerprints, engine versions, rate dates or strategy
parameters are flagged as **not like-for-like**; no winner or cross-currency delta is computed.
Runs from different engine versions are **not comparable**: only their basis is shown, with
**Load Run A/B settings to recalculate** to rerun either one on the current engine. The saved
snapshot is not changed. For a synthetic offline run, loading (or opening) it also fills
**Replay synthetic window ending** with its saved end date, so the rerun uses the same sessions
and price fingerprint (`end_date=YYYY-MM-DD` on `/api/lab/run`, offline only; malformed, impossible,
weekend or future dates are rejected). The new result is labelled as a replay recalculated by the
current engine, is not offered as a workspace plan, and stays not comparable with the older
snapshot. Clearing the date or unchecking offline returns to the latest window.

Storage is browser/profile/site-origin specific, not an account or cloud backup. Reloading
preserves snapshots; clearing site data or ending a private-browsing session may remove them.
The limit is 20 snapshots with no automatic eviction; actual capacity depends on browser quota.
Quota/permission errors are shown without claiming success. Corrupt saved data is left untouched
and reported, not silently reset. An individual saved item this Lab can no longer read is listed
as unsupported and kept unchanged through later saves; readable runs stay usable. Remove deletes
only the reviewed item after confirmation; if another tab changed the list first, nothing is
removed and the list refreshes. The paper ledger stays read-only. The optional stateless
planner does not receive holdings. Saving to a configured [Research Workspace](accounts.md)
is a separate action that sends plan inputs for a server rerun, not this snapshot.
Snapshots contain aggregate metrics over the full period; the displayed simulated trade log
retains the engine's existing last-100-completed-trades limit. They are result archives, not raw
market-data archives or a guarantee of reproducing a later market-data fetch.

The result and trade log split the net result into closed round trips and any position still held
after the last session, using the engine's `pnl_attribution` (simulation cash flows, each total
rounded to the cent). An open position appears as the first trade-log row, marked at the last
close; no final sale is simulated, so an exit could add selling costs. Its figure is unrealized only
if it was never resized; otherwise it includes already-realized partial-sale proceeds. When every
closed trade is listed, the note shows both the sum of the rounded rows and the precise closed
total. Results saved before this field existed say the split was not recorded; when their buy
count shows a position was still open they say so, without estimating its value.

Policy clipboard and download failures are visible errors; the policy text remains available for
manual selection or an alternative export method. A downloaded policy uses the displayed result,
not unsaved composer edits.

**Gross minus net effect is not the direct-cost bill.** The gross path is a separate
zero-friction simulation; the net path uses slipped fill prices and fees. Costs can change
whole-share sizing, cash available for later trades, compounding, and stop/target exit paths.
The dashboard and PNG therefore label the signed gross-minus-net effect separately from:

* **Direct costs** = statutory fees + estimated slippage on executed trades.
* **Path effect** = gross-minus-net effect - direct costs (can be negative).

The displayed direct costs sum the displayed fees and slippage, and the displayed path effect
is calculated from those rounded amounts so the figures reconcile to cents. The headline
percentage is a **percentage-point** return gap, not the percentage of fees. For example,
a gross-minus-net effect of 20,462 with fees of 9,915
and slippage of 13,256 implies direct costs of 23,171 and a residual path effect of -2,709.
That arithmetic alone does not establish which path changes occurred without the original
input data. Costs on unaffordable, rejected buys are not accrued. End-of-window holdings
remain marked to the last close, with no hypothetical future liquidation fees.

Focused validation:

```powershell
python -m pytest tests\ui\test_backtest_lab.py -q
# Optional real Chromium save/reload/compare/remove and storage-failure coverage:
python -m pip install playwright
python -m playwright install chromium
python -m pytest tests\ui\test_lab_saved_runs.py -q
```

Research-flow browser tests start from the separate paper desk at 390px mobile and 1440px desktop widths, using a
controlled Yahoo-format transport fixture and simulated feed outages. They cover first run,
summary values, retry/explicit sample choice, save/reload/compare and stale-result handling.
They do not certify external Yahoo service availability or real-device browser compatibility.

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

Rendered from **synthetic sample data** (test fixture, not the real account):
[positions](ui/sample-positions.png), [performance](ui/sample-performance.png), [orders](ui/sample-orders.png).

## Code

`trading_system/ui/`: `readonly.py` (read-only SQLite/JSON/CSV access), `config.py` (`UiConfig` and
display constants), `market_data.py` (market-data, coverage, review-queue and sector queries),
`broker_views.py` (OMS, broker, risk and account KPI builders), `production.py` (`Production` façade
and system/calendar/ops accessors), `research.py` (research-repository view models), `pages.py` (per-page data), `cache.py`
(in-memory fingerprint/TTL cache), `app.py` (FastAPI,
read-only pages and optional planner, security headers), `server.py` (loopback-only launcher), `templates/` (Jinja2),
`static/` (CSS, JS, vendored ECharts). The older static `report` dashboard and the optional Streamlit
view remain available ([ops.md](ops.md#dashboard)).
