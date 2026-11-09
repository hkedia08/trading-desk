# U.S. strategy research (9 November 2026): can a price-only strategy beat holding SPY?

**Answer: no.** Of the 3 pre-registered finalists, none beat SPY's total return on the
2023-01-03 – 2026-11-05 holdout. None matched SPY with materially lower drawdown, and none reached
DSR > 0.9. No other variant beat SPY either. **Recommendation: keep SPY buy-and-hold.** Do not
paper-trade a replacement from this study.

* Plan: [`PREREGISTRATION.md`](PREREGISTRATION.md), committed (`fcd258b`) before any run.
* Code: [`../us_strategy_research.py`](../us_strategy_research.py). Tests:
  [`../test_us_strategy_research.py`](../test_us_strategy_research.py).
* Charts (static HTML/SVG): [`charts.html`](charts.html).
* Data:
  * `results.csv`: every variant and window.
  * `summary.json`: success evaluation, ML diagnostics, provenance.
  * `dev_results.csv`, `finalists.json`, `dev_equity.csv.gz`: dev stage, committed in `9239e6f`
    before the holdout ran.
  * `daily_equity.csv.gz`, `ml_monthly_ic.csv`, `ml_ic_summary.csv`, `pit_coverage.csv`.

## How it was run (each stage exactly once)

1. **Dev stage**: every input series was cut at 2022-12-30 *before* any computation. All 14
   variants were run, and the 3 with the best **validation (2017–2022) excess Sharpe** were frozen
   as finalists:
   * **S5** 52-week high: 0.640
   * **S1** low volatility: 0.639
   * **C1** 70% SPY + 30% S5: 0.614

   SPY's validation Sharpe was 0.588. The C1 satellite (S5) and C2 sleeve (E1) were chosen by the
   same rule.
2. **Holdout stage**: full data, run once, with the frozen choices. It refuses to run if
   `results.csv` exists or if the pre-registration or dev equity changed. **Look-ahead check:** all
   16 accounts' pre-2023 daily equity matched the dev stage to a maximum relative difference of
   3.3e-16 over 4,531 sessions. Later data did not change any earlier decision.

Fills happen at the next open after a month-end close. Costs: 5 bp per side for ETFs and cash;
5–50 bp for stocks, depending on 20-day ADV. SPY is a dividend-adjusted (total-return proxy)
buy-and-hold. Sharpe, Sortino and DSR use excess returns over cash (BIL, spliced to ^IRX T-bills
before 2007). The DSR counts **92 trials** (78 prior + 14 new). The trial-Sharpe dispersion is
max(empirical, 0.0144); the empirical value was 0.0126 on the holdout. The SEC fundamentals
variants were **not run**, because no `TS_SEC_CONTACT` was configured and the user chose to skip
them. These are gross profitability/quality, momentum+quality and PEAD. They are not counted as
trials.

## Holdout results: 2023-01-03 – 2026-11-05 (net of costs)

