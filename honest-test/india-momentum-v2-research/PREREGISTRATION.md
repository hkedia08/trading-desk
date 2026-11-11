# India momentum v2 research round — pre-registration

Written **11 November 2026, before any variant or baseline performance on the new data was computed**,
and committed to Git before the evaluation run (the commit hash is the proof of ordering). Only the data
download and a data-quality audit (`india_momentum_v2.py --audit`: calendar, exclusions, corporate-action
coverage, residual jumps, cash/benchmark series checks — no returns of any portfolio) were run before this
file was committed. Research only: the production strategy (`trading_system/strategies`), its parameters,
risk limits, `var\` state and the `honest-test` forward ledgers are not changed. If a variant passes, the
output is a written recommendation; the user decides about production.

Researcher: an AI coding assistant (Claude Opus 5.5). Independent review after the results: a GPT-6.1 Sol sub-agent.

## 1. Questions

The user's assessment of the frozen India momentum strategy (`IndiaMomentumStrategy`, research account
`stock_momentum`: top-200 liquidity, price >= INR 50, 63-session vol <= 80%, +50%/-60% jump filters, 12-1
momentum `adj[t-21]/adj[t-252]-1`, top 30 equal weight, buffer rank 60, month-end signal, next-open fill):

1. It has no protection against momentum crashes (2008, 2020-style reversals).
2. Monthly turnover makes most gains short-term capital gains; earlier backtests ignored tax.
3. It is very close to the cheap Nifty200 Momentum 30 index and was never properly compared with it.

Hypotheses (directional, stated before running):

* **H1 (crash filter).** Moving to cash when the Nifty 50 is below its 200-session SMA (V1) reduces the
  maximum drawdown and crash-window losses versus V0, at a modest cost in CAGR.
* **H2 (volatility targeting).** Scaling exposure to a fixed volatility target (V2) reduces drawdowns and
  improves risk-adjusted returns, as documented for momentum by Barroso & Santa-Clara (2015) and Moreira &
  Muir (2017); the effect is expected to be weaker for a long-only portfolio.
* **H3 (inverse-vol weights).** Inverse-volatility weights (V3) lower volatility with little return loss.
* **H4 (tax).** After Indian capital-gains tax, V0's advantage over buy-and-hold benchmarks shrinks
  materially because most realized gains are short term.
* **H5 (index).** V0 does not clearly beat a Nifty200 Momentum 30 index fund after costs and tax.

"Nothing passes; keep V0 or prefer the index fund" is an acceptable conclusion.

## 2. What has already been seen (plain disclosure)

* **True holdout — window A, fills 2006-04-03 through 2022-11-30.** No stock-momentum portfolio has been
  evaluated on this period in this repository. Earlier India stock-momentum runs (`india-momentum`,
  `survivorship-bias`, `india-forward`) all start on or after 2022-12-01; data before that was only used
  as indicator warm-up. Contamination that remains: (a) `walkforward-experiment` evaluated index-level
  200-day SMA regime rules on 25 Nifty indexes for 2010–2022 (an ingredient of V1); (b) the researcher's
  general knowledge of Indian market history (2008, 2020, the 2018 mid-cap fall) and of the momentum
  literature shaped the hypotheses; (c) the variants are textbook designs, not mined from this data.
  There is no separate validation window because nothing is tuned: every parameter is fixed here.
* **Already-seen second look — window B, fills 2022-12-01 through 2026-11-05.** This period has been
  examined at least three times (Yahoo backtest, point-in-time survivorship study, forward-test design).
  Results there are reported but carry little independent evidence.
* **Window C (Momentum 30 comparison)** starts at the first monthly fill after the first NAV of the UTI
  Nifty200 Momentum 30 Index Fund (Direct, growth; March 2021) and ends 2026-11-05. Roughly 1.7 of its
  ~5.6 years lie in the holdout; the rest is the already-seen period. There is **no free source for the
  Momentum 30 index before its 2020 launch** (the official back-history / TRI on niftyindices.com now
  requires a login), so a long-history comparison with Momentum 30 cannot be made. Disclosed, not filled in.
* **F** = A + B as one continuous account (descriptive only; crash windows are measured on F).

## 3. Trial count for the Deflated Sharpe Ratio

Prior documented specifications: **101** (honest-test/README.md: 74 through the first India momentum study,
+4 survivorship, +14 U.S. strategy research, +9 U.S. SEC addendum). New: **V0, V1, V2, V3, V4 = 5**
(V0 is counted again because it is evaluated on a new sample). **Total = 106.** Pre-tax/after-tax and
windows A/B/C/F are evaluations of the same five designs, not extra trials. Trial-Sharpe dispersion for the
DSR = max(empirical standard deviation of the five variants' daily excess Sharpe ratios in the window,
0.0144 daily from the survivorship study). The DSR is approximate: the 106 trials are correlated and any
search before this repository existed is unknown.

## 4. Data (all free, official where possible)

* **Stocks — point-in-time, including later-delisted names.** Every official NSE cash-market bhavcopy
  (legacy `cmDDMONYYYYbhav.csv.zip`, UDiFF from 2024) from 2005-01-01 to 2026-11-05. For 2020+ the
  repository's verified NSE holiday calendar is used; for 2005–2019 there is no verified holiday list in
  the repository, so **every calendar day (weekends included) was probed** and a day is a session iff NSE
  published a bhavcopy whose embedded date equals the request (404s / wrong-date files are recorded).
  Company shares only: series EQ/BE; ETFs and fund units are excluded (any non-`INE` ISIN ever seen for
  the symbol, or — for names that left before ISINs appear in the files — an ETF/fund-style symbol
  pattern; the excluded list is saved). Renames are merged with NSE `symbolchange.csv`; delistings are
  annotated with NSE `delisted.xlsx`. Held names that stop trading stay at their last close (no payout
  modelled), exactly as in `survivorship_bias.py`.
* **Corporate actions.** BSE corporate actions 2005–2026 mapped to NSE by ISIN (BSE scrip master), then
  by identical symbol; splits/bonuses applied only when the ex-date price confirms the ratio; cash
  dividends applied as total-return factors (existing `nse_archive.adjustment_factors`). BSE coverage is
  thin before 2007 (see audit). Residual unexplained jumps are handled by the frozen rule's jump filter
  and the rule in §4a.
* **Cash sleeve ("LIQUIDBEES").** Nippon India Liquid Fund – Regular Plan – Growth NAV (AMFI via
  api.mfapi.in; same AMC as LIQUIDBEES; history from 2006-04-02), with one face-value rebase (x100 on
  2012-08-05) removed. Traded with the LIQUIDBEES cost model (no STT, 10 bp spread, DP charge). This is a
  proxy: LIQUIDBEES distributes its return as daily dividend units and has a lower expense ratio.
* **Nifty 50 / NIFTYBEES.** NIFTYBEES official bhavcopy open/close (investable Nifty 50 ETF since 2002),
  total-return proxy with BSE dividends. Used as the Nifty 50 benchmark and — split-adjusted, price only —
  as the Nifty 50 series for the V1 regime signal (official index snapshots exist only from ~2013 and
  Yahoo `^NSEI` only from 2007-09). Cross-check: month-end regime agreement with Yahoo `^NSEI` is reported.
* **Nifty200 Momentum 30.** (i) Investable: UTI Nifty200 Momentum 30 Index Fund – Direct – Growth NAV
  (AMFI scheme 148703; after its expense ratio and tracking error). (ii) Reference only (zero cost):
  official NSE daily index snapshots from launch (price) and a **labelled estimate** of the TRI from the
  published dividend yield (`nifty_indices.estimate_total_return_index`). The official TRI endpoint was
  tried and refused (login page).
* Frozen cutoff 2026-11-05 (same as all earlier India research). Accounts start with INR 10 lakh.

### 4a. Data rules fixed after the data audit (before any performance)

From `data_audit.json` (no portfolio returns were computed to produce it):

* **Calendar.** 5,420 sessions, 2005-01-03 .. 2026-11-05, including 27 weekend special sessions found by
  probing. One verified-calendar session (2020-07-13) has a malformed `TIMESTAMP` (`13-Jul-20`); the cached
  copy rewrites only that field to `13-JUL-2020` (original SHA-256 recorded); prices are untouched.
* **Universe.** 3,688 securities seen; 35 non-company symbols excluded (ETFs/fund units; list in
  `audit_excluded_non_company.csv`); 1,007 symbols ever enter a monthly top-200 candidate set — the panel
  is restricted to this exact superset (the frozen rule can never select anything else).
* **Corporate actions.** BSE: 36,930 rows, 13,457 mapped to these symbols, 13,335 adjustments applied
  (splits/bonuses and dividends). BSE split/bonus coverage is very thin before 2007 and pre-2011
  bhavcopies carry no ISIN, so many early splits/bonuses (e.g. ITC 2005, Infosys 2006) are unrecorded.
  Two pre-registered repair rules, applied identically to all variants and benchmarks:
  1. **Opening-gap inference** (`infer_splits`): if prev close / ex-date open >= 1.45 and the nearest
     standard split/bonus ratio (1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 60, 100) is
     within 3% (ratio 1.5) or 12% (larger ratios), and BSE has no applied split/bonus within 5 sessions,
     the event is adjusted as a split with that standard ratio. 304 events (272 before 2020). Validation
     against Yahoo split events: 149 confirmed, 90 symbols have no Yahoo history (delisted), 65 have no
     nearby Yahoo event — mostly **demergers** after 2015 (Siemens 2025, Raymond 2025, ABFRL 2025, Tata
     Chemicals 2020, Arvind 2018, Vedanta 2026, ...) where a value-preserving adjustment approximates
     receiving the demerged shares, and pre-2008 splits Yahoo lacks. No inferred event was identified as a
     genuine crash. Demergers whose gap does not match a standard ratio are **not** modelled (the holder's
     loss is overstated by the demerged value).
  2. **Yahoo confirmation of residual jumps** (`yahoo_residual_splits`): a remaining close-to-close jump
     > +50% / < -45% is adjusted when Yahoo reports a split/bonus for the symbol within 5 days whose
     ratio matches the observed ratio within 15% (1 event). 32 unexplained jumps remain; they are handled
     only by the frozen jump filter (and count as real if held).
* **NIFTYBEES.** 1:10 unit split on 2019-12-19 detected by rule 1. BSE records no distributions; its
  price outpaced the Nifty 50 price index (Yahoo `^NSEI`) by 0.68%/yr over 2007-09 .. 2026-11, consistent
  with dividends retained in NAV net of expenses — its adjusted price is used as the total-return series.
  **Its opening prints are unreliable** (200 days with |open / prev close - 1| > 5%, impossible for an
  index ETF), so benchmark NIFTYBEES purchases fill at the session's official VWAP (traded value / volume;
  median |VWAP/close - 1| = 0.24%). Stock fills keep the frozen next-open convention. Two special
  sessions (2010-05-16, 2012-11-11) have no NIFTYBEES trade: the regime rule uses the last close within 5
  sessions (abort if none).
* **Regime cross-check.** Month-end NIFTYBEES-vs-SMA200 state agrees with Yahoo `^NSEI` in 96.8% of 221
  months (2008-2026).
* **Cash.** Liquid-fund NAV max staleness 3 calendar days after the first fill.
* **Momentum 30.** Fund NAVs 2021-03-12 .. 2026-11-09 (window C therefore starts at the first monthly fill
  after 2021-03-12, i.e. 2021-04-01); official index snapshots 2020-08-25 .. 2026-11-05 (3 days missing
  because NSE served files for another date); the official TRI request was refused (login page).

## 5. Variants (fixed; each run once)

Common to all: the frozen V0 selection is computed once per month-end on one continuous signal history
starting with the first fill on/after 2006-04-03 (first date with cash data); every window's account
starts in cash and buys the then-current target at its first fill. The price >= INR 50 filter uses the
**as-traded** close and liquidity uses as-traded close x volume (63-session mean), i.e. what the
production rule sees on that day; momentum and volatility use the total-return-adjusted close; the jump
filter uses split-adjusted and total-return closes (as frozen). Signals at the month's last session close;
fills at the next session's open; long-only, cash-funded, fractional units.

* **V0 baseline** — buffered top 30 by 12-1 momentum (buffer rank 60), 1/30 each. Unfilled slots stay in
  uninvested cash (zero return), as in the frozen research simulator.
* **V1 crash/regime filter** — at the signal close, if NIFTYBEES (split-adjusted close; Nifty 50 proxy)
  is below its 200-session simple moving average, hold 100% cash sleeve; otherwise hold V0's target.
  The V0 buffer state is unaffected by V1's choice. A missing NIFTYBEES close on a signal date aborts the run.
* **V2 volatility target** — exposure `e = min(1, 20% / sigma)`, where sigma = annualized standard
  deviation (ddof 1, x sqrt 252) of the **V0 pre-tax full-period account's** daily returns over the
  trailing 126 sessions ending at the signal close (at least 63 observations, else e = 1). Hold V0's names
  at `e/30` each and `1 - e` in the cash sleeve. 20% is fixed a priori as roughly the Nifty 50's long-run
  annual volatility ("market-like risk"); it was not chosen from any backtest.
* **V3 inverse-volatility weights** — V0's names, weights proportional to 1 / (63-session volatility at
  the signal close), scaled to V0's gross weight (n/30 for n names).
* **V4 combination (pre-declared)** — V1's regime filter; when risk-on, V2's volatility-scaled V0
  portfolio. (Chosen because H1 and H2 target crashes through different mechanisms: a slow trend signal
  and a fast volatility signal.)

Benchmarks (not trials): NIFTYBEES buy-and-hold (one purchase, ETF costs); UTI Nifty200 Momentum 30
index fund buy-and-hold (NAV purchase, no load); Momentum 30 official price index and estimated TRI as
zero-cost references.

## 6. Costs (unchanged from the frozen research, `india_momentum.trade_cost` / `execute`)

Current rates applied throughout: STT 0.1% per side on stocks (0.001% sell on equity ETFs, none on the
cash sleeve); stamp 0.015% on buys; NSE 0.00307%; SEBI INR 10/crore; IPFT; 18% GST; DP INR 13 (+GST) per
sold symbol (LIQUIDBEES INR 9.50); zero brokerage; slippage 5/10/25/50 bp per side by prior 20-session
traded value >= INR 100/25/5 crore/below (ETFs 10 bp). Historical tariffs differed; this is a disclosed
sensitivity, not a contract-note reconstruction.

## 7. Tax model (current law applied to all years — the question is what an investor faces now)

* Listed equity and equity ETFs (STT paid): **short-term (held <= 12 months) 20%**; **long-term (held >
  12 months) 12.5% on gains above INR 1.25 lakh per financial year** (April–March); **+4% health &
  education cess**. No surcharge (assumes taxable income below the surcharge threshold), no basic-exemption
  adjustment, no 87A rebate, no grandfathering, no historical rates (STCG was 10%/15%, LTCG exempt before
  FY2018-19).
* FIFO lots. Cost of acquisition / sale consideration include transaction costs **except STT**
  (not deductible). Same-year set-off: short-term losses against short- or long-term gains, long-term
  losses only against long-term gains; unabsorbed losses carried forward 8 financial years (return filed
  on time assumed). The LTCG exemption applies after set-offs and assumes this account is the investor's
  only equity gain (it matters more for a INR 10 lakh account than for a large one).
* Cash sleeve (liquid fund / LIQUIDBEES) realized gains: 30% slab + cess, no set-off (conservative).
* Dividends: the total-return proxy assumes gross reinvestment for **all** accounts (dividend income tax at
  slab rates is not modelled; it slightly flatters the higher-yield benchmarks). Total-return-proxy gains
  are taxed as capital gains.
* **Timing:** tax for a financial year is withdrawn from the account at the first rebalance fill after
  31 March (before trading), so tax drag compounds. **After-tax terminal value** = equity at the window end
  minus estimated exit costs minus tax on liquidating everything at the last close (including that year's
  realized gains and carried losses). Benchmarks are taxed the same way (buy-and-hold: long-term gain at
  exit). Pre-tax figures have no exit costs (as in earlier research). After-tax drawdowns are measured on
  the after-tax account (tax withdrawals included).

## 8. Metrics (per window; pre-tax and after-tax)

CAGR (calendar-time basis), annualized volatility, Sharpe on daily returns in excess of the cash sleeve,
max drawdown, Calmar (CAGR / |max DD|), worst rolling 12-month (252-session) return, turnover per year,
estimated costs, taxes paid and exit tax, cost-weighted average holding period of realized lots, average
exposure, and DSR (pre-tax excess daily returns, 106 trials, dispersion as in §3). Crash windows (fixed
calendar dates, return and peak-to-trough drawdown inside the window, on the F accounts): 2008 GFC
(2008-01-01..2009-03-31), 2009 momentum-crash rebound (2009-03-01..06-30), 2010-11 slide
(2010-11-01..2011-12-31), 2013 taper tantrum (05-01..09-30), 2015-16 correction (2015-03-01..2016-02-29),
2018-19 mid/small-cap fall (2018-01-01..2019-08-31), 2020 COVID crash (2020-01-01..03-31), 2020 recovery /
momentum reversal (2020-04-01..06-30), 2022 rate-hike drawdown (2022-01-01..06-30), 2024-25 correction
(2024-10-01..2025-03-31). Calendar-year returns and per-year tax are also saved.

## 9. Decision rule (window A holdout; all must hold)

A variant Vk (k = 1..4) **passes** if on window A:

* (a) after-tax Calmar >= 1.25 x V0's after-tax Calmar;
* (b) pre-tax max drawdown at least 10 percentage points shallower than V0's;
* (c) after-tax CAGR >= V0's after-tax CAGR - 1.0 percentage point;
* (d) DSR (106 trials) >= 0.90;

and on the second look B (consistency, not evidence):

* (e1) max drawdown not worse than V0's by more than 2 pp; (e2) after-tax CAGR >= V0's - 3 pp.

Holdout pass but (e) fails -> "inconclusive, do not recommend". If several pass, the one with the highest
holdout after-tax Calmar is recommended **for a forward paper test**, not for immediate real money; the
user decides. If none passes, recommend keeping V0 (or the index fund, per §10). V0's own DSR is reported
as the evidence that the strategy has an edge at all.

## 10. "Does it beat simply buying a Nifty200 Momentum 30 fund?"

Window C, after costs and tax: a strategy **beats the fund** iff its after-tax CAGR is higher **and** its
after-tax Calmar is higher. Answered for V0 and every variant, with the caveat that C is short (~5.6
years) and mostly already seen.

## 11. Protocol

1. Download (`india_v2_data.py`) and data-quality audit (`--audit`, no performance) — done before this file.
2. Commit this file.
3. Run `india_momentum_v2.py` once. It refuses to run without this file, appends a run log
   (`run_log.json`: time, Git HEAD, code hash) and automatically re-runs everything on inputs truncated at
   2022-11-30, requiring the holdout accounts to be identical (relative difference < 1e-8): a direct
   look-ahead test.
4. Independent GPT-6.1 Sol review of look-ahead, survivorship, data alignment, tax/cost maths and
   statistics. Bugs it finds are fixed and the run repeated; every rerun and its reason are disclosed in the
   README. **No parameter, threshold, variant or window may change after the first run.**

## 12. Known limitations (stated in advance)

Free data only; BSE corporate actions are incomplete in early years; ETF exclusion for pre-ISIN symbols
is pattern-based; delisted holdings are marked at their last price; slippage is an estimate on
fractional units with no market-impact or circuit-limit modelling; current tariffs and tax rates are
applied to the past; the liquid-fund NAV proxies LIQUIDBEES; the Momentum 30 comparison covers only
~2021–2026; the DSR is approximate. Nothing here is investment advice.
