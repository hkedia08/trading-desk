# U.S. strategy research — pre-registration (9 November 2026, written before any result)

Goal: find out, honestly, whether any evidence-based, price-only U.S. strategy beats holding SPY
(total return) or matches it with materially lower drawdown. "SPY cannot be beaten here" is an
acceptable conclusion. Everything below is fixed **before** the first run and is not tuned afterwards.
Paper research only: no forward ledger (`india-forward`, `us-forward`), `var/`, frozen or production
strategy, or production config is touched.

## Scope decision recorded before running

SEC EDGAR fundamentals need `TS_SEC_CONTACT`, which is unset. The coordinator (user decision) said to
skip SEC data. Therefore **gross profitability (Novy-Marx), quality, momentum+quality, and
post-earnings-announcement drift are NOT RUN** and are **not counted** as DSR trials. Everything below
uses prices/volume only.

## Data

* Prices: Yahoo chart API daily OHLCV with dividend-adjusted close (`AdjustedClose`; open adjusted by
  the same factor) via the existing `momentum_improvements.fetch_history/decode_history` (validated,
  cached, split-discontinuity checks). Frozen cutoff **2026-11-05** (same as earlier research).
  ETFs from 2003-01-01; stocks from 2006-01-01.
* Cash: `CASH` = BIL total-return proxy from its first Yahoo session; before that a synthetic T-bill
  account accruing the prior close of `^IRX` (13-week T-bill yield) on an actual/360 basis minus 0.1354%/yr
  (BIL's expense ratio). The same series is the risk-free rate for Sharpe/Sortino/DSR.
* Universe: point-in-time S&P 500 membership (vendored fja05680/sp500 snapshot, ends 2026-08-18; later
  dates carry the last membership), ticker renames resolved exactly as in `survivorship_bias.py`
  (strong inferred renames applied; weak ones only when the old ticker has no Yahoo history).
  Members without Yahoo history cannot be held; monthly coverage is reported as residual bias.
* Delisted handling: when a held stock's Yahoo history ends before the cutoff, it is marked at its last
  close and sold at that last close at the next rebalance open (cash-merger approximation; no haircut).
  The number and weight of such events are reported.
* Data-quality filters for stocks (as in earlier research): complete 253-session close history, and no
  raw >+50% / <-60% one-day close jump in the trailing 253 sessions.

## Execution and costs

* Signal at each month's last completed close; fills at the **next session open**; long-only, no
  leverage; target weights reset monthly (no daily rebalancing). Shared accounting:
  `momentum_improvements.simulate` / `momentum_portfolio._execute_weights`.
* Costs per side: ETFs and `CASH` 5 bp; stocks by 20-session ADV at the signal close
  (5 bp >= $100M, 10 bp >= $25M, 25 bp >= $5M, else 50 bp). No taxes.
* Benchmark: SPY total-return proxy buy-and-hold (5 bp entry). Diagnostic (not a trial): monthly
  equal-weight of all eligible point-in-time S&P 500 members with data (same filters/costs).

## Chronological split

| Window | ETF family | Stock / ML family |
|---|---|---|
| Train | 2005-01-03 – 2016-12-30 | 2010-01-04 – 2016-12-30 |
| Validation | 2017-01-03 – 2022-12-30 | 2017-01-03 – 2022-12-30 |
| **Final holdout** | **2023-01-03 – 2026-11-05** | **2023-01-03 – 2026-11-05** |

Each variant is one continuous causal account; window metrics are computed on its daily returns within
the window. The **dev stage** truncates every input series at 2022-12-30 *before* any computation and
writes `finalists.json`. The **holdout stage** runs once, refuses to run without `finalists.json` or if
holdout results already exist, and verifies that pre-2023 equity is identical to the dev stage (a direct
look-ahead check). Disclosed prior knowledge: 2023–2026 was a strong bull market, and earlier momentum
experiments in this repo already inspected 2022-12–2026-11, so the holdout is not pristine for momentum.

## Variants (14 new trials; each run once)

ETF family (SPY / IEF / CASH, total-return proxy):

* **E1 Vol-managed SPY** (Moreira–Muir, unlevered): SPY weight = min(1, 15% / annualized stdev of the
  last 21 daily SPY returns); remainder CASH.
* **E2 SMA-10 trend → cash** (Faber): 100% SPY if month-end SPY close > mean of last 10 month-end closes,
  else 100% CASH.
* **E3 SMA-10 trend → IEF**: as E2 but the off-asset is IEF.
* **E4 Absolute momentum** (Antonacci): SPY if SPY 12-month total return (252 sessions) > CASH 12-month
  return, else IEF.
* **E5 Trend + vol target**: E2's signal; when on, SPY weight = E1's weight; remainder CASH.
* **E6 60/40**: 60% SPY / 40% IEF, monthly reset.

Stock family (point-in-time S&P 500 members passing data filters; equal weight; hold 100 names; at each
rebalance keep incumbents still ranked within the top 150, then fill from the best ranks):

* **S1 Low volatility**: lowest 252-session daily-return volatility.
* **S2 Momentum 12-1**: close(t-21)/close(t-252) - 1, highest.
* **S3 Low-vol + momentum composite**: mean of cross-sectional percentile ranks of -vol252 and 12-1
  momentum, highest.
* **S4 Residual momentum** (Blitz–Huij–Martens): regress the last 36 monthly (21-session) returns on SPY's;
  score = sum of residuals over months t-12..t-2 divided by residual stdev over the same 11 months;
  requires 757 sessions of history.
* **S5 52-week high** (George–Hwang): close / max close of last 252 sessions, highest.

ML family:

* **M1 LightGBM cross-sectional ranker**. Samples: each month-end signal date x eligible member. Features
  (each converted to a cross-sectional percentile rank per date): 1-, 3-, 6-month returns, 12-1 momentum,
  21/63/252-session volatility, 252-session beta to SPY, close/52-week high, max daily return over 21
  sessions, log 63-session ADV, 63-session Amihud illiquidity. Label: cross-sectional percentile rank of
  the open-to-open total return from the next open to the following month's rebalance open. Fixed
  hyper-parameters (no tuning): `LGBMRegressor(n_estimators=300, learning_rate=0.03, num_leaves=15,
  min_child_samples=500, subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
  random_state=7, deterministic=True, n_jobs=4)`. Walk-forward: refit every December signal date on all
  earlier samples whose label window ended at least 21 sessions before that date (purge + 21-session
  embargo); expanding window; first fit at the 2009-12 signal. Portfolio: top 50 predictions, keep
  incumbents within the top 100, equal weight. Diagnostics: 5-fold **purged and embargoed** k-fold CV
  (López de Prado; contiguous folds, training samples whose label interval overlaps the test interval are
  purged, plus a 21-session embargo after it) on train-period samples only, reporting IC; walk-forward
  monthly Spearman IC, IC t-stat and decile (D10-D1) label spreads per window.

Combinations (satellite selected by **validation** excess Sharpe in the dev stage, before the holdout):

* **C1 Core/satellite**: 70% SPY + 30% x weights of the best of S1–S5, M1; monthly reset.
* **C2 SPY + risk-managed sleeve**: 50% SPY + 50% x weights of the best of E1–E6; monthly reset.

## Metrics (per window)

Total return, CAGR, Sharpe and Sortino on daily returns in excess of CASH (annualized sqrt(252)),
max drawdown within the window, Calmar (CAGR/|max DD|), annualized one-way turnover, estimated costs,
information ratio vs SPY (annualized mean/stdev of daily active return), and Deflated Sharpe Ratio
(Bailey–López de Prado, existing `deflated_sharpe_ratio`) on excess returns with
**trials = 78 prior + 14 new = 92** and trial-Sharpe dispersion = max(empirical stdev of the 14
variants' daily excess Sharpes in that window, 0.0144 from the earlier study). ML adds IC statistics.

## Finalists and success criterion

* **Finalists** (fixed in the dev stage): the 3 variants with the highest **validation** excess Sharpe.
  Only finalists can satisfy the success criterion; all 14 are still reported on the holdout for
  transparency.
* **Success** (holdout, net of costs), for a finalist:
  (a) holdout total return > SPY total return, **or**
  (b) holdout CAGR >= SPY CAGR - 1.0 percentage point **and** holdout max drawdown no worse than
  0.75 x SPY's holdout max drawdown (at least 25% shallower);
  **and** holdout DSR > 0.9.
* Recommendation rule: if a finalist succeeds, recommend a forward **paper** test of it (not real money);
  otherwise recommend keeping SPY buy-and-hold.
