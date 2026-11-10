# U.S. SEC-fundamentals research — addendum results (10 November 2026)

**Answer: still no.** None of the SEC-based strategies beat SPY on the 2023-01-03 – 2026-11-05
second look:
* gross profitability, quality composite, momentum+quality, PEAD and SPY-core combos;
* the Tiingo-filled re-runs of the earlier finalists.

None matched SPY with materially lower drawdown, and none reached DSR > 0.9 (101 trials).
**Recommendation: keep SPY buy-and-hold; do not paper-trade any of these.**

* Plan: [`PREREGISTRATION-ADDENDUM.md`](PREREGISTRATION-ADDENDUM.md), committed `250eb98` before any run.
* Code: [`../us_sec_research.py`](../us_sec_research.py) (runner) and [`../us_sec_data.py`](../us_sec_data.py)
  (Tiingo, SEC companyfacts, 8-K Item 2.02 events, ticker→CIK candidates).
  Tests: [`../test_us_sec_research.py`](../test_us_sec_research.py).
* Charts: [`charts.html`](charts.html).
* Data:
  * `results.csv`, `summary.json`;
  * dev stage, committed before the second look: `dev_*.csv`, `finalists.json`;
  * coverage: `coverage.csv`, `tiingo_fill.csv`, `cik_map.csv`;
  * `delisting_exits.csv`, `daily_equity.csv.gz`;
  * the frozen-input manifest `input_manifest.json`.

## Protocol (each stage once)

1. **prepare** (`ce8e925`) froze every identity decision and input file by SHA-256 (no returns used):
   * Tiingo: 124 of 136 requested series accepted;
   * 773 of 822 symbols mapped to a CIK;
   * 762 CIKs' earnings-event files;
   * all Yahoo/ETF/^IRX caches and the vendored membership files.
2. **dev** (`1144f58`): prices, Tiingo series and 8-K events truncated at 2022-12-30. Finalists are the
   top 3 of F1, F2, F3, P1,
   C3, C4 by validation (2017–2022) excess Sharpe:
   * **F3** momentum + GP/A: 0.645;
   * **F1** GP/A: 0.633;
   * **F2** quality composite: 0.628.

   SPY scored 0.588. F3 became the C3/C4 satellite. The F/P accounts start 2011-04-01: the first
   month-end with ≥ 200 valid names for every F/P variant, which is XBRL phase-in, not returns.
3. **second look** (once). It refused unless the code, manifest and dev artifacts were unchanged, then
   wrote a write-once marker. **Look-ahead check:** all 11 accounts' pre-2023 daily equity matched the
   dev stage exactly (4,531 sessions, max relative difference 3.3e-16, same missing pattern).

**Deviations from the plan (disclosed).**
* **SEC facts were not truncated in dev**, contrary to the addendum. Both stages loaded the full
  companyfacts, so the equity match proves no leak through prices and events only. Fundamentals rely
  on the filing-date filter instead: `filed <= as_of`, with as_of the day before the signal. That filter
  is covered by the unit tests `test_factors_ignore_filings_after_as_of` and
  `test_factor_panel_uses_day_before_signal`.
* **The F/P buffer was seeded before the first live month.** Buffered holdings were built monthly from
  2010, including months below the 200-name threshold. The first live portfolio (2011-04-01) therefore
  kept never-held "incumbents" ranked within the buffer instead of a fresh top-k. This is
  deterministic and uses no future data.
* **Tiingo acceptance** uses the exchange's last trading session of each month (exact match).
* **A `prepare` stage** froze all inputs by hash before dev.

**2023–2026 is a second look, not a holdout.** It was evaluated once on 9 November, and earlier repo
work inspected it for SPY, momentum, low-vol, 52-week-high, trend and equal-weight designs.

## Second look: 2023-01-03 – 2026-11-05, net of costs

DSR uses **101 trials** (92 prior + 9 new). Dispersion is max(empirical 0.0138, 0.0144).

