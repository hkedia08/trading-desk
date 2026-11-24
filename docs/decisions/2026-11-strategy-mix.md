# Decision: production strategy mix from the November 2026 month end

* **Status:** accepted 2026-11-18, **upgraded 2026-11-24** to fold in the India multi-factor (low volatility),
  India momentum v2 (V1 SMA200 crash guard), and U.S. SPY-only research conclusions. Dormant until the
  `2026-11-30` changeover; pre-changeover November sessions and `var\paper` remain untouched.
* **Effective:** the month-end rebalance whose signal session is **2026-11-30** (last NSE and last NYSE
  session of November 2026); orders are market-on-open at the **2026-12-01** open. Nothing changes before.
* **Scope:** PAPER (`trading_system/app/config/paper.toml`, `risk_in.toml`, `risk_us.toml`). No LIVE.
  Pre-changeover sleeves (`in_momentum` 0.5, `in_etf_dual_momentum` 0.5, `us_core_satellite` 0.5,
  `us_etf_dual_momentum` 0.5) keep `effective_until = 2026-11-30` so every November session before
  `2026-11-30` behaves identically to before.

## What changes

| Market | Until the 2026-11-30 rebalance | From the 2026-11-30 rebalance |
|---|---|---|
| IN | `in_momentum` 50% + `in_etf_dual_momentum` 50% (top-3 ETFs vs LIQUIDBEES) | **NIFTYBEES 40%** (`in_buy_hold`) + **India Low-Volatility 30%** (`in_low_vol`) + **India Momentum V1 30%** (`in_momentum_v1`, NIFTYBEES SMA200 crash guard → `LIQUIDBEES`) |
| US | `us_core_satellite` 50% + `us_etf_dual_momentum` 50% (top-3 ETFs vs BIL) | **SPY 100%** (`us_buy_hold`, month-end), retiring both active sleeves |

Mechanism — **dated sleeves** (`effective_from` inclusive / `effective_until` exclusive, signal sessions):

```toml
# India (paper-in)
[[IN.sleeves]]
strategy = "in_momentum"          # V0 buffered top-30 momentum (no regime filter)
allocation = "0.5"
effective_until = 2026-11-30

[[IN.sleeves]]
strategy = "in_etf_dual_momentum"
allocation = "0.5"
effective_until = 2026-11-30

[[IN.sleeves]]
strategy = "in_buy_hold"          # NIFTYBEES index core
allocation = "0.4"
effective_from = 2026-11-30
params = { rebalance = "month_end" }

[[IN.sleeves]]
strategy = "in_low_vol"           # pre-registered 252-session low volatility (buffered top-30)
allocation = "0.3"
effective_from = 2026-11-30

[[IN.sleeves]]
strategy = "in_momentum_v1"       # buffered top-30 momentum + V1 NIFTYBEES SMA200 -> LIQUIDBEES
allocation = "0.3"
effective_from = 2026-11-30

# U.S. (paper-us)
[[US.sleeves]]
strategy = "us_core_satellite"
allocation = "0.5"
effective_until = 2026-11-30

[[US.sleeves]]
strategy = "us_etf_dual_momentum"
allocation = "0.5"
effective_until = 2026-11-30

[[US.sleeves]]
strategy = "us_buy_hold"          # 100% SPY
allocation = "1.0"
effective_from = 2026-11-30
params = { rebalance = "month_end" }
```

* `SleeveAllocator` only uses the sleeves active on the run's signal session, so every session before
  2026-11-30 runs the old mix exactly as before. A new sleeve holding none of its symbols can **not** fire its
  initial-build rule early (it is not active yet).
* A changeover date must be the last session of its month on the exchange calendar. This is checked on every
  run in that month; a mismatch (e.g. a late holiday declared on 30 Nov) fails the run with no orders until the
  date is moved to the new month-end session. Verified on the synced official calendars (2026-11-18):
  NSE November sessions end `..., 25, 26, 27, 30` (24 Nov Guru Nanak Jayanti holiday); NYSE end
  `..., 24, 25, 27 (13:00 close), 30` (26 Nov Thanksgiving). Both: 30 Nov is the last session. The IN run is
  2026-11-30 19:00 IST; the US run 2026-12-01 09:00 IST (after the 30 Nov New York session).
