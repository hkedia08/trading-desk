# India momentum v2 research round (pre-registered, 11–12 November 2026)

Plan: [`PREREGISTRATION.md`](PREREGISTRATION.md), committed (b6aded5) before any performance was computed.
Runner: `honest-test/india_momentum_v2.py`; data: `honest-test/india_v2_data.py`; tests:
`honest-test/test_india_momentum_v2.py`. Research only — production strategy, parameters, risk limits,
`var\` state and forward ledgers are unchanged. Nothing here is investment advice.

## Bottom line

* **No variant passes the pre-registered decision rule.** The two crash-protection designs (V1 Nifty
  SMA200 regime filter, V4 regime + vol target) and V2 (vol target) meet the holdout risk criteria
  (after-tax Calmar >= 1.25x V0, drawdown >= 10 pp shallower, after-tax CAGR not lower) but every DSR is far
  below 0.90 (holdout 0.11–0.29), and V1/V4 also lose more than 3 pp/yr after tax versus V0 in the
  2022–2026 second look. **Recommendation: no production change from this round.**
* **The baseline (V0) has weak long-run evidence.** On the never-before-evaluated 2006–2022 holdout it
  returned 10.9%/yr pre-tax and **9.6% after tax, versus 11.2% / 10.5% for NIFTYBEES**, with a **-73%**
  drawdown (2008) versus -60%. Holdout DSR 0.11 with 106 trials.
* **Crash protection works mechanically.** V1 cut the 2008 drawdown from -73% to -42% and the 2020 COVID
  drawdown from -37% to -8%; V4 cut 2008 to -25%. Both cost return in strong bull years (2023, 2026).
* **Tax matters.** Net realized gains were ~48% short term for V0 (74% for V1); after-tax CAGR is
  1.3 pp/yr (V0) to 2.6 pp/yr (V1) lower than pre-tax on the holdout, versus 0.7 pp for NIFTYBEES.
* **Versus a Nifty200 Momentum 30 index fund (Apr 2021 – Nov 2026, after costs and tax):** V0 returned
  22.4%/yr vs **12.1%** for the UTI index fund, with similar drawdown (-36% vs -32%) — **yes, it beat the
  fund on both pre-registered tests (after-tax CAGR and Calmar)**, as did every variant. But this window is
  only 5.6 years and ~70% of it is the already-inspected 2022–2026 period, so it is weak evidence.

## Results

INR 10 lakh accounts; total-return proxy; costs as in the frozen research; after-tax = Indian capital-gains
tax at current rates paid yearly plus tax on liquidating at the window end. Sharpe is in excess of the
cash sleeve. DSR: pre-tax, 106 trials. Equity exposure excludes the cash sleeve.

### A. Holdout (fills 2006-04-03 – 2022-11-30; never evaluated before)

| Account | CAGR pre-tax | CAGR after tax | Vol | Sharpe | Max DD | Calmar (after tax) | Worst 12m | Turnover/yr | Avg hold (days) | Equity exposure | DSR |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V0 baseline | 10.92% | 9.60% | 23.7% | 0.27 | -73.0% | 0.13 | -70.6% | 4.45x | 135 | 100% | 0.11 |
| V1 SMA200 regime -> cash | 14.50% | 11.86% | 19.8% | 0.44 | -45.6% | 0.26 | -33.2% | 6.21x | 97 | 77% | 0.29 |
| V2 20% vol target | 11.82% | 10.20% | 20.5% | 0.32 | -48.9% | 0.21 | -46.1% | 4.48x | 133 | 88% | 0.14 |
| V3 inverse-vol weights | 11.11% | 9.55% | 22.9% | 0.28 | -72.2% | 0.13 | -69.5% | 4.77x | 130 | 100% | 0.11 |
| V4 regime + vol target | 13.33% | 10.88% | 17.7% | 0.42 | -45.6% | 0.24 | -31.8% | 5.90x | 98 | 70% | 0.25 |
| NIFTYBEES buy-and-hold | 11.22% | 10.48% | 21.2% | 0.29 | -59.7% | 0.18 | -56.6% | — | — | 100% | — |

### B. Second look (fills 2022-12-01 – 2026-11-05; already inspected several times)

| Account | CAGR pre-tax | CAGR after tax | Max DD | Calmar (after tax) | DSR |
|---|---:|---:|---:|---:|---:|
| V0 | 24.56% | 21.36% | -35.6% | 0.60 | 0.62 |
| V1 | 20.01% | 16.45% | -23.1% | 0.71 | 0.57 |
| V2 | 23.92% | 20.39% | -24.6% | 0.83 | 0.68 |
| V3 | 25.41% | 21.39% | -33.1% | 0.63 | 0.66 |
| V4 | 19.41% | 15.79% | -22.2% | 0.71 | 0.62 |
| NIFTYBEES | 8.05% | 7.41% | -15.2% | 0.49 | — |
| UTI Nifty200 Momentum 30 index fund | 10.96% | 10.02% | -31.5% | 0.32 | — |

(V0 total return here is +137% vs +36% for NIFTYBEES — consistent with the earlier "+144% vs +32%" headline
on a slightly different window.)

### C. Momentum 30 comparison (2021-04-01 – 2026-11-05)

| Account | CAGR pre-tax | CAGR after tax | Max DD | Calmar (after tax) | Beats fund? |
|---|---:|---:|---:|---:|---|
| V0 | 26.01% | 22.35% | -35.6% | 0.63 | yes |
| V1 | 22.50% | 18.24% | -28.8% (after tax -33.1%) | 0.55 | yes |
| V2 | 25.45% | 21.45% | -26.8% | 0.71 | yes |
| V3 | 27.10% | 22.80% | -33.1% | 0.66 | yes |
| V4 | 22.01% | 17.69% | -27.5% | 0.55 | yes |
| UTI Nifty200 Momentum 30 index fund (Direct) | 13.32% | 12.13% | -31.5% | 0.39 | — |
| same fund, entry at prior-session NAV (sensitivity) | 13.76% | 12.53% | -31.5% | 0.40 | — |
| NIFTYBEES | 10.68% | 9.71% | -16.1% | 0.60 | — |
| Momentum 30 official price index (zero-cost reference, from 2021-03-31 close) | 13.18% | — | -31.8% | — | — |
| Momentum 30 TRI **estimate** (price + published yield) | 14.50% | — | -31.3% | — | — |

The official Momentum 30 TRI is behind a login on niftyindices.com; there is no free index history before
its 2020 launch, so no long-history comparison with Momentum 30 was possible.

### Crash windows (peak-to-trough drawdown inside the window, full-period accounts)

| Window | V0 | V1 | V2 | V3 | V4 | NIFTYBEES |
|---|---:|---:|---:|---:|---:|---:|
| 2008 GFC (Jan 2008 – Mar 2009) | -73.0% | -42.3% | -48.9% | -72.2% | -25.4% | -59.7% |
| 2009 momentum-crash rebound (Mar–Jun 2009) | -5.0% | -4.4% | -4.2% | -4.5% | -4.3% | -8.0% |
| 2010-11 slide | -30.0% | -22.5% | -32.4% | -28.9% | -22.7% | -27.3% |
| 2013 taper tantrum | -18.2% | -13.0% | -18.9% | -16.7% | -13.2% | -13.0% |
| 2015-16 correction | -27.0% | -19.2% | -23.2% | -25.5% | -17.8% | -21.6% |
| 2018-19 mid/small-cap fall | -25.5% | -25.0% | -25.9% | -22.1% | -25.3% | -14.1% |
| 2020 COVID crash (Jan–Mar 2020) | -36.9% | -7.6% | -37.5% | -36.5% | -7.6% | -36.3% |
| 2020 recovery / momentum reversal (Apr–Jun 2020) | -6.2% | -0.0% | -3.9% | -6.3% | -0.0% | -9.8% |
| 2022 rate-hike drawdown | -28.6% | -19.1% | -21.7% | -28.5% | -16.5% | -15.7% |
| 2024-25 correction | -29.1% | -14.2% | -20.8% | -29.0% | -8.5% | -14.2% |

Window returns, calendar-year returns, per-year tax, monthly decisions and daily equity are in
`crash_windows.csv`, `annual_returns.csv`, `tax_years.csv`, `signals_log.csv`, `daily_equity.csv.gz`.

### Decision rule (PREREGISTRATION §9) — all FAIL

| Variant | (a) Calmar >= 1.25x | (b) DD 10 pp better | (c) CAGR >= V0-1pp | (d) DSR >= 0.90 | (e1) B DD | (e2) B CAGR | Verdict |
|---|---|---|---|---|---|---|---|
| V1 | yes | yes | yes | **no (0.29)** | yes | **no** | FAIL |
| V2 | yes | yes | yes | **no (0.14)** | yes | yes | FAIL |
| V3 | no | no | yes | **no (0.11)** | yes | yes | FAIL |
| V4 | yes | yes | yes | **no (0.25)** | yes | **no** | FAIL |

## Sensitivities (not trials; holdout A, `sensitivity_holdout.csv`)

* **BSE corporate actions only (no inferred splits):** V0 5.2% / V1 9.2% / V4 9.3% pre-tax CAGR (vs 10.9 /
  14.5 / 13.3). Unrecorded early splits/bonuses become fake losses, so absolute levels are uncertain by
  several pp/yr; the ranking (V1 ≈ V4 > V2 > V3 ≈ V0) and "nothing passes" are unchanged; all DSRs < 0.1.
* **Partial-session threshold 25% (keeps 2009-05-18):** results within 0.2 pp of the main run.

## Honest accounting of what was run

* **Trials:** 101 prior + V0–V4 = **106** (DSR). Sensitivities and pre-/after-tax are not extra designs.
* **Run 1** (code b6aded5, outputs in `superseded-run1/`): special sessions where almost nothing traded
  (2010-05-16 DR-site session with 7 trades, 2012-11-11 empty Muhurat file) broke the frozen
  253-complete-closes filter and left **every** variant in cash for 24 months. **Protocol amendment
  (run 2):** drop sessions where fewer than 75% of the trailing-20-session median number of securities
  traded; this also drops 2009-05-18 (election-day market-wide circuit halt, 47% traded). The threshold
  was not in the pre-registration; it was chosen to fix the bug, not by results (V1's holdout CAGR fell
  15.7% -> 14.5% with it), and the 25% sensitivity above shows it does not matter.
* **Run 2** (`superseded-run2/`) -> **Run 3** (final) applied the independent review's fixes: cash-sleeve
  opening trades at the previous session's NAV (the same-day NAV is not known at the open), fund exit STT
  no longer deducted from taxable gain, equity-only exposure, stale-position reporting, a fail-closed
  look-ahead check at two cutoffs, ratio-matched Yahoo validation and the two sensitivities. No
  parameter, threshold, variant, window or decision rule changed; numbers moved by < 0.1 pp.
* **Look-ahead check (run 3):** rerunning with all inputs truncated at 2014-12-31 and at 2022-11-30
  reproduces every holdout account (max relative difference 4.7e-15) and all 525 / 1,000 monthly variant
  decisions. It cannot detect retrospective identity data (ISINs, renames, BSE scrip master, ETF list are
  taken from the full history by design) or nearby-event repair rules that look a few days ahead.
* `run_log.json` records every run's time, Git HEAD and code hash.
* **Commit hashes:** the branch was rebased onto `main` before landing, so hashes recorded during the work
  map as follows (author timestamps preserved): pre-registration b6aded5 -> **69e3c8b** (2026-11-11
  22:52:43 IST; the first run started at 22:53:09 IST per `run_log.json`); run-1 outputs 41d6da0 ->
  0cebfc3; session-drop fix 614adb6 -> 64dfd33; run-2 outputs ded5c6d -> bfe8ce0; review fixes 471dc29 ->
  35053d5.

## Independent review (GPT-6.1 Sol)

Verdict: *"Yes — the research supports the conservative statement 'no variant passes the pre-registered
rule.'"* It reproduced the five holdout paths (within 1.4e-15), all 60 crash rows, the Sharpe/CAGR/drawdown
maths and the §9/§10 decision predicates, and found signal timing and the point-in-time universe sound.
Its findings and what was done:

| Severity | Finding | Action |
|---|---|---|
| MAJOR | Split inference can erase a genuine split-like opening crash; "confirmed" did not check ratios | Validation now ratio-matched (100 confirmed, 49 Yahoo event with a different ratio, 65 none, 91 no Yahoo history); BSE-only sensitivity added; demergers disclosed |
| MAJOR | Tax FIFO on adjusted units is not statutory bonus-share accounting (bonus shares should have zero cost and their own date); dividends taxed as capital gains | **Not fixed — disclosed.** After-tax figures are a proxy; statutory treatment can shift gains between short and long term |
| MAJOR | Names that stop trading stay at last price and are "liquidated" at it | Stale value now reported (holdout end: 3.8% of V0 equity; full period end 1.6%); payouts not modelled |
| MAJOR | Cash sleeve used same-day NAV for opening trades | Fixed (previous-session NAV) |
| MAJOR | 75% partial-session threshold is an unregistered amendment; 2009-05-18 was a real session | Disclosed above; 25% sensitivity added |
| MAJOR | Look-ahead check: one cutoff, could pass empty, did not abort | Fixed: two cutoffs, compares accounts and monthly decisions, fails closed |
| MINOR | Window C: fund buys at the fill day's NAV while stocks buy at the open | Prior-NAV-entry sensitivity added (fund 13.76% pre-tax; conclusion unchanged) |
| MINOR | Fund exit STT reduced taxable gain | Fixed |
| MINOR | Exposure column showed 100% for defensive variants | Fixed (equity-only) |

## Data and method (see PREREGISTRATION.md for full detail)

Point-in-time NSE bhavcopies 2005–2026 (5,417 sessions; later-delisted names included; 35 ETFs/fund units
excluded), BSE corporate actions plus pre-registered split inference, NIFTYBEES official prices (benchmark
fills at VWAP because its opening prints are unreliable), Nippon India Liquid Fund NAV as the LIQUIDBEES
proxy, UTI Nifty200 Momentum 30 Index Fund (Direct) NAV from AMFI, NSE index snapshots for the Momentum 30
references. Tax: STCG 20%, LTCG 12.5% above INR 1.25 lakh/FY, +4% cess, FIFO, set-off and 8-year
carry-forward, cash sleeve at 30% slab, no surcharge, current law applied to all years.

**Limitations:** free data; early corporate actions incomplete (sensitivity shows a several-pp/yr level
uncertainty); demergers only approximated; statutory bonus-share tax lots and dividend income tax not
modelled; delisted holdings at last price; slippage estimated, no market impact; current tariffs and tax
rates applied to the past; DSR approximate; Momentum 30 comparison only 2021–2026.

Reproduce (cached data in `.india-v2-data-cache`, gitignored):

```powershell
cd honest-test
python -B india_v2_data.py          # downloads (~1.2 h cold, resumable)
python -B india_momentum_v2.py --audit
python -B india_momentum_v2.py      # ~35 min
python -m pytest -q test_india_momentum_v2.py
```