| | Variant | Total return | CAGR | Sharpe | Sortino | Max DD | Calmar | Turnover/yr | IR vs SPY | DSR (92) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| | **SPY buy-and-hold (TR)** | **101.0%** | **20.0%** | **1.00** | **1.46** | **-18.8%** | **1.07** | 0.00 | -- | -- |
| ★ | S5 52-week high | 40.8% | 9.3% | 0.44 | 0.61 | -12.1% | 0.77 | 3.84 | -0.95 | 0.40 |
| ★ | S1 Low volatility | 30.5% | 7.2% | 0.29 | 0.41 | -9.9% | 0.73 | 0.52 | -0.82 | 0.29 |
| ★ | C1 70% SPY + 30% S5 | 81.4% | 16.8% | 0.90 | 1.30 | -16.8% | 1.00 | 1.18 | -0.96 | 0.74 |
| | E1 Vol-managed SPY (15%) | 86.3% | 17.6% | 0.95 | 1.36 | -16.0% | 1.10 | 0.84 | -0.74 | 0.77 |
| | E2 SMA-10 → cash | 52.2% | 11.6% | 0.60 | 0.84 | -10.0% | 1.16 | 2.09 | -0.87 | 0.52 |
| | E3 SMA-10 → IEF | 58.7% | 12.8% | 0.68 | 0.94 | -10.6% | 1.21 | 2.09 | -0.72 | 0.58 |
| | E4 Absolute momentum | 75.3% | 15.8% | 0.78 | 1.14 | -18.8% | 0.84 | 0.26 | -0.53 | 0.66 |
| | E5 Trend + vol target | 49.8% | 11.1% | 0.58 | 0.80 | -10.0% | 1.11 | 2.22 | -0.91 | 0.51 |
| | E6 60/40 SPY/IEF | 58.8% | 12.8% | 0.86 | 1.26 | -10.6% | 1.21 | 0.08 | -1.04 | 0.71 |
| | S2 Momentum 12-1 | 73.4% | 15.5% | 0.63 | 0.88 | -21.6% | 0.71 | 1.81 | -0.36 | 0.55 |
| | S3 Low-vol + momentum | 44.7% | 10.1% | 0.52 | 0.73 | -11.3% | 0.90 | 1.15 | -0.77 | 0.46 |
| | S4 Residual momentum | 79.0% | 16.4% | 0.78 | 1.10 | -17.1% | 0.96 | 2.47 | -0.34 | 0.65 |
| | M1 LightGBM ranker | 78.7% | 16.4% | 0.70 | 1.01 | -24.3% | 0.67 | 6.98 | -0.33 | 0.60 |
| | C2 50% SPY + 50% E1 | 93.5% | 18.8% | 0.98 | 1.41 | -17.4% | 1.08 | 0.42 | -0.74 | 0.79 |
| | Equal-weight PIT S&P 500 (diagnostic) | 65.7% | 14.1% | 0.70 | 1.02 | -17.8% | 0.79 | 0.39 | -0.66 | -- |