* On 2026-11-30 the account is due regardless of sleeve cadence; the new sleeves are computed and the planner
  sells every holding that is no longer a target (the retired ETF-rotation positions in India, and all 50
  satellite stocks + retired ETFs in the U.S.).
* **Index sleeve cadence (`rebalance = "month_end"`).** Both `in_buy_hold` (40% NIFTYBEES) and `us_buy_hold`
  (100% SPY) use `RebalancePolicy(month_end=True, initial_build=False)`: re-weighted at every month-end
  rebalance (keeping India near 40/30/30 and reinvesting accumulated U.S. dividend cash into SPY) and
  **never** due mid-month even if an index buy were rejected.
* **Per-sleeve incumbent isolation (India).** Because `in_low_vol` and `in_momentum_v1` both hold up to 30 NSE
  stocks inside `paper-in`, sharing account-level holdings directly would let one sleeve's stocks enter the
  other's rank-60 buffer. `SleeveAllocator` now records per-sleeve target symbols
  (`last_diagnostics["sleeve_targets"]`), persisted by the daily pipeline in `ops.sqlite`. On each run the
  factory intersects each sleeve's latest persisted targets (following NSE symbol renames) with live
  non-frozen broker holdings. On the 2026-11-30 changeover itself (before any `sleeve_targets` history exists
  in `var\paper`), `in_momentum_v1` inherits November's `in_momentum` holdings while `in_low_vol` starts clean
  with zero incumbents (pure top-30 low-volatility).
* **Required data & lazy U.S. universe.** `in_momentum_v1` declares both `NIFTYBEES` (`regime_instrument`) and
  `LIQUIDBEES` (`defensive_instrument`) as required symbols for `DataRefresher`, `QualityGate`,
  `HoldingsGuard`, and `TieredProvider`, and owns `LIQUIDBEES` so risk-off periods do not trigger mid-month
  initial builds. When a session date is known, `required_symbols` is built only from the benchmark and
  `allocator.active_sleeves(session_date)` (held retired ETFs remain required via broker positions until
  sold and settled, then stop gating future runs). `NseLiquidityUniverse` caches per signal date so
  `in_low_vol` and `in_momentum_v1` share one NSE scan. On the U.S. side, once `us_buy_hold` is the sole
  active sleeve, `NasdaqScreenerUniverse` is never invoked.
* The run diagnostics show `regime` (active period and mix), `sleeve_targets`, and `changeover: true` on the
  switch session.

Tests: `tests/strategies/test_india_low_vol_and_v1.py` (LV ranking, tie-break, buffer, fail-closed <30; V1
SMA200 risk-on/boundary/risk-off, fail-closed <200/stale/missing anchor, risk-off ownership),
`tests/strategies/test_strategy_allocator.py` (schedule semantics, `sleeve_targets`),
`tests/e2e/test_strategy_mix_changeover_e2e.py` (packaged wiring through the real pipeline, both markets:
mid-November no-op, 2026-11-30 changeover, risk-off LIQUIDBEES routing, mid-December no-op, December month-end
per-sleeve incumbent isolation, zero U.S. universe fetch), `tests/app/test_app_config.py` (packaged schedule,
required symbols, risk config limits).

## Why

The decision folds together the conclusions across all research rounds (none of which passed a strict DSR ≥
0.90 hurdle — this remains paper-only, no proven edge):

* **India ETF dual momentum** had the weakest case of the India designs (`honest-test/india-momentum`,
  DSR 0.81 over 74 trials; weak frozen forward performance vs NIFTYBEES) and is retired.
* **India Low-Volatility (`in_low_vol`, 30%)** was the single most robust factor in the pre-registered India
  multi-factor study (`honest-test/india-factors-research`, 118 trials, DSR 0.68): price-only (no fragile
  fundamentals feed), lowest drawdown and highest risk-adjusted return on both the 2009–2022 common holdout
  (15.2% after-tax CAGR, Sharpe 0.72, −29.8% max DD, Calmar 0.51 vs NIFTYBEES 12.6% / 0.44 / −36.3% / 0.35)
  and the full 2006–2022 holdout including 2008 (12.3% after-tax CAGR, −47.3% max DD vs V0 9.6% / −73.0% and
  NIFTYBEES 10.5% / −59.7%), with low turnover (1.4x/yr). It lags sharp rallies (2022–2026: 12.0% vs V0 21.4%
  after tax), which complements momentum.