| | Variant | Total return | CAGR | Sharpe | Sortino | Max DD | Calmar | Turnover/yr | IR vs SPY | DSR (101) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| | **SPY buy-and-hold (TR)** | **101.0%** | **20.0%** | **1.00** | **1.46** | **-18.8%** | **1.07** | 0.00 | -- | -- |
| ★ | F3 Momentum + GP/A | 62.4% | 13.5% | 0.59 | 0.85 | -18.1% | 0.74 | 1.24 | -0.76 | 0.51 |
| ★ | F1 Gross profitability | 43.2% | 9.8% | 0.40 | 0.59 | -18.1% | 0.54 | 0.47 | -0.92 | 0.36 |
| ★ | F2 Quality composite | 57.6% | 12.6% | 0.56 | 0.82 | -20.6% | 0.61 | 0.56 | -0.86 | 0.48 |
| | P1 PEAD (earnings-announcement return) | 69.3% | 14.7% | 0.69 | 0.99 | -20.2% | 0.73 | 3.58 | -0.65 | 0.59 |
| | C3 70% SPY + 30% F3 | 88.9% | 18.1% | 0.89 | 1.29 | -18.5% | 0.98 | 0.39 | -0.75 | 0.73 |
| | C4 50% SPY + 50% F3 | 81.1% | 16.8% | 0.81 | 1.17 | -18.4% | 0.91 | 0.65 | -0.76 | 0.67 |
| s | S1t Low volatility (Tiingo-filled) | 31.2% | 7.3% | 0.30 | 0.43 | -9.5% | 0.77 | 0.52 | -0.81 | 0.29 |
| s | S5t 52-week high (Tiingo-filled) | 39.4% | 9.1% | 0.42 | 0.58 | -12.3% | 0.74 | 3.97 | -0.98 | 0.38 |
| s | C1t 70% SPY + 30% S5t | 80.8% | 16.7% | 0.90 | 1.29 | -16.8% | 0.99 | 1.22 | -0.99 | 0.73 |
| | Equal-weight PIT members (diagnostic) | 65.0% | 14.0% | 0.69 | 1.01 | -17.7% | 0.79 | 0.39 | -0.67 | -- |

★ = pre-registered finalist; s = sensitivity re-run (counted trial).

**Success needed two conditions:**
1. Either total return > SPY, or CAGR within 1 pp of SPY with |max DD| ≤ 0.75 × |SPY max DD|.
2. DSR > 0.9.

Nothing passed the return leg or the DSR leg. S1t and S5t met the drawdown half (−9.5%, −12.3% vs the −14.1% bar) but trailed SPY's CAGR by 11–13 pp. Cost drag was ≤ 0.43%/yr (S5t); the gap is not a cost artefact.

## Validation 2017–2022 (used for selection) and full period

| Variant | Validation return / Sharpe / Max DD | Full return / Sharpe / Max DD |
|---|---|---|
| SPY (2010–2026) | 90.0% / 0.59 / -33.7% | 783.5% / 0.77 / -33.7% |
| F3 Momentum + GP/A (from 2011-04) | 112.6% / 0.64 / -32.7% | 580.4% / 0.68 / -32.7% |
| F1 GP/A | 105.5% / 0.63 / -33.3% | 453.9% / 0.63 / -33.3% |
| F2 Quality composite | 108.6% / 0.63 / -33.1% | 507.8% / 0.65 / -33.1% |
| P1 PEAD | 74.7% / 0.49 / -40.3% | 429.0% / 0.58 / -40.3% |
| C3 70/30 | 96.9% / 0.61 / -33.4% | 612.2% / 0.73 / -33.4% |
| S1t Low volatility | 86.6% / 0.64 / -36.3% | 510.6% / 0.75 / -36.3% |

* **Full-period comparison.** SPY over the same 2011-04 start returned 625.2% (Sharpe 0.75), so every
  F/P strategy also trailed SPY over the full period.
* **Validation.** The quality tilts beat SPY's validation Sharpe only slightly (0.63–0.65 vs 0.59), with
  similar drawdowns. That edge did not persist in 2023–2026, which was dominated by cap-weighted
  mega-caps.
* **S1t on the train window.** DSR was 0.93 on 2010–2016, but that window is in-sample for the low-vol
  idea and is not the success window.

## Tiingo coverage change (point-in-time S&P 500 member-months with a price at the signal close)

