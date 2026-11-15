# Data layer (`trading_system/data`)

Paper-first market data for NSE (India) and US equities/ETFs. Every provider
implements `trading_system.core.interfaces.MarketDataProvider` exactly:

```python
get_daily_bars(instrument, start, end) -> pandas.DataFrame   # date index; open, high, low, close, adj_close, volume
is_session_complete(market, d) -> bool
trading_calendar(market, start, end) -> list[date]
```

No credentials are required. Optional signup-based sources (Tiingo, the Alpaca market-data API, the SEC
contact e-mail) are used only when configured — see [Optional sources and secrets](#optional-sources-and-secrets).
This layer never places orders.

## Quick start

```python
from datetime import date
from trading_system.core.models import Instrument, Market
from trading_system.data import build_market_data, DataQualityError

data = build_market_data("var/market_data.sqlite")          # quality-gated, cached, reconciled
reliance = Instrument("RELIANCE", Market.IN, "NSE", "INR")
try:
    bars = data.get_daily_bars(reliance, date(2025, 1, 1), date(2026, 11, 7))
except DataQualityError as exc:          # strategy refuses to trade this instrument
    print(exc.report.to_json())
frame, report = data.evaluate(reliance, date(2025, 1, 1), date(2026, 11, 7))  # never raises on quality
```

CLI (exit status 2 if any instrument is untradeable):

```powershell
python -m trading_system.data update --store var\md.sqlite --market IN --symbols RELIANCE TCS --start 2025-01-01
python -m trading_system.data check  --store var\md.sqlite --market US --symbols SPY AAPL --start 2025-01-01
python -m trading_system.data calendar --market IN --start 2026-11-01 --end 2026-11-30
```

## Bar-frame contract

* `DatetimeIndex` named `date`: tz-naive, normalized, unique, increasing, **exchange-local session date**.
* Float columns `open, high, low, close, adj_close, volume`.
* Only **completed official sessions** are returned: bars on non-sessions are dropped
  (`attrs["rejected_non_session_dates"]`), and today's bar is dropped until the session
  close plus a buffer has passed (`attrs["dropped_unfinished"]`).
* `attrs["provenance"]`: `source`, `fetched_at`, `url`, `sha256` (of the returned bars), `basis`, `notes`, `extra`.
* `attrs["corporate_actions"]`: list of `CorporateAction`, or `None` if the source has no feed.
* `adj_close` basis (`provenance.basis`) — never mix silently:

| Basis | Source | Meaning |
|---|---|---|
| `provider_split_dividend_adjusted` | Yahoo, Tiingo | split- and dividend-adjusted total-return proxy |
| `official_split_dividend_adjusted` | `nse_official` (India production) | official NSE bhavcopy prices; OHLCV split-adjusted and `adj_close` split+dividend-adjusted from **verified** actions |
| `provider_split_dividend_adjusted_no_events` | Alpaca market data | Alpaca `adjustment=split` OHLCV + `adjustment=all` close; no event list |
| `unadjusted` | NSE bhavcopy | official raw prices; `adj_close == close` |
| `provider_adjusted_unverified` | Nasdaq | split-adjusted, not dividend-adjusted; `adj_close == close` |

## Providers

| Provider | Markets | Source | Notes |
|---|---|---|---|
| `YahooProvider` | IN (`.NS`, `.BO` for BSE), US | v8 chart API | Requires `dataGranularity == "1d"`, rejects downsampled series and missing `adjclose`; parses split/dividend events; corrects an unadjusted split jump only when it matches the announced ratio (research rule). |
| `NseBhavcopyProvider` | IN | `nsearchives.nseindia.com` `sec_bhavdata_full_DDMMYYYY.csv` | Official raw EOD for EQ/BE series. **The archive returns HTTP 200 with the previous session's file on holidays**, so the embedded `DATE1` must equal the requested date. Archive quirks handled: a session filed under the next day's name (2021-11-04 Muhurat
is archived as `..._05112021.csv`) is recovered by also trying the next filename; a session archived as XLSX
(2022-08-08) is rejected and reported as unavailable (no openpyxl dependency). Also `market_snapshot(d)` / `recent_snapshots(n)` for whole-market liquidity screens. Files are cached (sha256) in the document store; absence is remembered only once a file is a day overdue (the bhavcopy is published hours after the close). |
| `NasdaqProvider` | US | `api.nasdaq.com/api/quote/{sym}/historical` | Free US fallback; tries `assetclass=stocks` then `etf`. |
| `OfficialAdjustedProvider` (`nse_official`) | IN | store-backed `NseBhavcopyProvider` (+ `NseBhavcopyArchive` fallback) + Yahoo actions | **India production primary** — see [Official-first India prices](#official-first-india-prices). |
| `TiingoProvider` | US | `api.tiingo.com/tiingo/daily/<ticker>/prices` | Optional (key). EOD incl. delisted tickers; token only in the `Authorization` header; per-run budget 45 requests (free tier 50/h). |
| `AlpacaDataProvider` | US | `data.alpaca.markets/v2/stocks/<sym>/bars` | Optional (paper keys). Market-data API only (never the trading API); `feed=sip`, paginated, 2 requests/symbol. |
| `SourceAwareReference` | any | per-market reference keyed by the serving source | Never reconciles a source against itself: `nse_official` is checked against Yahoo, Yahoo against raw bhavcopy. |
| `FallbackProvider` | any | ordered list | First successful source wins; attempts in `attrs["fallback_attempts"]`. Only source errors trigger fallback, never quality errors. |
| `MarketRouter` | any | per-market routing | Used for reconciliation references. |
| `StoreBackedProvider` | any | wraps a provider + `BarStore` | Incremental, idempotent caching (below). |
| `QualityGatedProvider` | any | wraps a provider (+ reference) | Runs the quality engine; raises `DataQualityError` when untradeable. |

`build_market_data()` wires: IN = `nse_official` (official bhavcopy, adjusted) → Yahoo `.NS` → Nasdaq,
reconciled against Yahoo when the official source served (raw bhavcopy when Yahoo served); US = Yahoo →
Nasdaq fallback, reconciled against Nasdaq. With a store path every source is cached. The production
stack (`app/data.py: build_data_stack`) is the same plus the optional keyed U.S. sources:
US = Yahoo → Tiingo (if configured) → Alpaca (if configured) → Nasdaq, with Tiingo/Alpaca as
**non-blocking** cross-checks (at most WARN; a skipped check passes). Whole-market scans never use keyed
sources (their quotas are tiny).

### Official-first India prices

`OfficialAdjustedProvider` (`trading_system/data/providers/official.py`, source `nse_official`) serves
India EOD bars from the **official NSE bhavcopy** (`sec_bhavdata_full`; for sessions missing there, the
legacy/UDiFF archive ZIPs — origin recorded per session in `provenance.extra.session_sources`).
Bhavcopy prices are unadjusted, so for strategy lookbacks it applies corporate actions with the existing
machinery (`nse_archive.adjustment_factors`):

* Splits/bonuses/consolidations come from Yahoo's event feed and are applied **only when the ex-date
  price ratio in the official series confirms the ratio**; an unverified split makes the provider refuse
  (`DataUnavailableError`) so the chain falls back to Yahoo for that instrument — never a guess.
* OHLC are split-adjusted and volume scaled (Yahoo's `Close` convention, which the jump and liquidity
  filters expect); `adj_close` is CRSP-style split + cash-dividend adjusted (dividends restated per
  post-split share).
* The **latest bar is the official print**, so paper marks and fills are unchanged; the same Yahoo
  `corporate_actions` are attached, so holdings bookkeeping (idempotent keys) is unchanged.
* Provenance: `raw_source`, `session_sources`, `actions_source`, applied/rejected actions and the
  `adj_close` gap vs. Yahoo (`extra.cross_check`).
* If today's bhavcopy is not published yet (or missing in both archive formats) the official source
  refuses and Yahoo serves, reconciled against the raw bhavcopy — the same behaviour as before
  official-first (the latest bar is then unreconciled and reported). If Yahoo's actions are unavailable
  the provider refuses and the fallback (Yahoo) is tried.
* All corporate actions up to the session are attached (no lower bound), so the holdings settle step
  catches up after downtime or a freeze.

Parity proof on a read-only copy of production `var\paper` (`scripts\parity_india_official.py --source
<var\paper> --work <empty dir> --targets`, 2026-11-10, session 2026-11-09): all 38 IN instruments (32
holdings + benchmark/ETFs) served by `nse_official` and tradeable; last close/open identical to 1e-6;
both IN sleeves' full rebalance targets identical; a forced dry-run replay of the run kept the same 32
positions, moved no mark (0.0) and planned/sent no orders. 12-1 momentum differs for 34 names only
because the official series is *more complete*: Yahoo lacks the 2026-02-01 Budget-day session (and
2025-10-24 for several ETFs), has zero-volume placeholder bars (MON100 2025-10-24 at 217.32 vs. official
241.80) and a transient 0.4% scaling of RATNAVEER 2026-08-17..24; on common dates `adj_close` matches
exactly otherwise.

**Stooq was evaluated and dropped**: its CSV endpoint now serves a JavaScript proof-of-work
challenge, which is an access control. We do not bypass access controls.

### Politeness

`HttpClient` (one per source) enforces a per-host minimum interval (NSE 0.5 s, Yahoo 0.25 s,
Nasdaq 0.5 s, BSE 3 s, niftyindices 2 s, GitHub 1 s, SEC 0.125 s = 8/s), timeouts (20 s), bounded exponential backoff honouring `Retry-After`
(capped at 60 s) for 408/425/5xx (and 429 for Yahoo/Nasdaq). HTTP 403 — and 429 for NSE — trips a
circuit breaker: all later requests to that source fail with `AccessDeniedError` until an operator
calls `reset_block()`. Nothing is ever bypassed.

## Calendars

* `NSECalendar` (IST, 09:15–15:30, completion buffer 30 min). Built from the official NSE
  cash-market holiday list (bundled in `resources/nse_calendar.json`: 2026 from the official
  `holiday-master` snapshot with its sha256; 2020–2025 curated). **The bundled 2020-01-01..2026-11-06
  calendar was verified against a scan of every NSE bhavcopy archive file's embedded date** (1,702
  sessions, exact match; regression test `test_nse_calendar_matches_official_archive_2020_to_2026`).
  2019 is excluded because the archive itself has gaps (Aug–Sep 2019 files missing).
  Special sessions override holidays/weekends: Muhurat (2020-11-14, 2021-11-04, 2022-10-24 and
  2023-11-12 18:15–19:15, 2024-11-01 18:00–19:00, 2025-10-21
  13:45–14:45, 2026-11-08 14:20–16:15), Saturday sessions 2024-01-20 / 2024-03-02 / 2024-05-18,
  Budget sessions 2020-02-01 (Sat), 2025-02-01 (Sat) and 2026-02-01 (Sun). Years without a verified list raise
  `CalendarCoverageError` — nothing is guessed. Production code never edits these lists by hand: see
  *Automatic calendar sync* below (`NSECalendar.bundled().with_holiday_master(payload)` /
  `with_special_session(...)` remain available for ad-hoc use).
* `USCalendar` (ET, 09:30–16:00, 13:00 early closes on Jul 3 / day after Thanksgiving / Christmas Eve,
  buffer 15 min). Rule-based NYSE holidays (observance rules, Juneteenth from 2022, Saturday New Year
  not observed) plus known ad-hoc closures (9/11, Reagan, Ford, Sandy, G.H.W. Bush, Carter).
  **Verified against SPY's actual trading days 2000-01-03..2026-11-06 (6,753 sessions, exact match).**
  Officially published ad-hoc closures / early closes are added automatically by the sync
  (`extra_closures`, `extra_early_closes`, `published_years`).
* All completeness checks take an aware `now` and convert to the exchange zone, so they are
  independent of the host time zone and DST.

### Automatic calendar sync (`calendar_sync.py`, zero manual edits)

Production (`app.data.build_data_stack`) uses `load_calendars(state_dir)`: the bundled calendars
overlaid with the latest **valid** synced snapshot under `<state_dir>/calendars/`. A newly published
year becomes usable as soon as it is synced; years nobody has verified still raise
`CalendarCoverageError` (the run refuses to trade — fail closed only for unknown dates, never guess).

| Source | What it gives | How |
|---|---|---|
| NSE `api/holiday-master?type=trading` (`CM` rows) | official holiday list per year (+ session windows if the payload carries `morning_session`/`evening_session`) | one ordinary homepage GET in the same HTTP session (standard cookies), then the API. 401/403/429 trip the circuit breaker → "source refused" alert, last good snapshot kept, no bypass |
| NSE bhavcopy archive | ground truth for **past** dates | a date was a session iff an archive file embeds it in `DATE1` (own file name or the next day's — the Muhurat quirk). Closed only when the archive shows its holiday behaviour (HTTP 200 with an earlier session's file) **and** a later session exists; 404/unreadable files are inconclusive and alerted, never turned into holidays |
| `nyse.com/trade/hours-calendars` | published holiday table (3 years) + early-close footnotes | compared with the rules; page-only closures/early closes are recorded, rule-only holidays are alerted and kept closed (conservative), a rule early close that NYSE does not publish uses the regular 16:00 close (alerted) |

Special sessions (Muhurat, weekend Budget/DR sessions) are announced in NSE circulars, not in the holiday
list: bundled ones are kept, payload ones are recorded, and any session that happened but was unknown is
discovered by the weekly bhavcopy verification and recorded as a `special` session (hours `09:15–15:30`,
the archive does not publish them). Until then the date is treated as closed — the system just does not
trade that day.

**Validation before accepting** (otherwise rejected with an ERROR alert, previous snapshot kept, raw
payload saved under `raw/*-rejected-*`): payload schema (object, non-empty `CM` list, parseable
`tradingDate`, description present, `weekDay` matches the date), no duplicate dates, years within
`today ± 1` (NSE) / `today-1 … today+5` (NYSE), plausible counts (NSE 5–25 rows per year — the official
list includes holidays falling on weekends; NYSE 8–12 weekday holidays), NYSE early closes on weekdays
between 10:00 and 16:00, NYSE table disagreeing with the rules on more than 2 dates per year (likely a
misparse), and **no change to a past date already verified** (by the bhavcopy verification or the bundled
archive scan through 2026-11-06). Bhavcopy-proven closures stay in force even though the official list
never mentions them.

**Storage/provenance**: `<state_dir>/calendars/{nse,nyse}.json` are envelopes `{schema, name,
parser_version, written_at, content_sha256, content}`; each synced year carries `source`, `fetched_at`
(UTC), `payload_sha256` (raw bytes) and `parser_version`; discovered sessions/holidays carry the archive URL,
file sha256 and `DATE1` evidence. Writes are atomic; the last 20 versions are kept in `history/` and raw
payloads in `raw/`. A corrupt/tampered snapshot (checksum mismatch) falls back to the newest valid history
file, then to the bundled calendar.

**Jobs** (`trading_system/app/jobs/calendars.py`, auto-discovered by the scheduler):

* `calendar_sync` (ticks daily): fetches weekly; **daily from 1 Dec to 15 Jan while next (or the current)
  year's list is missing**; backs off 3 days after a refusal. Every tick evaluates
  `coverage_alerts(calendars, now)`: WARNING from 1 Dec (ERROR in the last 7 days) when next year's NSE
  list is missing, WARNING when NYSE's published table for next year is missing, CRITICAL when the current
  year is not covered. Job state: `<state_dir>/calendars/job_state.json`.
* `calendar_verify` (weekly): bhavcopy verification of the last 30 days (uses cached bhavcopies from
  `market_data.sqlite` when present).

Alerts go through `AlertManager.maintenance(level, title, body, market=..., details=...)`. Live check
(2026-11-07): NSE holiday-master answered (HTTP 200, `CM` = 20 rows for 2026, identical to the bundled
list); the NYSE page parsed to 2026–2028 holidays and 5 early closes, all matching the rules.

## Storage (`BarStore`, SQLite)

SQLite was chosen over Parquet: it is in the standard library (pyarrow has no dependable wheel on
Windows ARM64), supports transactional idempotent upserts, and keeps everything in one auditable file.

| Table | Purpose |
|---|---|
| `bars` | PK `(market, symbol, source, date)`; OHLCV + `adj_close`; `fetch_id` of last writer |
| `fetches` | provenance per write: url, fetched_at, range, rows, sha256, basis, inserted/updated, meta |
| `coverage` | date span already requested per `(market, symbol, source)` (prevents pre-listing refetch loops) |
| `revisions` | per-write, per-field summary of changed historical values (rows, date span, max relative change) |
| `corporate_actions` | splits/dividends per source |
| `documents` | raw source files (e.g. bhavcopies), zlib-compressed, sha256-verified on read |

Writing identical bars twice is a no-op (`inserted == updated == 0`). `StoreBackedProvider` fetches
only missing spans: backfill before coverage, and new sessions with a 5-session overlap. If the overlap
disagrees (provider re-adjusted history after a split/dividend, or revised a raw price) the whole
covered span is re-fetched and the change summarized in `revisions`. Coverage only advances to the
last bar actually received, so a lagging source is retried on the next run.

## Data quality

`check_bars(...)` → `QualityReport` (`status`, `passed`, `tradeable`, `failures`, `warnings`,
`to_dict()/to_json()`, `raise_if_untradeable()`). Checks (all thresholds in `QualityPolicy`):

| Check | FAIL when | WARN when |
|---|---|---|
| `schema` | bad index/columns/duplicates (other checks skipped) | |
| `min_bars` | fewer than `min_bars` | |
| `nonpositive_prices` | any price ≤ 0 or volume < 0 | |
| `missing_values` | NaN open/close/adj_close | NaN high/low/volume |
| `ohlc_consistency` | open/close outside high/low by > 0.5% | marginal breach |
| `unfinished_session` | bar dated after the last completed session | |
| `non_session_bars` | bar on a non-session date | |
| `missing_sessions` | any regular session missing in the last 20, or > 1% overall | older isolated gaps; special sessions (Muhurat, weekend budget/DR) not published by the source |
| `staleness` | last bar lags the last completed *regular* session by > `max_stale_sessions` (0) | lag within tolerance, or only special sessions missing |
| `stale_prices` | last 5 bars zero volume (suspended/dead feed) | ≥ 5 unchanged zero-volume closes |
| `unexplained_jumps` | daily close or adj_close move > +50% / < −45% without matching split (−45% so an unadjusted 2:1 split is always caught) | jump explained by a split |
| `adjustment_consistency` | `adj_close > close`; factor decreasing; unexplained step > 10% | final factor ≠ 1; small unexplained step; dividend step ≠ amount |
| `reconciliation` | closes differ from reference by > 1% (split-basis differences accepted); latest bar unreconciled when `require_reference` | dates only in one source (e.g. bhavcopy not yet published for the latest bar); reference unavailable |

Strategies refuse to trade by letting `DataQualityError` propagate (or catching it and emitting no
target). `QualityPolicy(block_on_warn=True)` makes warnings blocking too. Live check (2026-11-07): Yahoo
`.NS` and NSE bhavcopy closes for RELIANCE agreed to 4e-8 over 60 sessions.

Known real-world finding: **Yahoo has no bar for NSE's 2026-02-01 Sunday Budget session**; the gate
reports it as a missing session (WARN when isolated and older than 20 sessions).

## Universe builders (`universe.py`)

* `build_nse_universe` / `fetch_nse_universe`: official `EQUITY_L.csv` EQ/BE rows with `INE` ISINs,
  minus ETF symbols/ISINs (`eq_etfseclist.csv`) and ETF/REIT/InvIT/fund/debt/preference/rights/warrant
  names; Nifty 500 industry mapping when available. `build_nse_etf_universe` for ETFs.
* `build_us_universe` / `fetch_us_universe`: Nasdaq Trader `nasdaqlisted.txt` + NYSE/NYSE American rows
  of `otherlisted.txt`; drops test issues, ETFs, NextShares, `$` tickers and non-common names.
* Liquidity: `nse_session_liquidity_filter` (20 official bhavcopy sessions; default close ≥ ₹50 and
  median traded value ≥ ₹5 crore — refuses to run on fewer sessions), `liquidity_filter` on bar frames
  (US default price ≥ $5 and $1M dollar volume; `statistic="median"|"mean"`).
* Unexpected source schemas raise `SchemaError`; an unfiltered universe is never returned.

## Corporate actions

`CorporateAction(symbol, ex_date, kind, value, source)` — `value` is the share multiplier for splits
(2.0 = 2-for-1; Indian bonus issues appear as splits) or cash per share for dividends.
`parse_yahoo_events`, `adjust_verified_splits`, `back_adjusted_close` (CRSP-style, for verification),
`cumulative_split_multiplier`.

### Corporate actions on holdings (automatic; `app/corporate_actions.py`)

The daily **settle** step applies corporate actions to **paper** holdings before simulating the open
(so a sale at the ex-date open still collects the dividend): for each held symbol, actions from the
bars' `attrs["corporate_actions"]` with `position opened < ex_date <= session_date` are applied to the
paper broker, the OMS ledger (explicit `OmsStore.apply_split` / `apply_cash_credit` with a
`ledger_adjustments` audit row + `ledger_corporate_action` audit event) and the risk engine's strategy
books (`attribute_position`), each idempotent on the key `"<M>:<kind>:<symbol>:<ex_date>"`, then
alerted (INFO).

* Split/bonus (`value` = shares after / before): quantity `floor(q × ratio)`, cash-in-lieu for the
  fraction at the ex-date close, `avg_cost / ratio`, last mark `/ ratio` (equity is continuous, so no
  fake drawdown). Open orders for the symbol are cancelled (conservative) and reported.
* Cash dividend: `q × amount` credited (gross; withholding/dividend tax is not modelled). Yahoo states
  past dividends in post-split shares; when a later split is also pending, the amount is un-adjusted.
* Real brokers (Kite/Alpaca) apply corporate actions themselves: actions on held symbols are only
  reported (alerted once), nothing is changed locally.

### Symbol changes, listings and frozen holdings (`symbol_changes.py`, `app/jobs/universe.py`)

* **NSE symbol changes**: official `https://nsearchives.nseindia.com/content/equities/symbolchange.csv`
  (verified 2026-11: header `NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE`, dates like
  `30-OCT-2019`, ~1,080 rows since 2003; the legacy `SM_KEY_SYMBOL,SM_NEW_SYMBOL,SM_APPLICABLE_FROM`
  schema is also accepted; anything else raises `SchemaError`). `SymbolChangeFeed` caches it with
  provenance (url, sha256, fetched_at) in `<state_dir>/universe/IN/symbolchange.{csv,json}` and refreshes
  it at most daily, only when something is held; a failed refresh keeps the cached copy. A held (or
  open-order) symbol renamed with an effective date on/before the session (and after the holding was
  opened, which protects against re-used symbols) is migrated in settle: position, cost, mark, OMS
  ledger, risk books and frozen entry move to the new symbol; open orders are cancelled; INFO alert.
  The quality gate checks such a holding under its new symbol.
* **U.S.**: no free official rename feed. Held symbols missing from the Nasdaq Trader directories are
  reported (WARNING) and frozen, never migrated automatically.
* **`universe_refresh`** maintenance job (every 30 days; never trades): downloads the official lists
  (NSE `EQUITY_L.csv` + `eq_etfseclist.csv`, Nasdaq Trader `nasdaqlisted.txt` + `otherlisted.txt`) and
  the NSE symbol changes, writes `<state_dir>/universe/<M>/listings-YYYY-MM-DD.json` + `latest.json`
  (symbols, counts, source URLs/sha256/fetch time), reports new/removed/renamed symbols, maintains
  `removed.json` (symbols that left the listings; re-listed ones are dropped) and alerts on held symbols
  that disappeared without a rename.
* **Frozen holdings** (`<state_dir>/markets/<M>/frozen.json`: reason, kind, since, last mark): a held
  *stock* whose data fails the quality gate (stale, suspended, delisted) or that is in `removed.json`
  without a rename is frozen with one WARNING alert instead of blocking every run. It is excluded from
  the strategies' incumbents, never gets an order (the planner drops its target and price), and is
  valued at its last mark for planning/risk/reconciliation — a deliberate choice so the risk engine can
  value the book and does not block every buy for an unpriced holding. It unfreezes automatically
  (INFO) once it is listed and has clean, current data again. Core instruments (benchmark, sleeve ETFs,
  defensive fallback) are never frozen: their data failure still blocks the run (fail closed).

### Complex corporate actions: review queue and freeze (`app/action_review.py`, `corporate_action_watch`)

Only well-defined actions are booked automatically (splits/bonuses/consolidations, cash dividends,
official NSE symbol changes). Actions whose cash/stock terms this system must not guess are detected on
**held** symbols and put in a per-market review queue `<state_dir>/markets/<M>/corporate_action_review.json`
(with evidence: purpose text or filing, date, URL) by the daily `corporate_action_watch` job:

| Source | Detected | Policy |
|---|---|---|
| BSE corporate actions (cached by `reference_data_refresh`), mapped to NSE holdings by ISIN (`universe/IN/isins.json`, official `EQUITY_L.csv` + ETF list, weekly) then symbol; ex-dates −30/+90 days | amalgamation/merger, demerger/spin-off, rights issue, capital reduction, resolution plan | **freeze** |
| same | buy-back | review (alert only: a holder who does not tender is unaffected) |
| SEC EDGAR `submissions` per held U.S. company (needs the SEC contact; ≤ 120 companies/day), filings in the last 30 days | DEFM14A (merger proxy), SC 14D9 (tender offer for the company's shares), 8-K item 5.01 (change in control) | **freeze** |
| same | Form 25-NSE/25 (delisting), 15-12B/G, SC TO-T, 8-K item 3.01 — class-specific (often notes/preferreds/debt; EDGAR's index does not say which class) — and 8-K 2.01 | review (a real delisting of the held stock is frozen by the listings path) |

A *freeze* item freezes the holding in the next daily run through the existing frozen-holdings mechanism
(valued at its last mark, never traded, excluded from strategies; kind `corporate_action`) with one
WARNING alert; it is **not** released automatically while the item is pending, even when the data is
clean again. Every new item raises one alert. Items are listed on the dashboard's *Risk & data quality*
page and resolved by an operator after checking the terms (and, if shares/cash changed, reconciling the
paper account by hand — resolving never books anything):

```powershell
python -m trading_system review-actions list
python -m trading_system review-actions resolve --market IN --symbol XYZ --reason "checked scheme terms; no change"
```

NSE `symbolchange.csv` renames stay on the automatic rename path (and move any queue items).

## Free reference data: survivorship, corporate actions, benchmarks, fundamentals

All sources below are public and need **no account or API key** (verified live 2026-11-08 by the
opt-in smoke tests). Each is cached with provenance (URL, fetch time, sha256), validated before it
replaces a cached copy (a login page or schema change never overwrites good data), fetched through the
polite `HttpClient` (per-host spacing, bounded retries, 403/429 trip the circuit breaker - nothing is
bypassed), and refreshed by the `reference_data_refresh` job ([ops.md](ops.md#maintenance-jobs-self-health)).

| Module | Source | Covers | Status / caveats |
|---|---|---|---|
| `nse_archive.parse_nse_delisted`, `NseDelistedFeed` | NSE `content/equities/delisted.xlsx` (nsearchives + archives mirrors) | India: every delisted company with date and type (voluntary, compulsory, liquidation, ITP exit), compulsory delistings with exit price | Works. Parsed with the stdlib XLSX reader `xlsx.py` (zip-size caps, DOCTYPE rejected). |
| `nse_archive.NseBhavcopyArchive` | NSE legacy `cmDDMONYYYYbhav.csv.zip` (to 2024-07-05) and UDiFF `BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip` (2024-01-01 on) | India: whole-market official EOD for every security that traded, **including later-delisted names** | Works. Embedded date must equal the request; holidays are 404. **Neither format adjusts `PREVCLOSE` for splits/bonuses** (verified TATASTEEL 2022-07-28, RELIANCE 2024-10-28). Cached as raw ZIPs in a `BarStore` document table. |
| `nse_archive.build_nse_panel`, `PointInTimeNseUniverse` | the archive + `symbolchange.csv` + `delisted.xlsx` | India: point-in-time universe (EQ/BE company shares, `INE` ISINs; ETFs excluded), renamed series merged, departures annotated with the official delisting record | Research/backtests (the daily strategies still use current listings). |
| `nse_archive.adjustment_factors` | BSE corporate actions (below), mapped to NSE by ISIN then symbol | CRSP-style back-adjustment for splits/bonuses/consolidations (applied **only when the ex-date price ratio confirms the announced ratio**) and cash dividends | Rejected/unmapped events are reported, never guessed. |
| `bse.BseCorporateActionFeed`, `parse_purpose`, `map_to_nse` | `api.bseindia.com/BseIndiaAPI/api/DefaultData/w` (ex-date range) and `ListofScripData/w` (scrip master with ISIN) | India: splits, bonuses (`a:b` = a new per b held), consolidations, dividends with amount, and informational rights, buy-backs, amalgamations/schemes, spin-offs/demergers, capital reductions, resolution plans | Works with the ordinary `Referer`/`Origin` of bseindia.com. **Fragile**: Akamai returned `403 Access Denied` after ~10 quick probe requests and lifted it later, so the client waits 3 s between requests, caches per year (closed years are final), and backs off 3 days after a denial. |
| `nifty_indices.TotalReturnIndexSource` | official `niftyindices.com/Backpage.aspx/getTotalReturnIndexString` (POST) | Nifty 50 / 200 / 200 Momentum 30 total-return index | **The official endpoint now redirects to a login page** (2026-11-08), detected as `AccessDeniedError`; tried weekly. Fallback: official NSE daily `ind_close_all_DDMMYYYY.csv` (close + dividend yield) -> `estimate_total_return_index` (yield accrued daily), basis `estimated_tri_from_official_price_and_yield` - an estimate, never labelled official. |
| `sp500.Sp500Membership`, `refresh_sp500` | [fja05680/sp500](https://github.com/fja05680/sp500) (MIT) `S&P 500 Historical Components & Changes (Updated).csv` + `sp500.csv` | U.S.: point-in-time S&P 500 constituents since 1996 (`members_on(d)`), spans, changes; ticker renames inferred from the current list's "Date added" (FB->META, ANTM->ELV, ...; weak matches flagged) | Vendored xz snapshot in `resources/` with the original sha256 (`sp500_manifest.json`, license file); monthly refresh into the state dir, used only if valid and not older. Community-maintained; lags (snapshot ends 2026-08-18). |
| `sec_edgar.SecEdgarClient`, `fundamental_factors`, `parse_form_index` | SEC `company_tickers.json`, `companyfacts`, `submissions`, `frames`, `full-index/YYYY/QTRn/form.gz` | U.S.: XBRL fundamentals with **point-in-time joins on the filing date** (gross profitability, ROE, book equity, shares, book-to-market given a price) and delisting filings (Form 25-NSE / 25) | Requires the SEC contact (`"<name> <email>"`: `TS_SEC_CONTACT` or `secrets set sec_contact`) for the SEC User-Agent; 8 requests/s (SEC limit 10). `frames` are **not** point-in-time (restated values) - exploration only. Optional data module; no strategy uses it. |
| `india_financials.IndiaFinancials` | NSE `api/corporates-financial-results` (filing list with broadcast timestamp) + the filed XBRL instances (`nsearchives.nseindia.com/corporate/xbrl/...`, Ind-AS `in-bse-fin` taxonomy) | India: quarterly results — revenue, net profit, EPS (basic/diluted), and total assets / equity when the filing has a balance sheet; **point-in-time on the IST broadcast timestamp**, consolidated preferred | Optional module (no strategy uses it): `python -m trading_system.data financials --symbols INFY --as-of 2025-01-31T00:00:00+05:30`. Warms the NSE homepage cookie, ≤ 30 requests per instance, caches lists (1 day) and XBRL (forever); XBRL with DOCTYPE/ENTITY is rejected; an HTML answer = Akamai block → `AccessDeniedError`, the circuit breaker stops further requests and `point_in_time` returns `None` with `status[symbol]`. The quarter context is chosen by the latest reporting-period start (INFY Q2 FY25 mislabels its context `FourD`). BSE XBRL is not used (same filings; stricter bot protection). |

**U.S. corporate-action cross-check.** When a held U.S. symbol disappears from the Nasdaq Trader
directories, `universe_refresh` now attaches SEC evidence: the CIK remembered from the ticker history
(`reference/US/sec/cik_history.json`, kept even after a ticker leaves SEC's list) and any Form 25-NSE/25
filings in the cached quarters ("delisted" vs. "no delisting filing: a rename is possible"). India
holdings that vanish get the official `delisted.xlsx` record. The Nasdaq Trader symbol-change page
(`Trader.aspx?id=SymbolChanges`) is rendered by JavaScript behind an Incapsula challenge and is
**not** used.

**Evaluated, not adopted.** `jugaad-data` 0.37.0 (maintained) works today (bhavcopy download, NSE
website corporate actions, stock history) but wraps NSE's cookie-session website APIs and duplicates the
official archives used here; not added as a dependency. NSEpy is broken and unused.

**Research use.** `honest-test/survivorship_bias.py` (research repository) re-runs the frozen India and U.S. stock-momentum rules
on these point-in-time universes to quantify survivorship bias (new research trials; see the research
README).

## Optional sources and secrets

Everything works unchanged without keys; each source switches on when its secret is present.

| Secret name | Environment variable (wins) | Keyring (service `trading_system`) | Enables |
|---|---|---|---|
| `tiingo` | `TS_TIINGO_API_KEY` | `tiingo` | `TiingoProvider`: U.S. fallback after Yahoo + non-blocking cross-check; delisted-ticker history for `honest-test/survivorship_bias.py` (cached, ≤ 45 new requests per run) |
| `alpaca_key_id`, `alpaca_secret_key` | `TS_ALPACA_KEY_ID`, `TS_ALPACA_SECRET_KEY` | `alpaca_key_id`, `alpaca_secret_key` | `AlpacaDataProvider` (paper keys; market-data API only): U.S. fallback + cross-check (both needed) |
| `sec_contact` | `TS_SEC_CONTACT` | `sec_contact` | SEC EDGAR (User-Agent contact): fundamentals, U.S. delisting evidence, `corporate_action_watch` U.S. filings |

Store them in the OS keyring (Windows Credential Manager) — values are read from a hidden prompt (or
`--stdin`), never echoed, never written to files or logs; `status` shows presence and where it came from,
never values:

```powershell
python -m trading_system secrets set tiingo
python -m trading_system secrets set alpaca_key_id
python -m trading_system secrets set alpaca_secret_key
python -m trading_system secrets set sec_contact        # "<name> <email>"
python -m trading_system secrets status                 # configured / not configured per secret
python -m trading_system secrets delete tiingo
```

Each daily run records which providers served every instrument, fallbacks, cross-check mismatches and
the optional sources' configured/not configured state (`data_refresh` step output `sources`); the
dashboard shows them on the *Runs* and *Risk & data quality* pages.

## Known limitations and gaps

* **Survivorship bias** (production universes): the daily strategies still rank current listings. The
  point-in-time NSE universe (archive incl. delisted names) and point-in-time S&P 500 membership are
  available for research/backtests; Yahoo still has no prices for most delisted U.S. companies, so U.S.
  backtests remain partly survivorship-biased (quantified in the research output) unless a Tiingo key is
  configured (then delisted members are filled from Tiingo; a reused ticker may map to a different
  company on Tiingo — the fill count is reported).
* Corporate actions on holdings: only splits/bonuses/cash dividends are applied automatically (+ official
  NSE symbol changes; U.S. renames detected, not migrated). Mergers, demergers, rights issues, capital
  reductions, U.S. delistings/tender offers freeze the holding for manual review; buy-backs are only
  alerted. Nothing books their terms, and a delisting payout is not modelled (the holding stays frozen at
  its last mark). NSE's corporate-action website API requires browser cookies and is intentionally not
  scraped; the official-first adjustment uses Yahoo's split/dividend events verified against official
  prices (BSE actions are used for research adjustment and for the review queue). A dividend whose
  ex-date falls on a non-session day is applied by Yahoo on the previous session and by
  `adjustment_factors` on the next one (one-day `adj_close` offset, e.g. LIQUIDBEES 2025-08-31).
* Official Nifty TRI needs a niftyindices login; the free fallback is a labelled estimate.
* Nasdaq fallback has no dividend adjustment; Yahoo `adjclose` methodology is the provider's own and is
  checked for internal consistency, not independently audited.
* NSE calendars before 2020 are not covered; years after 2026 become available automatically once NSE
  publishes them and `calendar_sync` stores them (until then those dates fail closed, with alerts from
  1 Dec). Unannounced NYSE closures after 2026-11-06 are known only once NYSE lists them on its page.
* Daily bars only; no intraday, no corporate-action-aware volume beyond split scaling.
* Yahoo and Nasdaq endpoints are unofficial and may change or rate-limit without notice; failures are
  surfaced as typed errors, never silently filled.

## Tests

```powershell
python -m pytest tests\data -q                                    # offline; no network
$env:TRADING_SYSTEM_NETWORK_TESTS="1"; python -m pytest -m network tests\data -q   # opt-in live smoke
```

Fixtures include real (trimmed) Yahoo payloads (RELIANCE 2024 bonus split, SPY dividend), real NSE
bhavcopies around the split, a Nasdaq payload, and the verified NSE/US session lists. `fixtures/reference/`
holds trimmed real legacy/UDiFF archive bhavcopies (TATASTEEL 2022 split, RELIANCE 2024 bonus), NSE index
snapshots, a BSE corporate-action sample, Apple's SEC companyfacts, an EDGAR form index and the structure
of NSE `delisted.xlsx` (`tests/data/test_reference_sources.py`, `tests/app/test_reference_data_job.py`).
The opt-in smoke tests also hit each new source once (the SEC one needs the SEC contact; Tiingo/Alpaca
are skipped without keys; BSE and NSE financials are skipped with a reason when Akamai refuses the
client). Offline coverage of this round: `tests/data/test_official_india.py` (adjustment, verification,
fallback, archive origin, source-aware reference), `test_optional_sources.py` (Tiingo/Alpaca decoding,
token handling, budgets, secrets CLI, stack wiring, survivorship fill), `test_india_financials.py` (real
trimmed INFY XBRL + results list) and `tests/app/test_action_review.py` (queue, freeze/no-release, SEC/BSE
policies).