* **India Momentum V1 (`in_momentum_v1`, 30%)** adds the pre-registered `NIFTYBEES < 200d SMA` → `LIQUIDBEES`
  crash guard (`honest-test/india-momentum-v2-research`, 106 trials, holdout DSR 0.29). Unprotected V0
  suffered a −73.0% drawdown in 2008 and −36.9% in COVID 2020; V1 cut 2008 to −42.3%, COVID 2020 to −7.6%,
  and 2024–25 to −14.2%, raising 2006–2022 holdout after-tax CAGR from 9.6% to 11.9% and Calmar from 0.13 to
  0.26. Pairing 40% NIFTYBEES + 30% LV + 30% Momentum V1 balances core index exposure, defensive low-vol
  stocks, and crash-guarded momentum.
* **U.S. (100% SPY):** across 101+ strategy trials (`honest-test/us-strategy-research`,
  `honest-test/us-sec-research`), nothing beat SPY's total return with a credible edge. Retiring both
  `us_etf_dual_momentum` and the 20% momentum satellite simplifies `paper-us` to 100% `us_buy_hold` (`SPY`),
  eliminating unnecessary stock turnover, data-quality surface area, and short-term tax drag.

## Expected trades (dry run, read-only)

`python -B scripts\changeover_dry_run.py --source var\paper --work <empty dir>` replays the latest completed
session on a **copy** of `var\paper` with the post-changeover mix forced due (current holdings, latest closes,
real planner and risk engine; nothing sent). Run **2026-11-24** on the **2026-11-23** closes, with the updated
risk limits:

**IN** (equity ₹965,523.96; cash before ₹50,461.34 / 5.23%; NIFTYBEES ₹289.43 vs SMA200 ₹272.68 = **+6.14%,
risk-on**): 61 targets (NIFTYBEES + 30 LV + 30 Momentum V1, 0 overlap); **64 orders planned (32 sells, 32
buys), 64/64 approved in full (0 downsized, 0 rejected)**:

* **Retired ETF exits (3 sells):** `GOLDBEES` 1,400 (~₹144,270 / 14.94%), `MON100` 540 (~₹160,369 / 16.61%),
  `PHARMABEES` 5,584 (~₹162,215 / 16.80%).
* **Core index buy (1 buy):** `NIFTYBEES` 1,307 (~₹378,285 / **39.18%**).
* **Momentum V1 re-weighting & exits (29 sells):** full exits of `PARAS`, `SKYGOLD`, and `APARINDS`
  (see whole-share note below), plus trims of 26 retained momentum names from ~1.6% down to ~1.0% each
  (re-sizing the momentum sleeve from 50% to 30%).
* **New stock buys (31 buys across `in_low_vol` initial build and `in_momentum_v1` entries):** ~₹4,764–₹9,457
  each (~0.5–1.0% of equity), including `RELIANCE`, `BAJAJFINSV`, `TITAN`, `ONGC`, `FEDERALBNK`, `ITC`,
  `POWERGRID`, `APOLLOHOSP`, `GRASIM`, `MARICO`, and all 8 previously withheld names below the 1-lot
  threshold (`BHARTIARTL`, `CIPLA`, `HINDUNILVR`, `LENSKART`, `NESTLEIND`, `SAILIFE`, `SBILIFE`,
  `SUNPHARMA`).
* **Target quality on 2026-11-23:** **0 targets withheld** (34/34 checked targets passed; Yahoo partial bars
  with `close=None` on the latest session warn as unreconciled rather than failing as price mismatches, and
  do not advance Yahoo `coverage.end`).
* **Whole-share rounding impact at 30%/30 (~₹9,462/stock):** 3 targets exceeded the single-share threshold on
  2026-11-23: `APARINDS` (momentum, ₹14,184 — 1 held share sold down to 0 target shares), `BAJAJ-AUTO` (LV,
  ₹10,643 — skipped by planner as below 1 lot), and `ULTRACEMCO` (LV, ₹12,650 — skipped by planner as below
  1 lot). One other name (`TORNTPHARM`, ₹4,764) rounded down to 1 share (~0.49% vs 0.98%). Estimated
  post-trade cash: **₹87,390 (9.05% pre-fee; planner reserve estimate ₹80,696 / 8.36%)**, reflecting the 2%
  cash buffer plus whole-share rounding across 58 whole-share stocks.