| Window | Yahoo only | With Tiingo | CIK mapped |
|---|---:|---:|---:|
| Train 2010–2016 | 73.6% | **89.2%** | 96.2% |
| Validation 2017–2022 | 88.5% | **97.0%** | 98.7% |
| 2023–2026 | 97.0% | **99.6%** | 99.7% |
| Full | 84.3% | **94.4%** | 97.9% |

* **Rejected Tiingo series.** Twelve series failed the pre-registered rule (closes on ≥ 90% of the
  symbol's member month-ends): reused tickers or partial/relisted series.
  * Reused: ALTR (Altair 2017+, not Altera), MON, PLL, STR.
  * Partial or relisted: DNB, FTR, HAR, LLTC, WRK, and DO (Diamond Offshore's 2022–24 relisting).
  * Empty: MDP, NYX.
* **Delisting exits now fire.** With delisted names present, 199 exits were recorded while held, counted
  per account (EW 71, S5t 37, ...; C1t/C3/C4 repeat their satellites' exits). They cover 71 distinct
  symbols. The 9 November run had zero.
  * The pre-registered edge case occurred 17 times (e.g. ANDV, ARG, BCR, HCBK, LLL, SCG): the last close
    fell exactly on a signal date, so the stock was exited one month late at that last close.
* **Sensitivity.** Filling the survivorship gap **lowered** the earlier finalists' pre-2023 results, as
  expected:
  * S5: validation Sharpe 0.640 → 0.618, train 0.954 → 0.929;
  * S1: validation Sharpe 0.639 → 0.636, train 1.159 → 1.140;
  * C1: validation Sharpe 0.614 → 0.608;
  * equal-weight: train 0.914 → 0.885.

  2023–2026 barely moved (coverage was already 97%). The earlier "nothing beats SPY" conclusion is
  unchanged.

## Limitations

* **Prices** are Yahoo or Tiingo dividend-adjusted proxies, not audited total returns. Delisted names
  are exited at their last close, with no deal or recovery value modelled. 5.6% of member-months still
  lack any price.
* **Fundamentals** are XBRL companyfacts only, from 2009 on, joined on 10-K filing date (the day before
  the signal).
  * Firms without gross profit, mostly financials, have no GP/A, so F1/F3 rank about 230–300 names
    (F2 and P1 about 400–490).
  * ROE and leverage are standard book measures; restatements count only once filed.
* **CIK identity.** For delisted/renamed names it comes from Wikipedia revision 1355685534 matched to
  SEC entity names, validated by 10-K filings in the membership span. This is an identity
  (look-ahead-free for returns) rule using the whole span, applied identically in both stages.
* **PEAD** uses a 3-day abnormal return around the 8-K Item 2.02 filing date. It is a free proxy
  without analyst consensus (SUE).
* **Window reuse.** The 2023–2026 window had already been used, and the quality/momentum ideas are
  well known. A pass would only have justified paper testing.
* **Scope.** No taxes; estimated costs. Paper research only — no forward ledger, `var/`, production
  strategy or configuration was changed.

## Reproduce (one-shot; reruns refuse while the committed artifacts exist)

```powershell
cd honest-test
python -B us_sec_data.py tiingo        # ~3 h on Tiingo's free tier (50 requests/hour); resumable
python -B us_sec_data.py cikmap --symbols-file .us-strategy-data-cache/universe_symbols.csv
python -B us_sec_data.py sec
python -B us_sec_research.py --stage prepare
python -B us_sec_research.py --stage dev
python -B us_sec_research.py --stage second-look
python -m pytest -q test_us_sec_research.py
```

`inputs/` holds the small frozen lists the data steps read:
* `universe_symbols.csv`: the 822 resolved symbols that were members since 2009-12.
* `tiingo_candidates_2010.csv`: the 136 Tiingo requests. Built before pre-registration by one-off
  scripts from Tiingo's public `supported_tickers.csv` and the point-in-time membership: Yahoo-missing
  symbols whose listed Tiingo dates overlap their membership with 1 year of history.
* `cik_candidates.csv`: its SHA-256 matches the manifest.
* The Wikipedia revision id.

Copy them into `.us-strategy-data-cache\` to re-run the acquisition steps.

Credentials come from the OS keyring (`trading_system/tiingo`, `trading_system/sec_contact`) via
`trading_system.secrets` (needs the `keyring` package), and are never written to caches or logs.
