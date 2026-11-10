# U.S. SEC-fundamentals research — pre-registration addendum (10 November 2026, before any run)

This addendum extends `../us-strategy-research/PREREGISTRATION.md` (the 9 November study). The variants
that study skipped are now possible: SEC EDGAR access (`sec_contact`) and a Tiingo key are configured
in the OS keyring. Everything below is fixed before any strategy is evaluated and is not tuned
afterwards. Each variant runs once. Paper research only: no forward ledger, `var/`, frozen or
production strategy, or production configuration is touched.

**The 2023-01-03 – 2026-11-05 window is already spent.** The 9 November study evaluated it once, and
earlier repo research inspected it too. Selection therefore uses train/validation only (pre-2023).
2023–2026 is reported as a **second out-of-sample look, not a pristine holdout**: it was already seen
for SPY, momentum, low-vol, 52-week-high, trend and equal-weight designs.

## Data acquired before this file (no strategy evaluated)

Done to establish feasibility; recorded here so the design does not depend on it silently:

* Yahoo lacks any history for 270 point-in-time S&P 500 tickers (2006–2026). Since 2009-12, they are
  191 symbols and 13,880 of 101,918 member-months (13.6%).
* Tiingo's public `supported_tickers.csv` lists 183 of the 270. Of the 191 since 2009-12, 136 have
  listed dates overlapping their membership (with 1 year of history). Only those 136 are requested
  (one request per symbol, 2005-01-01 – 2026-11-05).
* SEC's current `company_tickers.json` maps 619 of the 822 symbols that were members since 2009-12
  (85.6% of member-months). Delisted, acquired and renamed companies are missing.
* Candidate CIKs for the rest come from two sources, using a dated revision (revid 1355685534,
  2026-05-23) of Wikipedia's "List of S&P 500 companies" (the change table was later removed):
  1. the CIK column of that revision's member table;
  2. its removed-security names, matched to SEC's `cik-lookup-data.txt`, exactly after normalization
     (tier 2) or by word prefix (tier 3, at most 25 candidates).

  792 of 822 symbols have at least one candidate (1,715 unique CIKs). SEC companyfacts (only the
  needed tags) are fetched for all of them.

## Universe, prices and coverage rules

* **Universe**: point-in-time S&P 500 members, with renames resolved exactly as in
  `us_strategy_research.py` (weak renames judged on data ≤ 2022-12-30).
* **Prices**: Yahoo dividend-adjusted proxy as before. **A Tiingo series is used only for a symbol
  Yahoo lacks entirely**, and only if it has a close on ≥ 90% of that symbol's member month-ends since
  2009-12-31. Otherwise it is rejected as a likely reused ticker or partial series. Tiingo columns:
  split-adjusted OHLCV, `adjClose` as the total-return proxy, opens adjusted by `adjClose/close`.
* **Coverage report**: per month and per window, member coverage before and after Tiingo
  (member-months with a price at the signal close), and fundamentals coverage.
* **Delisting**: same causal rule as before. A held stock with no close at the signal close (but an
  earlier one) is sold at its last close at the next rebalance open (cash-merger approximation, no
  haircut). Exit events are reported. Known edge case, kept for comparability: a history ending
  exactly on a signal date is exited one month later.

## Fundamentals (point-in-time by filing date)

* `trading_system.data.sec_edgar` functions, with `as_of` = **the day before the signal date**. Only
  10-K-family facts with a filing date strictly before the signal day are used (acceptance can be
  after the close). A fact older than 550 days after its fiscal year-end is stale.
* **CIK selection per symbol (identity rule, applied identically in both stages).**
  1. A candidate is *valid* if its companyfacts contain ≥ 1 annual (10-K family) `Assets` fact filed
     between 400 days before the symbol's first member month-end (since 2009-12-31) and its last one.
  2. Take the lowest tier containing a valid candidate (1 current ticker / member table; 2 exact name;
     3 prefix).
  3. Within that tier, choose the candidate with strictly the most distinct annual `Assets` filing dates
     in that span. A tie means unmapped.

  Unmapped symbols have no fundamentals, are excluded from F-/P-family rankings, and are counted.
* **Factors**:
  * GP/A = gross profit / total assets, same fiscal year (Novy-Marx 2013). Firms without gross profit
    or revenue and cost of revenue, mostly financials, have none.
  * ROE = net income / average book equity.
  * Book leverage = 1 − book equity / assets, same fiscal year-end (±7 days).