★ = pre-registered finalist. Success required (return > SPY **or** CAGR within 1 pp of SPY with max
DD ≤ 0.75 × SPY's) **and** DSR > 0.9. Every finalist failed every leg. Costs were small: holdout
cost drag was at most 0.8%/yr (M1). The shortfall is market-driven, not cost-driven. Turnover is
one-way (max of buys and sells per rebalance); two-sided turnover is in `results.csv`.

## Dev windows (already used for selection; not evidence of an edge)

| Variant | Train return / Sharpe / Max DD | Validation 2017–22 return / Sharpe / Max DD |
|---|---|---|
| SPY (ETF window 2005–16) | 134.6% / 0.40 / -55.2% | 90.0% / 0.59 / -33.7% |
| S5 52-week high (2010–16) | 143.6% / 0.95 / -16.0% | 91.3% / 0.64 / -32.4% |
| S1 Low volatility | 157.1% / 1.16 / -13.8% | 88.0% / 0.64 / -36.6% |
| C1 70/30 | 134.0% / 0.89 / -16.8% | 91.0% / 0.61 / -33.3% |
| E1 Vol-managed SPY (2005–16) | 141.1% / 0.52 / -35.2% | 66.6% / 0.60 / -25.3% |
| M1 LightGBM | 172.3% / 0.92 / -22.7% | 84.1% / 0.50 / -42.8% |

The stock train window (2010–2016) differs from the ETF train window (2005–2016), so stock train
rows are not comparable to SPY's train row. Full-period figures are in `results.csv`. Over
2005–2026, E1 returned 649% (max DD -35%) versus SPY's 795% (max DD -55%), and E6 returned 428%
(max DD -33%). These figures restate the known trade-off: less drawdown for less return.

## LightGBM ranker: no usable signal

* Purged (5-fold, 21-session embargo) CV on 2010–2016 train samples: mean IC **+0.0003** (fold ICs
  from -0.009 to +0.015).
* Walk-forward monthly Spearman IC:
  * train: -0.000 (t = -0.05)
  * validation: +0.019 (t = 1.69)
  * holdout: +0.003 (t = 0.24, 46 months)
* Holdout top-minus-bottom decile spread: +0.22%/month (t = 0.47).
* Holdout turnover was 7×/yr, versus 0.5–3.8× for the rule-based tilts.

Refits are every December on labels realized ≥ 21 sessions before the fit. For example, the first
fit (2009-12-31) used labels ending by 2009-12-01. Price/volume features are not enough to beat
cap-weighted SPY here.

## Why nothing won (interpretation, not a new test)

* 2023–2026 was dominated by mega-cap, cap-weighted leadership. The equal-weight point-in-time
  S&P 500 returned 65.7% versus SPY's 101.0%. Any equal-weighted stock tilt starts ~35 pp behind
  before its factor does anything. The defensive tilts (low-vol, 52-week high) lagged most.
* Risk-managed SPY variants delivered what the literature predicts. They had shallower drawdowns
  (E2/E3/E5/E6 about -10% vs -18.8%) but much lower return. Only E1/C2 kept Sharpe near SPY's;
  none matched its return.
* With 92 trials, even SPY-like Sharpe (~1.0) over 3.8 years cannot clear DSR 0.9. A 3.8-year
  holdout simply cannot prove a small edge.

## Limitations (read before citing any number)

* **Survivorship in the stock family.** Yahoo has no history for 270 of 938 point-in-time S&P 500
  tickers, mostly acquired or delisted members. Essentially every stock with data is still trading
  today (the one early-ending history, PSKY, never had the 253 sessions needed to be eligible).
  Monthly coverage of point-in-time members:
  * train 73.5% (min 67.3%)
  * validation 88.5%
  * holdout 97.0%

  Pre-2023 stock-family results are therefore biased toward survivors (flattering). The holdout is
  close to clean. Because no held stock's history ends, the pre-registered delisting exit never
  fired (0 events). A reviewer-flagged edge case — a delisting exactly on a signal date would be
  exited one month late — was therefore also inert.
* Yahoo dividend-adjusted closes are a total-return **proxy**, not audited total returns. Opens are
  adjusted by the same factor.
* Membership comes from the community-maintained fja05680/sp500 file, which ends 2026-08-18; later
  dates reuse the last membership.
* Strong ticker renames use today's "Date added" (identity mapping, identical in both stages).
  Weak renames are judged only on data up to 2022-12-30.
* **The holdout is not pristine** (this corrects the pre-registration, which said "for momentum"
  only; that file is hash-locked and left unchanged). Earlier repo research had already inspected
  2022-12/2023 – 2026-11 for:
  * SPY trend/SMA regimes and 252-session absolute momentum (`us-market-experiment`; all lagged
    buy-and-hold);
  * 15% vol targeting, a SPY 200-SMA overlay and ETF dual momentum with BIL;
  * equal-weight stocks vs SPY (+10% vs +79%).

  The ideas behind E1–E5 and the equal-weight gap that hurt every S-family tilt were therefore
  already known before this study was designed. Only the low-vol, 52-week-high, residual-momentum,
  LightGBM and core/satellite designs are new on this window. Finalist selection was rule-based on
  2017–2022 data and is unaffected, but the "Why nothing won" section is partly a known prior, not a
  fresh finding.
* No taxes. Costs are fractional-share estimates, not measured fills.
* Paper research only. No forward ledger, `var/`, frozen or production strategy, or configuration
  was changed.

## Reproduce

```powershell
pip install -e ".[research]"     # adds lightgbm
cd honest-test
python -B us_strategy_research.py --stage dev       # refuses: finalists.json already exists
python -B us_strategy_research.py --stage holdout   # refuses: results.csv already exists
python -m pytest -q test_us_strategy_research.py
```

Both stages are one-shot by design. Re-running requires deleting the committed artifacts, which
would make it a new, separately counted study. Downloads are cached in the gitignored
`.us-market-scan-cache\` and `.us-strategy-data-cache\` directories.
