# Intraday research round (India NSE + U.S.) — pre-registration

Written **13 November 2026 (IST), before any strategy, benchmark or cost result on intraday data was
computed**, and committed to Git before the first backtest run (the commit hash is the proof of ordering).
Only the data download and a bar-completeness audit (`intraday_data.py --audit`: counts of expected vs
received bars per session — no returns of any strategy or benchmark) were run before this file was committed.

**Research and paper only.** Nothing is added to the production trading system (`trading_system/` strategies,
risk, OMS, scheduler); no broker order is placed (Alpaca keys are used read-only for market data); `var\`
state, the OS keyring and the existing `honest-test` ledgers/runners are not touched; no scheduled job is added.
Researcher: an AI coding assistant (Claude Opus 5.5). Independent review after the results: a GPT-6.1 Sol sub-agent.

## 1. Question and prior expectation

Can a retail individual earn money **after realistic costs** with classic, well-documented intraday rules
on liquid Indian and U.S. instruments? HFT is out of scope (impossible for retail: co-location, sub-ms
latency, exchange rebates). SEBI's studies found ~70% of individual intraday cash traders (FY2023) and
~90% of individual F&O traders lost money. **Prior expectation: nothing survives costs.** "Nothing passes;
do not trade intraday" is the expected and acceptable conclusion.

## 2. Free data — how much history exists (measured 13 Nov 2026)

| Source | Market | Bar size | Free history | Used? |
|---|---|---|---|---|
| Yahoo chart API (yfinance's source) | NSE | 1 min | last 7 sessions | no |
| Yahoo | NSE | 5 / 15 / 30 min | last 60 sessions | no (far too short) |
| Yahoo | NSE | 60 min | `range=730d` → ~730 sessions (2023-11-29 → 2026-11-12) | **yes, India** |
| Alpaca market data, `feed=sip` (paper keys, read-only) | U.S. | 1/5 min | 2016-01-01 → now (~10.9 years) | **yes, U.S. (5 min)** |
| Alpaca `feed=iex` | U.S. | 5 min | from 2020-07-27, IEX volume only | no |
| Tiingo IEX intraday | U.S. | 5 min | from 2017-01-03, IEX-only prices | no (Alpaca SIP is longer and consolidated) |

**Is it enough?** The standard error of an annualised Sharpe ratio estimated from N daily returns is roughly
sqrt(252/N). U.S. holdout (~970 sessions): SE ≈ 0.51, so only a true Sharpe above ~1.0 is distinguishable
from zero at 95%. India holdout (~360 sessions): SE ≈ 0.84, so only a Sharpe above ~1.7 would be
distinguishable. **The India test can only detect a large edge; a "fail" there means "no large edge", not
"no edge". India also has to use 60-minute bars**, so its rules are coarse adaptations (the opening range is
the first hour; signals and fills are hourly). These limits are stated now and are not repaired later.

**Bar audit (`data_audit.json`, run before this file was committed; no returns computed).** U.S.: 2,732
sessions 2016-01-04 → 2026-11-12 per symbol; 6–12 incomplete per symbol (2016-02-02, 2016-02-22,
2019-08-12, the March 2020 circuit-breaker days, a few single-stock halts), all failed closed. India: 734
calendar sessions 2023-11-29 → 2026-11-12; 727 complete for every symbol; 2 special sessions with regular
hours (2024-01-20, 2026-02-01) have no Yahoo bars (flat); 5 non-regular sessions skipped; Yahoo also has
stray bars on 2026-01-15, an NSE holiday in the official list (ignored). **Yahoo reports volume 0 for the
09:15 bar on ~85% of sessions** (and occasionally for 15:15). Consequence for S3 in India: VWAP is the
volume-weighted price of the bars with reported volume, i.e. effectively from 10:15; if cumulative volume is
0 at a signal bar there is no signal. Fixed now, before any run.

## 3. Universe (fixed now; point-in-time where possible)

* **U.S. (12):** ETFs SPY, QQQ; plus the ten largest S&P 500 companies by market capitalisation on
  2015-12-31 (known before the data start): AAPL, GOOGL, MSFT, BRK.B, XOM, AMZN, META (then FB), GE, JNJ, WFC.
  Selection uses only information available at the start, so there is no survivorship look-ahead in the
  choice; all twelve still trade. Bars: Alpaca SIP 5-minute, `adjustment=all` (splits, dividends, spin-offs).
* **India (12):** ETFs NIFTYBEES, BANKBEES; plus the ten largest Nifty 50 weights at the start of the free
  60-minute history (Nov 2023, from the NSE factsheet as recalled — an approximation, disclosed): HDFCBANK,
  RELIANCE, ICICIBANK, INFY, ITC, LT, TCS, AXISBANK, KOTAKBANK, BHARTIARTL. Bars: Yahoo 60-minute
  (unadjusted) plus Yahoo daily dividend/split events.

## 4. Windows (dev = bug-finding only; holdout = the evaluation, run once)

* **U.S. dev:** sessions 2016-01-04 → 2022-12-30. **U.S. holdout:** 2023-01-03 → 2026-11-12.
* **India dev:** first session with data (≈2023-11-29) → 2025-05-30. **India holdout:** 2025-06-02 → 2026-11-12.
* Nothing is tuned: every parameter is fixed in §6. The dev window is used only to check that the code runs
  and to find bugs; it is run on data **truncated at the dev end**. Any rule/parameter change after the
  first dev run is a new trial and is disclosed. The holdout is run once.
* Rolling statistics (20-session σ) may use sessions before the window start (they are in the past).
* **What has been seen before (disclosure):** no intraday backtest has been run in this repository.
  Daily SPY and NIFTYBEES data for these years were used by earlier studies, so their buy-and-hold results
  are known. The researcher knows the literature: Gao, Han, Li & Zhou (2018, SPY 1993–2013) intraday momentum;
  Baltussen, Da, Lammers & Martens (2021) confirming it across futures; Crabel (1990) opening-range breakout;
  Zarattini & Aziz (2023) reporting a profitable 5-minute ORB on QQQ for 2016–2023, which overlaps the U.S. dev
  window. These rules are textbook designs, not mined from this data.

## 5. Bars, sessions and timing (no look-ahead)

* Bars are labelled by **start time** in exchange-local time (ET for U.S., IST for India); a bar's close is
  known only at its end. **Every signal is computed from completed bars and filled at the open of the next
  bar.** All conversions use UTC epoch timestamps → `America/New_York` / `Asia/Kolkata` (DST handled by tz).
* Sessions come from the repository's exchange calendars (`trading_system.data.calendars`): U.S. NYSE rules
  incl. 13:00 early closes; NSE official holiday lists. U.S. early-close sessions are traded with the same
  rules relative to the actual close. India special sessions (Muhurat, any non-09:15–15:30 hours) and any
  U.S. session with other hours are **skipped** (flat, return 0).
* **Fail closed:** an instrument-session is traded only if every expected bar (U.S. 78 regular / 42
  early-close five-minute bars; India 7 hourly bars 09:15…15:15) is present with finite, positive OHLC.
  Otherwise that sleeve is flat that day and the session is counted as missing. Rules needing the previous
  close also require the previous calendar session to be complete for that instrument.
* **Exit point (end of day):** U.S. = close of the last 5-minute bar (≈16:00/13:00, executable as a
  market-on-close order). India = **open of the 15:15 bar** (15:15 IST), before brokers' intraday (MIS)
  auto square-off at ~15:20–15:25. Positions are never held overnight.
* **Previous close (reference):** close of the previous session's last bar (U.S. ≈16:00; India ≈15:29).
* **Entry window:** after the opening range; the last entry fill is 60 minutes before the exit point
  (U.S.: signal bars 10:00…14:55 → fills 10:05…15:00 on a regular day; India: signal bars 10:15…13:15 →
  fills 11:15…14:15). Exit signals are checked on bar closes and filled at the next bar open (or at the exit
  point if that comes first). **At most one entry per instrument per day.**
* **India corporate actions (bars are unadjusted):** rules that use the previous close (S2, S4) skip an
  instrument-session if it is a Yahoo dividend or split ex-date, if |open/previous close − 1| > 8% (treated as
  an unadjusted event or data error), or if it is a known demerger date (ITC → ITC Hotels, 2025-01-06).
  U.S. bars are fully adjusted, so no such skip is needed.

## 6. Strategies (4 designs × 2 markets = 8 trials; all parameters fixed now)

OR = opening range = U.S. first 30 minutes (bars 09:30…09:55), India first hour (the 09:15 bar).
σ_oc = sample stdev of the instrument's previous 20 complete sessions' open→exit-point returns;
σ_gap = sample stdev of the previous 20 complete sessions' gaps (open / previous close − 1); in India, gaps of
sessions skipped for corporate actions (§5) are excluded from this history (they are not real gaps).

* **S1 Opening-range breakout (Crabel).** ORH/ORL = max high / min low of the OR bars. On the first
  entry-window bar whose close > ORH → long; close < ORL → short (next bar open). Stop: long exits when a bar
  closes < ORL, short when a bar closes > ORH (next bar open). Otherwise exit at the exit point.
* **S2 Intraday momentum (Gao, Han, Li & Zhou 2018).** r1 = close of the last OR bar (U.S. 10:00, India
  10:15) / previous close − 1. Position sign(r1) (flat if 0) held over the last period: U.S. from the open of
  the bar starting 30 minutes before the close to the close (last 30 minutes); India from the open of the
  14:15 bar to the exit point (last 60 minutes — the finest free granularity).
* **S3 VWAP mean reversion.** VWAP_t = Σ typical·volume / Σ volume over the session's bars up to t
  (typical = (H+L+C)/3). k = 0.5·σ_oc. On the first entry-window bar with close < VWAP·(1−k) → long; close >
  VWAP·(1+k) → short. Exit when a bar closes back at/through VWAP (long: close ≥ VWAP; short: close ≤ VWAP),
  else at the exit point. Needs 20 prior complete sessions and positive cumulative volume.
* **S4 Overnight-gap fade.** gap = first bar open / previous close − 1. If |gap| > 1.0·σ_gap, trade against the
  gap (gap up → short, gap down → long) at the **open of the second bar** (U.S. 09:35; India 10:15 — the gap is
  only known after the opening print). Exit when a bar closes at/through the previous close (gap filled),
  else at the exit point. Needs 20 prior gaps.

## 7. Portfolio, capital and costs (costs are mandatory; results gross and net)

* One account per strategy × market: **India INR 10,00,000; U.S. USD 100,000**, unlevered. Each session the
  equity is split into 12 equal sleeves (one per instrument); a sleeve trades its full notional or is flat.
  Daily return = Σ sleeve P&L / start-of-day equity; equity compounds. No overnight positions; idle cash earns
  nothing (intraday Sharpe is not reduced by a risk-free rate; benchmarks use the same convention).
* **India intraday equity costs, per order of value V (Zerodha-style, current tariffs applied to the whole
  window):** brokerage min(INR 20, 0.03%·V); STT 0.025%·V on the sell order; NSE transaction charge
  0.00297%·V (both orders); SEBI fee INR 10/crore = 0.0001%·V (both); stamp duty 0.003%·V on the buy order;
  GST 18% on (brokerage + transaction charge + SEBI fee); **slippage 3 bp of V per order** (half-spread +
  impact). A short sale's sell order is the entry.
* **U.S. costs, per order:** commission USD 0 (Alpaca/zero-commission brokers); SEC Section 31 fee
  USD 27.80 per million on sell orders; FINRA TAF USD 0.000166 per share sold, max USD 8.30 per order (shares
  = V / price); **slippage 1 bp per order for SPY/QQQ, 2 bp for single stocks.** Intraday shorts pay no borrow
  fee (no overnight position). Fee rates are the current ones applied to the whole window.
* **Cost sensitivity:** results at cost multiples 0 (gross), 0.5, 1 (base), 2, 3; break-even multiple
  m* = mean daily gross P&L / mean daily cost; break-even round-trip cost (bp) = mean gross return per trade.

## 8. Benchmark and metrics

Benchmark: **buy-and-hold NIFTYBEES (India) / SPY (U.S.)** total return over exactly the same sessions
(Yahoo daily adjusted close / Alpaca daily `adjustment=all` close; one purchase, no further costs).
Per strategy × market × window, gross and net: per-day mean (bp), CAGR, annualised volatility, Sharpe
(daily mean / stdev × √252), max drawdown, hit rate (share of round trips with positive net P&L), trades/day
(round trips per session, whole universe), turnover (traded notional / equity per session, both sides),
cost drag (gross CAGR − net CAGR, and mean daily cost in bp), break-even cost multiple, and **DSR**.
Also reported as diagnostics only (never eligible for the decision): the ETF-only sub-universe and the full
window (dev + holdout).

## 9. Deflated Sharpe Ratio trial count

Prior documented specifications: **106** (honest-test/README.md, through India momentum v2). New: S1–S4 × U.S.
and India = **8**. **Total = 114.** Gross/net, cost multiples, windows and diagnostics are evaluations of the
same 8 designs, not extra trials. DSR is computed on net daily returns with Bailey & López de Prado's formula
(`momentum_portfolio.deflated_sharpe_ratio`); trial-Sharpe dispersion = max(empirical stdev of the 8 trials'
daily net Sharpes in their holdouts, 0.0144 daily as in earlier rounds). The DSR is approximate (correlated
trials; unknown search before this repository).

## 10. Decision rule (holdout, net of base costs; all must hold)

A strategy × market **passes** if on its holdout:

* (a) net CAGR > 0 **and** net Sharpe ≥ the buy-and-hold benchmark's Sharpe on the same sessions;
* (b) DSR (114 trials) ≥ 0.90;
* (c) break-even cost multiple m* ≥ 2 (it survives doubled costs);
* (d) consistency (not evidence): net Sharpe > 0 on the dev window.

A pass would justify **only a forward paper test** (no real money); the user decides. If nothing passes, the
conclusion is: do not trade these intraday rules; buy-and-hold remains the comparison.

## 11. Protocol

1. Download (`intraday_data.py --download`) and bar-completeness audit (`--audit`) — done before this file.
2. Commit this file.
3. `intraday_research.py --stage dev`: runs only on data truncated at each market's dev end (bug-finding).
4. `intraday_research.py --stage holdout`: once. It refuses to run without this file committed, records Git
   HEAD and a code hash in `run_log.json`, and checks that the dev-window daily returns from the full-data
   run equal those from the truncated run (a look-ahead test).
5. Independent GPT-6.1 Sol review (look-ahead, timestamps/time zones, cost maths, statistics). Bugs it finds
   are fixed and the run repeated; every rerun and its reason are disclosed. **No parameter, threshold,
   strategy or window may change after the first holdout run.**

## 12. Known limitations (stated in advance)

Free data only; India 60-minute bars make every Indian rule coarse and the Indian sample short; Yahoo intraday
bars are unadjusted and its corporate-action events may be incomplete; the India universe weights are
recalled, not downloaded; bar-open fills assume execution at the first trade of the bar plus fixed slippage,
with no queue position, market impact model, circuit limits, or partial fills; current tariffs are applied
to the past; U.S. stock universe is 10 mega-caps chosen at 2015-12-31; DSR is approximate. Nothing here is
investment advice.
