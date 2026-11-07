# Reference rates registry

Brokerage schedules, statutory levies (STT, stamp duty, exchange/SEBI charges, GST), U.S.
regulatory fees and India tax/LRS figures cannot be fetched reliably from any API. Instead of
hard-coding them in several places, they live in **one dated registry** and the system watches
it for you:

* `trading_system/reference/rates.toml` - every hand-maintained rate, with unit, effective date,
  the date it was last verified, its source URLs and a staleness threshold.
* `trading_system/reference/__init__.py` - typed, validated loader (`load_rates() -> RateRegistry`).
* `trading_system/app/jobs/rates.py` - the monthly `rate_staleness` maintenance job, which
  **only alerts; it never changes a value**.

Nothing needs to be edited for the system to keep running. You only act when an alert asks you
to review something (typically once or twice a year, e.g. when the SEC resets the Section 31 fee).

## What is in the registry

| Group | Entries | Used by |
|---|---|---|
| India delivery costs (Zerodha CNC) | brokerage, STT stock buy/sell, equity-ETF sell STT, stamp duty, NSE/BSE transaction charges, SEBI fee, IPFT, GST, DP charge, LIQUIDBEES DP | `broker.costs.IndiaRates` defaults |
| U.S. | commission, SEC Section 31 fee, FINRA TAF + per-trade cap | `broker.costs.USRates` defaults |
| Assumptions | default slippage (India stock/ETF, U.S.); risk-engine fee **estimates** | `IndiaCostModel` / `USCostModel` defaults; mirrors `app/config/risk_{in,us}.toml` |
| Regulatory | LRS USD 250,000 per FY; SEBI retail-algo 10 orders/second threshold | mirrors `risk.lrs.LRSConfig`; informational |
| Tax (India) | TCS on LRS (INR 10 lakh threshold, 20% rate - **UNVERIFIED**); listed-equity STCG 20% / LTCG 12.5% above INR 1.25 lakh (from 23 Jul 2024); U.S. shares long-term after 24 months | informational only |

Tax and regulatory entries are marked `informational = true`: no trading calculation uses them.
They are recorded so the assumptions are visible and dated - **verify them with your CA/broker**.

The risk-engine fee estimates in `app/config/risk_*.toml` are deliberately conservative (above the
modelled delivery cost) and remain authoritative for the risk engine; the registry mirrors them and
`tests/reference/test_rates.py` fails if the two disagree. Likewise for `LRSConfig` defaults.

### Entry format

```toml
[[rates]]
id = "us.finra_taf"                       # unique, referenced from code
category = "cost"                         # cost | assumption | tax | regulatory
values = { per_share = "0.000195", max_per_trade = "9.79" }   # or: value = "0.001"
unit = "USD per share sold / USD cap per trade"
effective_from = 2026-01-01               # or "unknown" (never guessed)
verified_on = 2026-11-07                  # last time a human checked the sources
max_age_months = 6                        # costs 6; tax/regulatory/assumptions 12
source_urls = ["https://www.finra.org/..."]      # fetched monthly and hash-compared
reference_urls = ["https://..."]                 # cited but never fetched (bot-blocked, PDFs)
informational = false                     # true = not used by calculations
verified = true                           # false = known UNVERIFIED estimate
notes = "..."
```

Values are decimal strings (or integers); floats are rejected so binary rounding can never alter a
statutory rate. The loader fails closed on duplicate ids, unknown keys, bad dates, non-https URLs
or non-numeric values - the broker cost models will not import with a broken registry.

## How code uses it

`trading_system/broker/costs.py` reads its defaults from the registry at import, so
`IndiaRates()`, `USRates()`, `IndiaCostModel()` and `USCostModel()` always reflect `rates.toml`.
`IndiaRates.as_of` / `USRates.as_of` are the oldest `verified_on` among the entries they use, and
`sources` lists their URLs. Everything stays overridable, e.g.
`IndiaCostModel(IndiaRates(stt_stock=Decimal("0.0012")))`.

`tests/broker/test_cost_registry.py` pins the current numeric values (registry == cost model
defaults == the values originally hard-coded), so an accidental edit fails the tests.

## The monthly `rate_staleness` job

Auto-discovered from `trading_system/app/jobs/` and run by the ops scheduler every 30 days
(`run_due_jobs`; state in `<state_dir>/maintenance.json`). Each run:

1. **Overdue check** - entries whose `verified_on + max_age_months` is in the past raise one
   WARNING alert listing them (value, unit, sources). Known UNVERIFIED estimates are named too.
2. **Source-change check** - each distinct `source_urls` page is fetched politely: one GET per URL,
   sequential with ~1 s spacing, 20 s timeout and a descriptive User-Agent. The page is reduced to
   its visible text (tags, scripts/styles, punctuation, dates, times, copyright years and long
   hex ids removed), SHA-256 hashed and compared with
   `<state_dir>/reference/source_hashes.json` (`url`, `hash`, `fetched_at`, `status`,
   `consecutive_failures`, `rate_ids`, ...).
   * first sight of a URL: baseline recorded, no alert;
   * same hash: nothing;
   * different hash: WARNING "Rate source page changed - review <ids>" (values NOT changed
     automatically); the new hash becomes the baseline so you are told once per change;
   * fetch error: counted; after 3 consecutive failures a WARNING names the unreachable pages.
     Errors never crash the job, and the previous hash is kept.

Normalisation is best-effort: a site redesign also triggers a "changed" alert. That is a false
positive by design - re-check the listed rates and move on.

The job returns a summary (`stale`, `unverified`, `sources_checked`, `baselined`, `unchanged`,
`changed`, `failed`) that is stored as `last_result` in `maintenance.json`.

## When an alert arrives: re-verify and bump `verified_on`

1. Open each source URL listed in the alert (and the `reference_urls` of the entry).
2. If the published rate is unchanged, set `verified_on` to today's date in `rates.toml`.
3. If it changed, update `value`/`values`, `effective_from` and `verified_on`, and update the
   pinned value in `tests/broker/test_cost_registry.py` (and, for risk fee estimates / LRS, the
   mirrored config in `app/config/risk_*.toml` or `risk/lrs.py`) in the same commit.
4. If a source moved, fix `source_urls`; the next run records a new baseline. Move pages that
   block automated clients (HTTP 403, CAPTCHA) to `reference_urls`.
5. Run `python -m pytest tests/broker tests/reference -q`.

Nothing else is required: the next scheduler tick picks up the new file.

To force a check now: `python -m trading_system maintenance --job rate_staleness --force`, or from
Python `run_due_jobs(ctx, {"rate_staleness": JOBS["rate_staleness"]}, force=True)` /
`trading_system.app.jobs.rates.run_rate_staleness(ctx)`. To disable the job, add
`rate_staleness` to the ops `maintenance.skip_jobs` setting.
