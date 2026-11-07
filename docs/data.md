# Data layer (`trading_system/data`)

Paper-first market data for NSE (India) and US equities/ETFs. Every provider
implements `trading_system.core.interfaces.MarketDataProvider` exactly:

```python
get_daily_bars(instrument, start, end) -> pandas.DataFrame   # date index; open, high, low, close, adj_close, volume
is_session_complete(market, d) -> bool
trading_calendar(market, start, end) -> list[date]
```

No credentials are used anywhere. This layer never places orders.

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
| `provider_split_dividend_adjusted` | Yahoo | split- and dividend-adjusted total-return proxy |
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
| `FallbackProvider` | any | ordered list | First successful source wins; attempts in `attrs["fallback_attempts"]`. Only source errors trigger fallback, never quality errors. |
| `MarketRouter` | any | per-market routing | Used for reconciliation references. |
| `StoreBackedProvider` | any | wraps a provider + `BarStore` | Incremental, idempotent caching (below). |
| `QualityGatedProvider` | any | wraps a provider (+ reference) | Runs the quality engine; raises `DataQualityError` when untradeable. |

`build_market_data()` wires: IN = Yahoo `.NS` reconciled against NSE bhavcopy; US = Yahoo → Nasdaq fallback,
reconciled against Nasdaq. With a store path every source is cached.

**Stooq was evaluated and dropped**: its CSV endpoint now serves a JavaScript proof-of-work
challenge, which is an access control. We do not bypass access controls.

### Politeness

`HttpClient` (one per source) enforces a per-host minimum interval (NSE 0.5 s, Yahoo 0.25 s,
Nasdaq 0.5 s), timeouts (20 s), bounded exponential backoff honouring `Retry-After`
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
  `CalendarCoverageError` — nothing is guessed. Extend with
  `NSECalendar.bundled().with_holiday_master(payload)` (from `fetch_nse_holiday_master`, which may be
  refused without browser cookies) or `with_special_session(...)`.
* `USCalendar` (ET, 09:30–16:00, 13:00 early closes on Jul 3 / day after Thanksgiving / Christmas Eve,
  buffer 15 min). Rule-based NYSE holidays (observance rules, Juneteenth from 2022, Saturday New Year
  not observed) plus known ad-hoc closures (9/11, Reagan, Ford, Sandy, G.H.W. Bush, Carter).
  **Verified against SPY's actual trading days 2000-01-03..2026-11-06 (6,753 sessions, exact match).**
  Future ad-hoc closures cannot be predicted; add them via `USCalendar(extra_closures=...)`.
* All completeness checks take an aware `now` and convert to the exchange zone, so they are
  independent of the host time zone and DST.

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

## Known limitations and gaps

* **Survivorship bias**: universes are current listings only; delisted/merged names are absent. Free
  sources offer no point-in-time constituent history, so backtests over these universes overstate returns.
* Corporate actions: only Yahoo splits/cash dividends. No rights issues, spin-offs, mergers, symbol
  changes or special-dividend classification. NSE's corporate-action API requires browser cookies and is
  intentionally not scraped. NSE bhavcopy prices are unadjusted (splits/bonuses appear as jumps, flagged
  unless a matching Yahoo split is supplied).
* Nasdaq fallback has no dividend adjustment; Yahoo `adjclose` methodology is the provider's own and is
  checked for internal consistency, not independently audited.
* NSE calendars before 2020 or after 2026 need an official holiday-master payload; US ad-hoc closures
  after 2026-11-06 are unknown until announced.
* Daily bars only; no intraday, no corporate-action-aware volume beyond split scaling.
* Yahoo and Nasdaq endpoints are unofficial and may change or rate-limit without notice; failures are
  surfaced as typed errors, never silently filled.

## Tests

```powershell
python -m pytest tests\data -q                                    # offline; no network
$env:TRADING_SYSTEM_NETWORK_TESTS="1"; python -m pytest -m network tests\data -q   # opt-in live smoke
```

Fixtures include real (trimmed) Yahoo payloads (RELIANCE 2024 bonus split, SPY dividend), real NSE
bhavcopies around the split, a Nasdaq payload, and the verified NSE/US session lists.
