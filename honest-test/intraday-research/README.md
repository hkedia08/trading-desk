# Intraday research round (India NSE + U.S.), 13 November 2026 — 8 new trials, DSR count now 114

**Research and paper only.** No production code, broker order, keyring, `var\` state, forward ledger or
scheduled job was touched. Spec: [`PREREGISTRATION.md`](PREREGISTRATION.md) (committed at `0fc771e` before any
backtest was run). Code: `honest-test/intraday_data.py` (download + bar audit), `honest-test/intraday_research.py`
(rules, costs, accounts, metrics, stages), tests in `honest-test/test_intraday_research.py`.

## Bottom line

**Nothing passes. 0 of 8 strategy × market trials meet the pre-registered rule; do not trade these intraday
rules.** Seven of the eight lose money after realistic costs in the holdout; the costs alone (≈4 bp per U.S.
round trip, ≈16 bp per Indian round trip) are several times larger than the gross edge of every rule except one.
That one — the U.S. overnight-gap fade — made +3.9%/yr net in 2023–2026 but lost money in 2016–2022, trailed
simply holding SPY (+20.7%/yr, Sharpe 1.33) by a wide margin, and fails the DSR test. Holding NIFTYBEES/SPY
beat every intraday rule on return and on Sharpe.

## 1. Free intraday data — how much exists (measured 13 Nov 2026)

| Source | Market | Bar | Free history | Used |
|---|---|---|---|---|
| Yahoo chart API (yfinance's backend) | NSE | 1 min | last 7 sessions | no |
| Yahoo | NSE | 5 / 15 / 30 min | last 60 sessions | no |
| Yahoo | NSE | 60 min | ~730 sessions (2023-11-29 → 2026-11-12) | **India** |
| Alpaca market data, SIP feed (paper keys, read-only) | U.S. | 1/5 min | 2016-01-04 → now (10.9 years) | **U.S., 5 min** |
| Alpaca IEX feed | U.S. | 5 min | from 2020-07-27 | no |
| Tiingo IEX intraday | U.S. | 5 min | from 2017-01-03, IEX-only prices | no |

* **U.S.: enough for a meaningful test.** 2,732 sessions; holdout 970 sessions (SE of an annual Sharpe ≈ 0.51).
* **India: only enough to detect a large edge.** Free NSE intraday history is 60-minute bars for ~3 years;
  the holdout is 361 sessions (SE ≈ 0.84 — only a true Sharpe above ~1.7 is distinguishable from zero), and every
  Indian rule had to be coarsened to hourly bars. A "fail" in India means "no large edge", not "no edge". Paid
  1-minute NSE data (e.g. TrueData, GDFL) would be needed for a proper Indian test.
* Bar audit (`data_audit.json`, corrected after review): U.S. 2,720–2,726 of 2,732 sessions valid per symbol
  (March 2020 circuit-breaker days, halts); India 727/734 sessions have every timestamp but only **709–724 are
  engine-valid** (some bars are NaN, e.g. NIFTYBEES 15:15 on 2025-09-16); the pre-registration's "727 complete"
  counted timestamps only. Invalid instrument-sessions are flat (fail closed). Yahoo reports volume 0
  for the 09:15 Indian bar on ~85% of days (so the Indian VWAP effectively starts at 10:15, as pre-registered).

## 2. Design (all fixed before running)

* Universe: U.S. SPY, QQQ + the ten largest S&P 500 companies on 2015-12-31 (AAPL, GOOGL, MSFT, BRK.B, XOM, AMZN,
  META, GE, JNJ, WFC). India NIFTYBEES, BANKBEES + ten largest Nifty 50 weights in Nov 2023.
* Windows: U.S. dev 2016-01-04 → 2022-12-30, **holdout 2023-01-03 → 2026-11-12**; India dev 2023-11-29 →
  2025-05-30, **holdout 2025-06-02 → 2026-11-12**.
* Strategies: S1 opening-range breakout (30-min / 1-h range, stop at the other side); S2 intraday momentum
  (first half-hour return incl. overnight → last half-hour; Gao, Han, Li & Zhou 2018); S3 VWAP mean reversion
  (±0.5 σ band, exit at VWAP); S4 overnight-gap fade (|gap| > 1 σ, exit on gap fill). Signals on bar closes, fills
  at the next bar open, flat by the close (India by 15:15), at most one entry per instrument per day.
* Account: 12 equal sleeves of INR 10 lakh / USD 100k, unlevered, compounding, no overnight positions.
* Costs per order (registered tariffs, applied to the whole window): India — brokerage min(INR 20, 0.03%), STT
  0.025% on sells, NSE 0.00297%, SEBI 0.0001%, stamp 0.003% on buys, GST 18%, slippage 3 bp. U.S. — USD 0
  commission, SEC fee USD 27.80/m on sells, FINRA TAF USD 0.000166/share sold (cap USD 8.30), slippage 1 bp (ETFs) /
  2 bp (stocks). The review found some of these are **not the latest published rates** (NSE 0.00307%; SEC
  USD 20.60/m from April 2026; 2026 TAF USD 0.000195/share, cap USD 9.79). With the current snapshot as a
  diagnostic, U.S. S4 is ≈3.9% CAGR / Sharpe 0.76 — unchanged conclusion. Scoring keeps the registered tariffs.

## 3. Holdout results (net of base costs unless marked gross) vs buy-and-hold

DSR: 114 trials, dispersion = max(empirical 0.281, 0.0144) = 0.281 (pre-registered).
Hit rate = share of round trips with positive net P&L. Turnover = traded value / equity per session.

**U.S. holdout, 2023-01-03 → 2026-11-12 (970 sessions)**

| Strategy | Basis | Mean bp/day | CAGR | Vol | Sharpe | Max DD | Hit rate | Trades/day | Turnover/day | Cost bp/day | Cost drag | DSR |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| S1 ORB | gross | 0.70 | 1.6% | 5.8% | 0.30 | -8.2% | 48.7% | 10.8 | 1.80× | – | – | |
| S1 ORB | net | -2.84 | -7.1% | 5.8% | -1.23 | -27.2% | 46.6% | 10.8 | 1.80× | 3.53 | 8.7 pp | 0.00 |
| S2 intraday mom. | gross | -0.77 | -2.0% | 2.3% | -0.84 | -8.4% | 49.0% | 12.0 | 2.00× | – | – | |
| S2 intraday mom. | net | -4.72 | -11.2% | 2.3% | -5.13 | -36.8% | 43.2% | 12.0 | 2.00× | 3.94 | 9.3 pp | 0.00 |
| S3 VWAP rev. | gross | 0.29 | 0.6% | 4.6% | 0.16 | -6.8% | 61.2% | 8.1 | 1.34× | – | – | |
| S3 VWAP rev. | net | -2.37 | -5.9% | 4.6% | -1.29 | -21.2% | 59.5% | 8.1 | 1.34× | 2.66 | 6.5 pp | 0.00 |
| S4 gap fade | gross | 2.60 | 6.6% | 5.2% | 1.26 | -3.9% | 57.2% | 3.2 | 0.53× | – | – | |
| S4 gap fade | net | 1.55 | 3.9% | 5.2% | 0.75 | -4.2% | 55.8% | 3.2 | 0.53× | 1.05 | 2.8 pp | 0.00 |
| **SPY buy & hold** | | 7.93 | **20.7%** | 15.1% | **1.33** | -18.8% | | | | | | |

**India holdout, 2025-06-02 → 2026-11-12 (361 sessions, 60-minute bars)**

| Strategy | Basis | Mean bp/day | CAGR | Vol | Sharpe | Max DD | Hit rate | Trades/day | Turnover/day | Cost bp/day | Cost drag | DSR |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| S1 ORB | gross | 1.44 | 3.7% | 3.1% | 1.15 | -2.3% | 52.0% | 8.0 | 1.33× | – | – | |
| S1 ORB | net | -9.29 | -20.9% | 3.2% | -7.40 | -28.7% | 36.8% | 8.0 | 1.33× | 10.73 | 24.6 pp | 0.00 |
| S2 intraday mom. | gross | 0.54 | 1.3% | 2.7% | 0.50 | -3.1% | 50.6% | 11.1 | 1.85× | – | – | |
| S2 intraday mom. | net | -14.51 | -30.7% | 2.8% | -13.19 | -40.8% | 29.1% | 11.1 | 1.85× | 15.05 | 32.0 pp | 0.00 |
| S3 VWAP rev. | gross | -0.07 | -0.2% | 1.5% | -0.12 | -2.3% | 52.6% | 2.5 | 0.42× | – | – | |
| S3 VWAP rev. | net | -3.31 | -8.0% | 1.6% | -5.15 | -11.5% | 37.8% | 2.5 | 0.42× | 3.23 | 7.8 pp | 0.00 |
| S4 gap fade | gross | 1.27 | 3.2% | 3.2% | 1.00 | -2.6% | 55.7% | 3.0 | 0.50× | – | – | |
| S4 gap fade | net | -2.62 | -6.4% | 3.2% | -2.07 | -10.3% | 46.3% | 3.0 | 0.50× | 3.89 | 9.7 pp | 0.00 |
| **NIFTYBEES buy & hold** | | 1.49 | **3.1%** | 12.0% | **0.31** | -14.8% | | | | | | |

Dev windows (consistency check; all eight are net-negative): U.S. net Sharpes -0.99 / -3.45 / -1.16 / -1.08 vs
SPY 0.68; India -6.33 / -14.56 / -4.00 / -4.48 vs NIFTYBEES 1.27. Full tables: `results.csv` (also ETF-only and
full-window diagnostics), daily returns `daily_returns.csv.gz`, holdout trades `holdout_trades.csv.gz`.

## 4. Cost sensitivity (holdout)

Net CAGR at cost multiples (0 = gross, 1 = base costs):

| Market | Strategy | ×0 | ×0.5 | ×1 | ×2 | ×3 | Break-even multiple | Gross edge per round trip | Cost per round trip |
|---|---|---|---|---|---|---|---|---|---|
| US | S1 ORB | 1.6% | -2.8% | -7.1% | -15.0% | -22.2% | 0.20 | 0.8 bp | 3.9 bp |
| US | S2 intraday mom. | -2.0% | -6.7% | -11.2% | -19.6% | -27.3% | < 0 | -0.8 bp | 4.0 bp |
| US | S3 VWAP rev. | 0.6% | -2.7% | -5.9% | -12.0% | -17.7% | 0.11 | 0.4 bp | 4.0 bp |
| US | S4 gap fade | 6.6% | 5.2% | 3.9% | 1.2% | -1.5% | 2.49 | 9.7 bp | 3.9 bp |
| IN | S1 ORB | 3.7% | -9.1% | -20.9% | -40.2% | -54.8% | 0.13 | 2.2 bp | 16.1 bp |
| IN | S2 intraday mom. | 1.3% | -15.8% | -30.7% | -53.0% | -68.2% | 0.04 | 0.6 bp | 16.3 bp |
| IN | S3 VWAP rev. | -0.2% | -4.1% | -8.0% | -15.6% | -22.6% | < 0 | -0.3 bp | 15.5 bp |
| IN | S4 gap fade | 3.2% | -1.7% | -6.4% | -15.7% | -24.2% | 0.33 | 5.1 bp | 15.5 bp |

To break even, costs would have to fall to the break-even multiple × base: e.g. Indian ORB would need round trips
of ≈2 bp all-in, while STT alone is 2.5 bp. The break-even multiple is the registered **arithmetic estimate**
(sum of daily gross returns / sum of daily costs, equity-normalised), not an exact compounded break-even: for
U.S. S4 the exact zero-CAGR multiple is 2.43 (estimate 2.49); doubled costs still leave +1.2% CAGR. In India, statutory charges alone (STT 2.5 + exchange 0.6 + stamp 0.3 bp + SEBI fee and GST on them) are
≈3.5 bp per round trip, before brokerage (≈4.8 bp at INR 20/order on an INR 83k sleeve, +18% GST) and slippage
(6 bp) — more than any Indian rule's gross edge here.

## 5. Decision (pre-registered §10)

| Trial | (a) CAGR > 0 and Sharpe ≥ B&H | (b) DSR ≥ 0.90 | (c) break-even ≥ 2× | (d) dev Sharpe > 0 | Pass |
|---|---|---|---|---|---|
| US S1, S2, S3 | no | no | no | no | **no** |
| US S4 gap fade | no (0.75 < 1.33) | no (0.00) | yes (2.49) | no (-1.08) | **no** |
| IN S1–S4 | no | no | no | no | **no** |

Diagnostic, **not** pre-registered: with the 0.0144 dispersion floor instead of the empirical 0.281, U.S. S4's DSR
would be 0.64 (single-trial PSR 0.95) — still below 0.90; every other trial stays ≤ 0.001. The registered
dispersion (0.281) mixes trials shifted by very different cost loads (gross dispersion is 0.045) and implies an
expected-maximum Sharpe threshold of ≈11.5 annualised, so "DSR ≈ 0" is a very conservative number, not a
calibrated probability. The conclusion does not depend on it: **every trial already fails (a) — beating
buy-and-hold — and (d) dev consistency**, independently of DSR.

## 6. Run history (full disclosure)

1. Data download + bar audit; pre-registration committed (`0fc771e`).
2. Dev stage (truncated data). Two bugs fixed before the holdout (`778eead`): SPY daily SIP history starts
   2016-01-04, so the benchmark now buys at the first window session's open; Yahoo's latest NSE daily row had a
   NaN adjclose.
3. First holdout attempt aborted before any result was written or printed: Yahoo's NIFTYBEES daily row for
   2025-10-24 was NaN (fail closed). Fix (`bc89567`): a NaN benchmark daily row is filled from the complete
   intraday session (2025-10-24 and 2026-11-12). No rule, parameter or window changed.
4. Holdout run once. Look-ahead check: dev-window daily returns from the full-data run equal those from the
   truncated run for all eight trials (max abs difference 0).
5. Independent review (below). Post-review commit: engine-valid audit counts, code hash widened to include the
   DSR helper and calendars, aborted runs now logged. Holdout re-run with a logged reason (`run_log.json`):
   **results identical** (max abs difference 0). No rule, parameter, threshold or window changed at any point.

**What "no look-ahead" means here.** Signals use only completed bars and fill at the next bar open; σ's use
strictly earlier sessions; the full-vs-truncated test proves no dependence on later sessions. But the
pre-registered fail-closed rule decides whether an instrument-session is eligible by inspecting **all of that
session's bars**, including bars after the entry — a post-session data-quality selection (e.g. a real
2025-06-13 NIFTYBEES S4 trade would vanish if its 15:15 bar were NaN). It affects only the few sessions with bad
bars and its direction is unknown. Vendor back-adjustments/corrections cannot be tested either.

## 7. Independent review (GPT-6.1 Sol)

**Verdict: "Supports with caveats."** The reviewer verified all 61 input-file hashes and the code hash,
re-priced all 41,907 exported trades against the cached bars, independently reconstructed costs, returns and
cost sensitivity, and spot-checked DST weeks (SPY 09:30 ET = 14:30 UTC on 2020-03-06, 13:30 UTC on 2020-03-10),
the 2024-11-29 early close (42 bars to 13:00), the March 2020 circuit-breaker days (rejected) and NSE
09:15…15:15 bars. Hand-checked trades, e.g. NIFTYBEES long 2025-06-13: notional ₹83,291.88, gross ₹225.97,
costs ₹126.66, net ₹99.30; SPY long 2023-01-13: $8,334.60, gross $57.86, costs $1.91.

Required corrections (all applied; none changes a number or the decision):

1. Audit overstated India completeness (timestamps vs engine-valid values) → fixed, §1.
2. Qualify "no look-ahead" (post-session eligibility) and the end-of-day fill: the U.S. exit is the close of
   the 15:55 five-minute bar, **not a verified market-on-close price** (Alpaca bars are start-labelled; a 16:00
   print falls outside; e.g. SPY 2024-11-29 last 5-min close 588.83 vs daily close 588.93) → §6.
3. Tariffs are not the latest published; break-even multiple is an arithmetic estimate → §2, §4.
4. DSR ≈ 0 is over-conservative given the cost-shifted dispersion; restrict the conclusion to these designs → §5.

Other disclosures from the review: Yahoo's NSE intraday history is partly back-adjusted (RELIANCE's Oct 2024
bonus is already on the adjusted scale), not purely "unadjusted"; percentage signals are largely unaffected. The
sample sizes support rejecting **these** designs, not a claim that intraday profitability is impossible.

## 8. Limitations

Free data only; India is 60-minute, ~3 years, with Yahoo's partial/undocumented adjustment (corporate-action days
skipped for gap rules); the
Indian universe weights were recalled, not downloaded; fills at the bar open plus fixed slippage, no queue,
impact, circuit limits or partial fills; current tariffs applied to the past; ten U.S. mega-caps chosen at
2015-12-31; DSR approximate; 2023–2026 U.S. holdout was a strong bull market for buy-and-hold. Nothing here is
investment advice.

## Reproduce

```powershell
.\.venv\Scripts\python.exe -B .\honest-test\intraday_data.py --download   # Alpaca SIP (paper keys, read-only) + Yahoo; ~40 min
.\.venv\Scripts\python.exe -B .\honest-test\intraday_data.py --audit
.\.venv\Scripts\python.exe -B .\honest-test\intraday_research.py --stage dev
.\.venv\Scripts\python.exe -B .\honest-test\intraday_research.py --stage holdout --rerun-reason "<why>"
.\.venv\Scripts\python.exe -B -m pytest -q .\honest-test\test_intraday_research.py
```