**US** (equity $96,725.48; cash before $3,783.50 / 3.91%): 1 target (`SPY`); **54 orders planned (53 sells, 1
buy), 54/54 approved in full (0 downsized, 0 rejected)**:

* **Retired exits (53 sells, $55,382.91):** full exits of `QQQ` (24, $15,625), `XLE` (263, $15,746), `XLK`
  (95, $15,426), and all 50 satellite stocks ($8,586 total).
* **SPY buy (1 buy, $57,231.89 / 59.17%):** `BUY SPY 79.236723 sh` (52 → 131.236723 sh, **~98.0%**).
* **Estimated post-trade cash:** **$1,934.52 (2.00% pre-fee**; planner reserve estimate $1,652.97 / 1.71%).
  Zero skipped targets.

The exact orders on 30 Nov will differ (prices, LV/momentum ranks, and NIFTYBEES SMA200 regime on that day).
Buys are sized by the risk engine at close + 1%; if the open gaps up more than remaining cash allows, the
paper broker refuses the last unfunded buy (never negative cash).

## Risk limits: conflicts and resolution

All pre-existing safety invariants (paper-only, no LIVE, long-only cash, drawdown de-risking, kill switch,
fail-closed quality gates) remain intact. Updates for the revised 2026-11-30 mix:

1. **India (`risk_in.toml`):**
   * `max_positions`: **40 → 130** (steady state holds up to 62 positions: 30 LV + 30 Mom + NIFTYBEES +
     LIQUIDBEES; `rule_max_positions` counts `position_count + pending_new_instruments` without subtracting
     same-open sells, so 130 covers even a full 60-stock month-end rotation cleanly without rejecting buys).
   * `max_orders_per_day`: **80 → 150** (high-turnover 3-pillar month-end rebalances can emit up to ~124
     orders across full exits, trims, new entries, and index/defensive re-weights).
   * Verified unchanged: `"IN:NIFTYBEES" = "0.55"` (40% × 98% = 39.2% target), `"IN:LIQUIDBEES" = "1.0"` (30%
     V1 risk-off / 50% pre-changeover defensive fallback), `max_order_pct_equity = "0.55"`,
     `max_order_notional = "600000"`, `credit_pending_sells = true`.
2. **U.S. (`risk_us.toml`):**
   * `"US:SPY"`: **0.85 → 1.0** (100% SPY sleeve targets 98% of equity, sized at close + 1% ≈ 99.0%).
   * `max_order_pct_equity`: **0.60 → 1.0** (allows transitioning from ~39% SPY or building 98% SPY from 0%
     with +1% MOO price buffer without downsizing).
   * `max_order_notional`: **60000 → 150000** USD (covers a full 98% SPY buy on a $100k+ account with
     headroom for account growth).
   * Verified unchanged: `credit_pending_sells = true`, `max_orders_per_day = 120`, `max_positions = 60`,
     `max_turnover_pct_per_day = "2.0"`.
3. **Funding by same-open sells (R2, landed 2026-11-18):** `limits.credit_pending_sells = true` remains active
   for the paper simulator only (forced off for any non-paper broker, `app.factory.SELL_CREDIT_BROKERS`).
   Rolling back R2 alone: set `credit_pending_sells = false`. See [risk.md](../risk.md).

## Rollback

* **Before the 2026-11-30 run:** `git revert <commit>` (nothing has traded under the new mix). Or move the
  changeover: change the `2026-11-30` dates in `paper.toml` to a later month-end session.
* **After the changeover:** do **not** simply revert the config — retired sleeves would hold none of their
  symbols and their initial-build rule would rebalance the whole account on the next daily run. Instead add a
  new changeover at a future month-end session: give the current sleeves `effective_until = <that session>`
  and re-add the desired sleeves with `effective_from = <that session>`.
* **Cleanup (January 2027):** once the changeover has filled and reconciled, the retired entries
  (`effective_until = 2026-11-30`), the `effective_from` keys, and the unused `[US.universe]` block can be
  removed. Until then they stay so that a re-run/catch-up of any November session reproduces the old mix.