* **PEAD event**: every 8-K or 8-K/A listing Item 2.02 (results of operations) in SEC submissions,
  with filing date *d*. EAR = (close(*d*+1) / close(*d*−1)) − (SPY close(*d*+1) / SPY close(*d*−1)).
  Sessions are counted on the trading calendar; *d* is mapped to the first session on/after it. The
  closes are dividend-adjusted. The 3-session window covers pre-market and after-close releases
  without needing acceptance timestamps. An event is usable at a signal only if close(*d*+1) is on or
  before the signal close **and** within the last 63 sessions (Chan–Jegadeesh–Lakonishok 1996;
  Brandt et al. 2008).

## Variants

Shared F/P rules: rank eligible members (complete 253-session history, no >+50%/<−60% jump in 253
sessions, close at signal) **with a valid score**.
* Holdings: hold k = min(100, round(0.2 × n)) names, equal weight 1/k, fully invested (n = valid names).
* Buffer: incumbents ranked within min(150, round(0.3 × n)) are kept.
* Fills at the next open; same cost schedule.
* Start: all F/P/C3/C4 accounts begin at the first monthly rebalance after the first month-end at
  which F1, F2, F3 and P1 **each** have ≥ 200 valid names. This is a data-availability rule (XBRL
  phase-in 2009–2011), not a return-based one.

New strategies (6 trials):

* **F1 Gross profitability**: highest GP/A.
* **F2 Quality composite**: mean percentile rank of GP/A, ROE and low book leverage, needing ≥ 2 of 3.
* **F3 Momentum + quality**: mean percentile rank of 12-1 momentum and GP/A, needing both.
* **P1 PEAD**: highest EAR among members with a usable event.
* **C3 Core 70/30**: 70% SPY + 30% × weights of the best of F1/F2/F3/P1 (validation excess Sharpe).
* **C4 Core 50/50**: 50% SPY + 50% × weights of the same best satellite.

Sensitivity re-runs with the Tiingo-improved universe (3 trials, rules unchanged from 9 November):

* **S1t** Low volatility (top 100, buffer 150).
* **S5t** 52-week high (top 100, buffer 150).
* **C1t** 70% SPY + 30% S5t (satellite fixed to S5 as on 9 November, not re-selected).

Diagnostic (not a trial): equal-weight eligible members with Tiingo fill (`EW_PITt`).

**DSR trial count: 92 prior + 9 new = 101.** Trial-Sharpe dispersion is max(empirical stdev of the
9 new trials' daily excess Sharpes in the window, 0.0144). Not counted: the 9 November finalists
re-used only as references.

## Stages

1. **Dev**: every price, fact and event is truncated at 2022-12-30 *before* computation; facts and
   events filed after that date are dropped. Windows:
   * train = account start – 2016-12-30;
   * validation = 2017-01-03 – 2022-12-30.

   **Finalists** = the top 3 of F1, F2, F3, P1, C3, C4 by validation excess Sharpe (over cash). The C3/C4
   satellite is chosen here. Writes `finalists.json`.
2. **Second look** (once; refuses if results exist or the plan/dev artifacts changed): full data.
   * Pre-2023 equity of every account must match the dev stage (≤ 1e-9), otherwise abort before
     writing results.
   * Reports train, validation, 2023-01-03 – 2026-11-05 ("second look") and full windows.

## Metrics and success criterion (unchanged)

Metrics: total return, CAGR, excess Sharpe and Sortino, max DD, Calmar, one-way turnover, cost drag,
IR vs SPY TR, DSR (101 trials); fundamentals/PEAD coverage; PEAD and factor diagnostics.

**Success**, for a finalist, net of costs, on 2023-01-03 – 2026-11-05 — two conditions:

1. Either:
   * total return > SPY TR; **or**
   * CAGR ≥ SPY CAGR − 1 pp **and** max DD ≥ 0.75 × SPY's max DD (at least 25% shallower).
2. **and** DSR > 0.9.

Because this window is a second look, even a pass is weaker evidence. It would justify a forward
**paper** test only, never real money. The same test is reported for S1t/S5t/C1t as a sensitivity.
If nothing passes, the recommendation stays: keep SPY.
