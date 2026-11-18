# Decision: production strategy mix from the November 2026 month end

* **Status:** accepted 2026-11-18 (mix change landed, dormant until the changeover). The risk-limit changes
  needed for a clean transition (R1 caps, R2 same-open sell funding) were approved and landed 2026-11-18 as
  separate commits - see [Risk limits](#risk-limits-conflicts-and-resolution).
* **Effective:** the month-end rebalance whose signal session is **2026-11-30** (last NSE and last NYSE
  session of November 2026); orders are market-on-open at the **2026-12-01** open. Nothing changes before.
* **Scope:** PAPER (`trading_system/app/config/paper.toml`) and SANDBOX (`sandbox.toml`, companion disabled).
  No LIVE. No change to the logic or parameters of `in_momentum` or `us_core_satellite`.

## What changes

| Market | Until the 2026-11-30 rebalance | From the 2026-11-30 rebalance |
|---|---|---|
| IN | `in_momentum` 50% + `in_etf_dual_momentum` 50% (top-3 ETFs vs LIQUIDBEES) | `in_momentum` 50% + **NIFTYBEES 50%** (`in_buy_hold`) |
| US | `us_core_satellite` 50% + `us_etf_dual_momentum` 50% (top-3 ETFs vs BIL) | **`us_core_satellite` 100%** (80% SPY + 50 momentum stocks x 0.4%) |

Mechanism - **dated sleeves** (`effective_from` inclusive / `effective_until` exclusive, signal sessions):

```toml
[[IN.sleeves]]
strategy = "in_etf_dual_momentum"
allocation = "0.5"
effective_until = 2026-11-30     # retired at the 2026-11-30 month-end rebalance

[[IN.sleeves]]
strategy = "in_buy_hold"         # NIFTYBEES
allocation = "0.5"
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
  sells every holding that is no longer a target (the retired ETF-rotation positions).
* **NIFTYBEES cadence.** `params = { rebalance = "month_end" }` = `RebalancePolicy(month_end=True,
  initial_build=False)`: the index sleeve is re-weighted to 50% at **every** month-end rebalance together with
  momentum (the account stays ~50/50) and is **never** due mid-month. The research default
  (`initial_only`: buy once) would also be re-weighted at each month end (the allocator recomputes all sleeves
  when momentum is due), but its initial-build rule would trigger a mid-month rebalance of the whole account
  (momentum included) on any day NIFTYBEES is not held - e.g. if the changeover buy were rejected - which is
  exactly what we do not want.
* U.S.: the same `us_core_satellite` strategy with allocation 1.0 replaces the 0.5 entry, so SPY goes from
  ~40% to ~80% of the account and each satellite name from 0.2% to 0.4%.
* The run diagnostics show `regime` (active period and mix) and `changeover: true` on the switch session.

Tests: `tests/strategies/test_strategy_allocator.py` (schedule semantics, no early initial build, calendar
check, per-period validation), `tests/e2e/test_strategy_mix_changeover_e2e.py` (packaged wiring through the real
pipeline, both markets: mid-November run -> no orders; 2026-11-30 -> the transition orders; mid-December ->
none), `tests/app/test_sandbox_brokers.py` (paper and sandbox wiring identical; config validation).

## Why

The decision rests on the research evidence, **not** on the first two weeks of paper P&L:

* **India ETF dual momentum** had the weakest case of the India designs in the November 2026 review: none of
  the active designs reached DSR > 0.9 over 74 trials (`honest-test/india-momentum/comparison.csv`,
  2023-07-03 - 2026-11-05: ETF dual momentum Sharpe 1.10 / DSR 0.81 vs stock momentum 1.18 / 0.84), and its
  frozen V2 forward ledger is at -3.9% since 2026-11-09 (`honest-test/india-forward/cumulative.csv`,
  2026-11-17; NIFTYBEES +1.5%). A plain NIFTYBEES sleeve is the simple, already-supported, low-turnover
  alternative for that half of the account.
* **U.S.:** 101 strategy trials (`honest-test/us-strategy-research`, `honest-test/us-sec-research`, DSR with 101
  trials): nothing beat SPY's total return with a credible edge; the recommendation was to keep SPY. The 80%
  SPY + 20% momentum mix keeps one small, already-running active satellite while making SPY the core of the
  whole account; the ETF rotation (another active bet with no demonstrated edge over SPY) is dropped.

## Expected trades (dry run, read-only)

`python scripts\changeover_dry_run.py --source var\paper --work <empty dir>` replays the latest completed
session on a **copy** of `var\paper` with the post-changeover mix forced due (current holdings, latest
closes, real planner and risk engine; nothing sent). Run 2026-11-18 on the 2026-11-17 closes, with risk R1 + R2:

**IN** (equity INR 980,832; cash 50,444): 10 orders, **all approved in full**.

| Side | Symbol | Qty (held) | ~INR | % equity |
|---|---|---|---|---|
| SELL | GOLDBEES | 1400 (1400) | 153,888 | 15.7% |
| SELL | MON100 | 540 (540) | 161,784 | 16.5% |
| SELL | PHARMABEES | 5584 (5584) | 161,378 | 16.5% |
| BUY | NIFTYBEES | 1659 (0) | 480,446 | **49.0%** |
| SELL | SKYGOLD | 16 (16) | 15,519 | 1.6% (momentum turnover) |
| BUY | BALRAMCHIN / LENSKART | 24 / 21 | 15,760 / 15,520 | 1.6% each (momentum turnover) |
| SELL | DATAPATTNS / GLAND / WOCKPHARMA | 1 / 1 / 1 | 4,216 / 3,248 / 2,009 | trims (momentum re-weight) |

Estimated cash afterwards ~INR 40,760 (4.2%: the 2% buffer plus whole-share rounding and 14 momentum
re-weights below the INR 2,000 minimum, as today). No LIQUIDBEES is held.

**US** (equity USD 98,493; cash 3,782): 54 orders, **all approved in full** - SELL QQQ 24, XLE 263, XLK 95
(~USD 47,940, 48.7%); BUY SPY 53.43 sh (~USD 39,132; SPY 52 -> 105.4 sh, **~78.4%**); BUY top-ups of all 50
satellite names from ~0.2% to ~0.4% (~USD 180-290 each, USD 10,620 in total). Estimated cash afterwards ~USD
1,970 (**2.0%** = the buffer).

Before R1 + R2 the same dry run had NIFTYBEES downsized to 64 units and SPY plus 33 of the 51 U.S. buys
rejected (~47% / ~48% of the accounts left in cash). The exact orders on 30 Nov will differ (prices,
momentum ranks on that day). Buys are sized by the risk engine at the close + 1%; if the open gaps up more
than the remaining cash allows, the paper broker refuses the last unfunded buy (never negative cash).

## Risk limits: conflicts and resolution

The dry run with the limits as they were showed two conflicts (both resolved by approved, separate commits):

1. **Position caps** (R1, config only): `IN:NIFTYBEES` was capped at 40% (target ~49%: 50% x 98% after the 2%
   cash buffer) and `US:SPY` at 60% (target ~78.4%). Now `"IN:NIFTYBEES" = "0.55"` (`risk_in.toml`) and
   `"US:SPY" = "0.85"` (`risk_us.toml`): target plus drift headroom; caps apply to buys only.
2. **Funding by same-open sells** (R2, pre-existing, affected every rebalance that switches holdings): the
   `cash` and `gross exposure` sizing rules used the cash and exposure *before* the rebalance's own
   market-on-open sells, so buys funded by them were downsized/rejected. New opt-in
   `limits.credit_pending_sells = true` (set in both risk files, which paper and sandbox share; effective only
   with the paper simulator broker - forced off for the sandbox broker APIs, whose MOO/fractional handling and
   buying-power checks do not guarantee sells settle before buys): a MOO buy may use the
   proceeds of MOO sells of the same market and trading day that are still open and were approved within
   `max_order_age_seconds` (the same planning run), valued at the reference price minus
   `market_order_price_buffer_pct` and minus their estimated fees; their value also comes off gross exposure.
   A sell rejected by risk is never credited (the dependent buys are trimmed to the cash available - tested),
   a withdrawn one is removed, and a sell the broker does not accept is revoked: the executor sends sells
   first and re-checks every later buy against the actual cash. The paper broker fills MOO sells before buys
   and refuses unfunded buys, so cash cannot go negative. See [risk.md](../risk.md).
3. Within limits (no change): IN `max_order_notional` INR 600,000 vs the ~INR 480,000 NIFTYBEES buy (would
   bind above ~INR 1.22M equity); `max_order_pct_equity` 55%/60% vs 49%/40%; turnover ~1.0x vs 2.0x; orders
   10/54 vs 80/120; positions 31/51 vs 40/60.

Rolling back R2 alone: set `credit_pending_sells = false` (rebalances then buy only with pre-open cash).

## Rollback

* **Before the 2026-11-30 run:** `git revert <commit>` (nothing has traded under the new mix). Or move the
  changeover: change both `2026-11-30` dates to a later month-end session.
* **After the changeover:** do **not** simply revert the config - the old ETF sleeve would hold none of its
  symbols and its initial-build rule would rebalance the whole account on the next daily run. Instead add a new
  changeover at a future month-end session: give the current sleeves `effective_until = <that session>` and
  re-add the old sleeves with `effective_from = <that session>`; the account switches back at that month end.
* **Cleanup (January 2027):** once the changeover has filled and reconciled, the retired entries
  (`effective_until = 2026-11-30`) and the `effective_from` keys can be removed. Until then they stay so that a
  re-run/catch-up of any November session reproduces the old mix.
