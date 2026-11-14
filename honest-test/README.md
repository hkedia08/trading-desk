# Honest Nifty direction test

`honest_test.py` compares 31 simple rules on historical data, selecting rules
using 2011–2022 only and reporting their results on 2023–2026 data.

`ml_test.py` uses a small regularized logistic model with price and volatility
features. It chooses regularization on a 2018–2022 validation period, fits on
data through 2022, then evaluates the next-session open-to-open direction on
later data from 2023 onward. It uses NumPy and pandas from the parent
`.venv`; no additional ML package is needed.

These two Nifty-only scripts use saved Yahoo history, whose session calendar
has discrepancies against official exchange data. Their 2023–2026 results
have already been examined and are not a fresh independent research holdout.

Run both scripts from this folder:

```powershell
..\.venv\Scripts\python.exe -B honest_test.py
..\.venv\Scripts\python.exe -B ml_test.py
```

The outputs are historical experiments, not predictions or investment advice.
The model's 60/40 probability filter should not be read as a reliable
confidence measure; its test sample is very small.

## Across the 25 previously explored indexes

`collect_all_index_history.py` caches the official NSE daily reports for the
sessions present in the saved BSE Sensex history. It verifies report dates,
index names and checksums; it does not invent missing observations. The saved
BSE CSV and the original 45 NSE reports must remain available.
If an index lacks complete OHLC data in earlier reports, the comparison uses
only the uninterrupted complete history after its last unusable session.

`compare_all_index_ml.py` fits one logistic model on Nifty 50 history before
2023, chooses regularization using 2021–2022 data, and applies that unchanged
model to the 25 indexes. Labels crossing the training or validation boundary
are excluded. The test target is the open-to-open movement starting at the
next session's open. Results, coverage, daily predictions and source checksums
are saved in `all-index-ml`.

This is not a new independent research holdout: the 2023–2026 period has
already been inspected for Nifty 50. The indexes overlap heavily, and neither
index levels nor their price-index returns are directly tradable investment
results. Tests assume a 0.05% fee per side but omit taxes, slippage, dividends
and tracking differences.

```powershell
..\.venv\Scripts\python.exe -B collect_all_index_history.py
..\.venv\Scripts\python.exe -B compare_all_index_ml.py
```

## Corrected trend test and pretrained model (2023 – Nov 2026, 25 indexes)

`pro_style_v2.py` corrects the first trend test: equity starts at 1, holdings
drift with prices, and costs apply only to actual trades. It also compares the
strategy with buy and hold, a cash/index mix with the same average exposure
(chosen after the fact, so it is only a benchmark), and volatility targeting
without trend. Median results: trend Sharpe 0.55, mix 0.71, buy and hold 0.74.
Trend beat the mix on Sharpe for only 7 of 25 indexes, so its smaller drawdowns
come mainly from holding less of the index.

`foundation_model_test.py` uses `amazon/chronos-bolt-small` without training it
on these data to forecast the next close. Median direction accuracy was 52.16%,
compared with 53.94% for always predicting "up"; it beat that baseline on 0 of
25 indexes. Median Sharpe was 0.19, compared with 0.74 for buy and hold. The
model may have seen similar market series during pre-training.

```powershell
..\.venv\Scripts\python.exe -m pytest -q test_pro_style_v2.py
..\.venv\Scripts\python.exe -B pro_style_v2.py
..\.venv\Scripts\python.exe -B foundation_model_test.py
```

## Fixed 200-session trend model

`compare_trend_model.py` compares the original strict 5/20-day moving-average
crossover with a simple, fixed long-only regime: hold the index while its close
is above its 200-session simple moving average; otherwise hold cash. This is a
standard trend-filter rule, not a parameter search against the November 2026
result. All three paper accounts start at the first valid 200-session signal
date for each index. A close-time signal trades at the next session's open.
Fractional units are funded only from available cash, with a 0.05% fee on each
buy and sell and no leverage. Any remaining holding is sold at the last
session's open.

Run the evaluation and focused accounting tests from this folder:

```powershell
..\.venv\Scripts\python.exe -B compare_trend_model.py
..\.venv\Scripts\python.exe -m pytest -q test_compare_trend_model.py
```

The cached official history covers 25 previously explored indexes from 2019
through 5 November 2026. In this already-inspected sample, the 200-session
rule's median cumulative return was 68.55% versus 54.59% for the 5/20 crossover
and 116.87% for buy-and-hold; it beat the crossover on 20/25 indexes, but
buy-and-hold on only 2/25. Median maximum drawdown was -24.57% for the trend
rule versus -38.09% for buy-and-hold. These comparisons show a return/drawdown
trade-off, not a guarantee or proof of a profitable edge. The indexes overlap,
are not directly tradable assets, and reported results omit taxes, slippage,
spreads, dividends, fund fees, and tracking differences. Outputs are saved in
`trend-model-comparison`; they are not a fresh holdout or investment advice.

As of 6 November 2026, the latest official daily files available to this
workspace are dated 5 November: the NSE 6 November report returned 404 and the
BSE Sensex 6 November daily endpoint returned an empty response. Therefore no
unseen post-backtest session or forward return is available yet. The evaluation
script also writes `latest_signals.csv`, showing the 5 November close targets
and any action to take at the next available open in a paper-only test. That
action is a readiness signal, not a filled trade or a performance result.

## Daily paper signals: Nifty 50, SPY, and QQQ

Run after each market close to fetch public Yahoo Finance daily OHLC data and
print the latest completed close's paper-only signal:

```powershell
..\.venv\Scripts\python.exe -B paper_signals.py
```

The fixed rule is the existing 200-session SMA regime: target a long position
when the close is above its 200-session average, otherwise target cash. The
50-session average is included as context only; it is not an extra filter.
The signal uses that session's close and any hypothetical trade fills at the
next session's open. Open positions use fractional units, cash only, and the
existing 0.05% fee assumption per side. The append-only
`paper-signal-ledger.csv` records the close signal, next-open hypothetical
fills, units, cash, marked equity, and cumulative P&L in INR for the Nifty
index-point proxy and USD for each ETF. Re-running on the same close does not
duplicate a ledger row.

U.S. regular hours are 9:30 a.m.–4:00 p.m. New York time (8:00 p.m.–2:30 a.m.
IST after the 2026 daylight-saving transition). If run before that market's
close, the script excludes its unfinished daily candle and labels the latest
completed close. Run again after the U.S. close to capture its completed
session. The Nifty 50 index is not itself directly tradable; SPY and QQQ are
funds, and these records are not orders. Yahoo Finance is a free,
unauthenticated data source and can be delayed, corrected, or unavailable; a
failed fetch is reported without fabricating a signal.

This is forward paper tracking, not evidence of an edge. Existing historical
tests did not establish a reliable advantage over buy-and-hold. The simple
rule can whipsaw, and this simulation excludes taxes, slippage, bid-ask
spreads, dividends, and tracking differences.

Run the focused logic and no-look-ahead tests:

```powershell
..\.venv\Scripts\python.exe -m unittest -v test_paper_signals.py
```

## Whole-U.S.-market common-stock breadth scan

The separate `us_market_scan.py` scans common-share candidates from the
official Nasdaq Trader Nasdaq, NYSE, and NYSE American symbol directories.
It excludes test issues, ETFs/NextShares, special-dollar preferred-series
symbols, and security names indicating warrants, rights, units, preferreds,
debt, funds, or trusts. It does not scan
NYSE Arca, OTC markets, funds, or non-U.S. listings. Free Yahoo Finance
daily OHLCV history is used for the indicators; the directory source does not
include sectors, so the report explicitly leaves sector breadth unavailable.

Run after the U.S. close (PowerShell, from this `honest-test` folder):

```powershell
..\.venv\Scripts\python.exe -B us_market_scan.py
```

By default the scanner processes the full official common-stock candidate
universe in batches of 100 using four workers, with bounded retries/backoff
and a brief pause between batches. On this machine the initial full download
took about 8.5 minutes for roughly 5,500 candidates; network conditions and
provider throttling can change the runtime. A cached same-session refresh
took about 3.3 minutes, including local cache decoding. Exact runtime, request
count, cache hits, and failures are recorded in the summary.
To smoke-test a small subset or override concurrency, use
`--limit 20` or `--workers 2`. `--refresh` bypasses cached history. Daily
bars are cached individually in the ignored
`.us-market-scan-cache` folder, so an interrupted run resumes from successful
same-session cache entries; failed symbols are listed and retried on a later
run.

The scan writes a ranked CSV of all successfully scanned candidates and a
separate failed-symbol CSV under `us-market-scan`. The ranking includes close,
50- and 200-session averages, distance from SMA200, 20-session average dollar
volume, and the `BUY`/`CASH` target. Each row is marked as a research screen,
not a recommendation. `breadth_summary_<date>.json` reports directory
exclusions, data failures, insufficient histories, each liquidity-filter
stage, and eligible-stock breadth counts/percentage above SMA200. The
disclosed filter requires a close of at least $5 and 20-session average
close-times-volume of at least $1,000,000. Sector breakdown is unavailable
from the chosen free official listings.

The same fixed rule is used: a close above the 200-session SMA means a
paper `BUY` target for the next open; otherwise the target is `CASH`. No
per-stock positions are tracked and this universe is not added to the
individual paper ledger. The existing Nifty 50, SPY, and QQQ ledger remains
separate. During U.S. standard time the close is 2:30 a.m. IST; during
daylight time it is 1:30 a.m. IST. The scan discards the unfinished daily bar
before the regular-session close.

Run its filtering and no-look-ahead tests:

```powershell
..\.venv\Scripts\python.exe -m unittest -v test_us_market_scan.py
```

Yahoo Finance is an unofficial free data feed; coverage, freshness, and
availability can vary. A failed symbol is reported rather than silently
dropped. The 200-session trend rule has no proven edge over buy-and-hold; scan
rank is not a buy recommendation. These are paper signals only, with
hypothetical next-open fills and an assumed 0.05% fee per side, not broker
orders. Taxes, spreads, slippage, dividends, corporate-action handling and
other market frictions can materially change results.

## Indian whole-market and portfolio specification (7 November 2026, before evaluation)

Paper-only research in this same folder. The existing Nifty 50 signal and
`paper-signal-ledger.csv` will not be changed. No broker, login, paid data,
orders, ML, commit or push.

The daily scanner uses the official NSE `EQUITY_L.csv`, permits only main-board
EQ/BE common-company ISINs (`INE`), removes the official ETF list plus
debt/preference/rights/REIT/InvIT names and non-EQ/BE SME series. Require price
>= INR50, all 20 latest validated bhavcopy traded-value observations, median
actual traded value >= INR5 crore, and 200 closes. Price-only SMA200 gives
BUY/CASH target, SMA50 context; the ranked output is not a recommendation.
Current Nifty500 official industry membership supplies partial industry
coverage; uncovered names remain explicitly unavailable. Report wrong-date
archives, absent/stale histories and fetch failures. Free Yahoo `.NS` history
supplies prior split-adjusted prices; the latest completed official close
supplies today's price. Overlapping official/Yahoo latest close differences
>1% are excluded and reported.

Three fixed designs, each run once on adjusted total-return-proxy and
price-only prices, ending **2026-11-05** for consistency with existing research:

Before any completed performance report, coverage checks found that
LIQUIDBEES Yahoo volume is zero/intermittent in 149 historical monthly windows;
the earlier apparent start would silently carry old positions through years
without rebalancing. Reject that as a clean long-history test. Use the longest
contiguous cash-ETF eligible monthly **tail through the cutoff** and align all
common comparisons to its first next-open fill, never choose dates by returns.
The original 2022-12-01 is a lower bound, not permission to ignore failed
liquidity gates. Reinitialize stock buffer holdings at the actual aligned
first investment. The selection, weights, cost rates and hurdle rules remain
unchanged. Earlier nominal ETF prices are retained as coverage evidence, not
passed off as a clean 2009-onward dual-momentum backtest.

Benchmark reconciliation also exposed Yahoo's zero-volume flat-price bar
on 2026-01-15, an official NSE trading holiday for Maharashtra municipal
elections ([NSE CMTR72260](https://nsearchives.nseindia.com/content/circulars/CMTR72260.pdf)).
Reject this date across Indian histories before any indicators or fills.
Do not add a fake session to complete an index reference or forward-fill a
missing benchmark. The preliminary pre-calendar-fix comparison is preserved
separately; the final evaluation uses the same designs on corrected session data.

1. Liquid-stock momentum: at each monthly close, top 200 current NSE common
   equities by prior 63-session mean close-times-volume (a traded-value
   **proxy**, not historical market capitalization), price >= INR50.
   Require 253 complete closes, 63-return annualized volatility <=80%, and
   no unresolved >50% positive / >60% negative close jump in the 252-return
   lookback. Rank 12-1 momentum: close t-21 / close t-252 - 1.
   Hold 30 equal 1/30 target allocations, retaining eligible incumbents
   ranked <=60; vacancies go to highest remaining ranks. Monthly next-open
   fills, fully invested targets, no volatility target/regime/stop.
   Missing allocations stay cash. Common evaluation starts at the first
   executable monthly open on/after 2022-12-01 with sufficient warmup.
2. Monthly actual account targets: 80% NIFTYBEES plus 20% design 1;
   do not average independently compounded equity curves.
3. ETF dual momentum: NIFTYBEES, BANKBEES, JUNIORBEES, ITBEES, PSUBNKBEES,
   PHARMABEES, MON100 and GOLDBEES compete. Top three 12-1 momentum values
   strictly above LIQUIDBEES, one-third each; unfilled slots LIQUIDBEES.
   GOLDBEES competes normally, not a hindsight-selected fallback.
   All assets require 253 actual closes, trailing 20-session median
   close-times-volume >= INR1 crore and no unresolved jumps in the lookback.
   LIQUIDBEES must meet the same data/liquidity checks; otherwise skip that
   rebalance and report it rather than invent a cash return.
   Universe expands only after official listing/provider availability plus
   warmup. Evaluate both the common stock window and longest available clean
   daily-history window; dates are availability-determined, not optimized.

Signals use completed closes, fills next session's open, no leverage.
Ranking/volatility/returns use one consistent basis per account; liquidity and
absolute price filters always use split-adjusted raw close/volume.
Adjusted open = raw open * adjusted-close/raw-close is a dividend-reinvestment
**proxy**, not audited executable prices or a dividend-unit ledger.
LIQUIDBEES distributes dividend units; do not call its flat nominal price a
zero-return cash fund, or claim Yahoo's adjustment is independently verified.
Stock universe is current-listing survivorship-biased; splits/bonuses matched
to source corporate-action ratios can be corrected; other jumps are dated,
audited and excluded, not silently repaired or permanently blacklisted.

Benchmarks: NIFTYBEES on both bases (free total-return proxy instead of
unverified official TRI), official Nifty200 and Nifty200 Momentum30
**price-index references**, if validated public archives cover the period.
Do not relabel price indexes as TRI or directly investable securities.
Report references separately with zero execution costs and explicit basis,
never compare their price returns as if total returns.

Current-rate cost sensitivity fixed before running: zero retail delivery
brokerage; equity STT 0.1% each side; domestic-equity ETF STT zero buy,
0.001% sell; gold/liquid/international MON100 no STT. Delivery stamp duty
0.015% buy. NSE transaction charge 0.00307%, SEBI INR10/crore, IPFT
INR0.01/crore, GST 18% on brokerage/exchange/SEBI/IPFT/DP charges.
DP INR13 + GST per sold symbol/day, LIQUIDBEES INR9.50 + GST.
Estimated extra spread/slippage: stocks 5/10/25/50 bp per side by prior
20-session ADV >= INR100/25/5 crore/otherwise; ETFs 10 bp per side.
If an exiting holding has no complete prior ADV20, use the conservative
50 bp stock tier and explicitly annotate that fill; never use future volume
or silently assign a cheap large-cap rate.
These slippage assumptions are not exchange tariffs. Costs use INR10 lakh
initial theoretical fractional-unit accounts, not real demat fills.
Current rates applied throughout are a disclosed sensitivity, not a historical
contract-note reconstruction; old stamp/transaction/DP schedules differed.

Sources checked 7 November 2026:
[NSE statutory levies](https://www.nse.in/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies),
[Zerodha current charges](https://zerodha.com/charges/),
[ETF STT](https://support.zerodha.com/category/account-opening/resident-individual/ri-charges/articles/stt-etfs),
[LiquidBeES charges](https://support.zerodha.com/category/account-opening/resident-individual/ri-charges/articles/what-are-the-charges-for-trading-in-liquidbees),
[LiquidBeES dividend-unit taxation](https://support.zerodha.com/category/console/reports/taxation/articles/dividends-on-liquid-etfs-and-liquid-bees).
The general current charges page lists 0.00307% NSE; the liquid support article
still lists 0.00297%. Use the higher current general rate consistently and
disclose the discrepancy, not selectively choose cheaper rates.

Capital-gains tax remains **outside** pre-capital-gains performance. A separate
illustrative equity FIFO realized-gain sensitivity uses present 20% STCG,
12.5% LTCG above INR1.25 lakh per financial year and 4% cess, with long term
>12 months; no surcharge, basic-exemption adjustment or loss carry-forward.
Non-equity ETF taxation and dividend-unit income depend on acquisition dates/
tax slabs and will not be misclassified as domestic equity. Such accounts
will report tax estimation unavailable rather than false precision.
[Ministry of Finance capital-gains announcement](https://pib.gov.in/PressReleaseIframePage.aspx?PRID=2035596).

DSR will conservatively count prior **documented specifications**, not just
these six basis evaluations: 31 earlier Nifty rules, 5 single-index logistic
settings/thresholds, 4 official-index logistic candidates, 1 pro-style,
3 pro-style-v2, 1 foundation model, 5 Indian walk-forward active rules,
2 earlier official trend comparison rules, 5 archived U.S. ETF active rules,
and the 11 recent U.S. momentum specifications, plus 6 new = **74**.
Repeated instruments/annual windows are correlated evaluations, not counted
as independent designs. This is a documented lower bound, not a claim that
unrecorded historical searches are known. No ML is run in this task.
DSR is approximate (correlated/previously inspected variants, survivor bias,
mixed samples, no serial-correlation correction); no proven edge asserted.

Run from this `honest-test` folder:

```powershell
..\.venv\Scripts\python.exe -B india_market_scan.py
..\.venv\Scripts\python.exe -B india_momentum.py
..\.venv\Scripts\python.exe -B -m pytest -q test_india_market.py
```

The daily scan can use `--limit 20` for a clearly labeled small-scope check,
`--workers 2` to reduce load, or `--refresh` for an explicit new fetch.
Four workers, batches of 100, bounded retries and pauses; successful histories
and public archive snapshots are cached in Git-ignored `.india-market-cache`.
NSE 403/429 denies stop archive collection; no anti-bot bypass or login is
attempted. Archive 404s and stale wrong-date responses are disclosed.
Daily scan checks calendar dates including completed weekend special sessions;
on the current weekend it conservatively excludes today's possible special
session. Normal market close is 15:30 IST. The scanner never modifies the
Nifty ledger. `india-market-scan` saves dated breadth JSON, ranked CSV and
explicit failed/missing-symbol CSV.

`india-momentum` saves paired-basis comparison, detailed annual chronological
metrics, each daily account/trade ledger, source provenance and hashes,
monthly stock/ETF eligibility, latest research targets, unresolved-jump audit,
reference failures and separate capital-gains sensitivity. Re-running the
experiment refreshes those generated outputs; it does not turn them into
real trades or an independently unseen test.

### Indian results (verified exchange calendar, frozen through 5 November 2026)

The final evaluation used 2,594 stock histories and nine ETF histories,
with zero download failures. All comparisons cover **2023-07-03 to
2026-11-05**, 825 scored sessions. The requested longer ETF comparison has
the same dates: earlier LIQUIDBEES liquidity is not sufficiently reliable.
Its 149 ineligible monthly windows and 1,236 nonpositive historical opening
prices across the ETF source segments are retained in the source audit,
not used to fabricate fills. Old ETF data mostly starts in January 2009,
not inception; ITBEES and PHARMABEES join after their own warmups.
The final cached portfolio run took 160.78 seconds. Earlier checks populated
the caches, so this is not a cold-download runtime.

Accounts start at INR10 lakh; returns are after the modeled trading costs
but **before capital-gains taxes**. `TR` is Yahoo's adjusted total-return
proxy, not verified dividend-unit accounting; `P` is price-only.
Ranking and volatility use the chosen basis, so changing basis changes
holdings and can make the price-only account outperform the adjusted one.
CAGR and turnover use 252 sessions/year. Turnover includes the initial
purchase; no terminal liquidation is assumed. ETF gross exposure includes
gold, international equity and LIQUIDBEES, not just domestic equity risk.

| Portfolio | Basis | Return | CAGR | Sharpe | Max DD | Avg gross exposure | Turnover/year | Costs, INR | DSR, 74 trials |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Liquid-stock momentum | TR | 145.76% | 31.61% | 1.185 | -32.47% | 99.91% | 5.33x | 67,476 | 84.1% |
| Core 80 / satellite 20 | TR | 48.88% | 12.93% | 0.966 | -17.92% | 99.98% | 1.42x | 20,938 | 73.7% |
| ETF dual momentum | TR | 72.00% | 18.02% | 1.100 | -21.58% | 100.00% | 4.31x | 22,702 | 80.6% |
| NIFTYBEES buy-and-hold | TR | 30.72% | 8.53% | 0.747 | -15.23% | 100.00% | 0.31x | 1,186 | -- |
| Liquid-stock momentum | P | 154.53% | 33.03% | 1.230 | -32.15% | 99.91% | 5.25x | 66,147 | 85.9% |
| Core 80 / satellite 20 | P | 49.90% | 13.16% | 0.983 | -17.86% | 99.98% | 1.41x | 20,765 | 74.7% |
| ETF dual momentum | P | 77.66% | 19.19% | 1.160 | -21.58% | 100.00% | 4.12x | 21,744 | 83.3% |
| NIFTYBEES buy-and-hold | P | 30.72% | 8.53% | 0.747 | -15.23% | 100.00% | 0.31x | 1,186 | -- |
| Official Nifty200 reference | P index | 38.63% | 10.49% | 0.788 | -18.08% | 100.00% | 0.00x | 0 | -- |
| Official Nifty200 Momentum30 reference | P index | 40.15% | 10.86% | 0.631 | -31.79% | 100.00% | 0.00x | 0 | -- |

Official index rows are **close-to-close references**, starting from the
previous session's close, not next-open investable accounts or TRI benchmarks.
Their zero costs are not a claim that an index product can be traded for free.
The identical common/long ETF rows remain in the CSV for coverage transparency
but are not extra independent trials. Older U.S. tables preserve the trial
count known at that run; the new Indian DSR counts 74 documented specifications.

The stocks look stronger than NIFTYBEES here, but their drawdown exceeds
32%, versus 15% for the benchmark. They are liquidity-selected survivors,
not verified point-in-time large caps; historical delisted names, absolute
pre-split share prices and independently validated corporate actions are
missing. The audit flags 142 dated unresolved-jump rows across both price
bases and excludes affected lookbacks, not entire names forever.
Filtering does not certify the remaining prices or establish an edge.
DSR uses dispersion from six Indian and eight earlier U.S. short-window
accounts because older daily returns are unavailable. Correlation, mixed
samples, serial dependence and the incomplete historical search record
make it approximate, not a confidence guarantee or buy recommendation.

Annual chronological metrics are saved in `annual_walk_forward.csv`.
Adjusted stock returns were +51.89% in partial 2023, +37.09% in 2024,
+0.57% in 2025 and +17.36% in partial 2026. Core/satellite returned -1.21%
in partial 2026, versus NIFTYBEES -5.40%; ETF momentum returned +8.23%.
These are calendar slices of an already-inspected continuous account, not
independent untouched holdouts. A fixed strategy doing well in this short,
survivorship-biased sample is not proof of reliable forward performance.

Separate FIFO realized-gain sensitivities estimate INR198,045 for the
price-only stock account and INR31,731 for price-only core/satellite.
They exclude terminal unrealized gains, fee deductions, historical tax
schedules and tax-payment cash drag; do not subtract them from terminal
NAV and call that an after-tax backtest. Long-term capital losses cannot
offset short-term gains. ETF/non-equity and adjusted-unit tax estimates
are explicitly unavailable rather than assigned incorrect equity rates.

The **6 November 2026 completed-close** daily scan took 100.98 seconds
with populated caches (initial collection: 304.69 seconds). Universe stages:
2,630 official rows; 33 non-EQ/BE and three non-common/ETF exclusions;
2,594 candidates/histories; 2,586 latest-bhavcopy rows; 2,042 price-pass;
971 price/liquidity-pass; **892 eligible**, with **477 BUY, 415 CASH,
53.48% above SMA200**. Eight missing latest EQ/BE rows are named in
`failures_2026-11-06.csv`: ELCIDIN, KALYANI, KICL, MASKINVEST, MPDL,
NIRAJISPAT, SAB and WILLAMAGOR. Industry coverage among eligible names
is 468 known and 424 explicitly unavailable; do not infer missing sectors.
The ranked output is a breadth rule scan, not a whole-market position ledger.

All 2,603 decoded-history hashes, 6,376 next-open fills and exact cost
components reconcile to the saved snapshots and accounts. No leverage,
negative cash, stale held-close marks or missing-liquidity fills occurred
in the final evaluation; the saved annual accounting also reconciles.
The combined 69-test suite covers exclusions, costs, buffers, switching,
tax netting, official-calendar/no-look-ahead behavior and report integration.
These establish internal consistency, not independent market-data truth.
The existing Nifty daily signal/ledger is unchanged; no broker, commit or push.
The superseded `pre-calendar-fix` outputs are retained, not final results.

Regenerate annual and tax reports from saved accounts without fetching data,
executing designs again or adding trials:

```powershell
..\.venv\Scripts\python.exe -B india_momentum.py --reports-only
```

## Frozen Indian forward paper test

`india_forward_paper.py` starts two independent INR10 lakh accounts for the
**unchanged adjusted-basis** buffered top-30 stock design and ETF dual-momentum
design above, plus an INR10 lakh NIFTYBEES buy-and-hold benchmark.
This is a 6-month review / 12-month observation plan, not a promise of return
or permission to tune a strategy midway. The core/satellite design is not
part of this forward test. Existing Nifty and U.S. ledgers are untouched.

V1 is preserved under `india-forward\versions` and marked superseded in
`india-forward\superseded.json`. It had no fills; a persistent Yahoo 404 for an
unheld symbol could abort the whole-universe scan. V2 keeps the frozen strategy,
costs, benchmarks and account sizes, but selects the top 200 liquidity
candidates from the latest 63 official NSE EQ/BE bhavcopies before requiring
adjusted Yahoo history for those candidates, existing holdings and ETFs. Its
liquidity rank uses median official traded value; it does not depend on Yahoo
volume for candidate selection. Failures for symbols outside that required set
are recorded in the dated scan output, report and version manifest without
blocking the ledgers. For a required-symbol failure, the runner checks the NSE
archive provider as a fallback; its only available history is unadjusted OHLCV
without corporate-action adjustments, so it is not compatible with this
ledger's frozen adjusted-return basis and is rejected rather than mixed in. The
run fails closed when Yahoo has no compatible history. The broader market scan
remains informational and records failed/missing symbols.

Initialize v2 once from the repository root:

```powershell
.\.venv\Scripts\python.exe -B .\honest-test\india_forward_paper.py --freeze --new-version
```

The V2 freeze records the actual IST timestamp, latest completed decision
close, all fixed design parameters, SHA-256 of canonical config plus the
complete local imported Python dependency tree, source provenance and data
issues, and future initial targets. It archives the source bytes in
`india-forward\versions\<version>\code`; the V1 version files and ledgers are
not modified. No historical positions or P&L are imported. All three accounts
enter at the same first verified next session's open **after the freeze**, using
targets persisted before that open. On 8 November 2026, **8 November is an
official Sunday Muhurat session**, not an ordinary weekend:
[NSE CMTR76941](https://nsearchives.nseindia.com/content/circulars/CMTR76941.pdf)
sets continuous trading open at 14:20 IST; this runner conservatively waits
until its 16:15 trade-modification cutoff before processing the completed
session. If frozen after that cutoff with the latest completed official data
still dated 6 November, the first hypothetical fill is Monday 9 November at
the next valid open; the runner persists the actual verified date and never
backdates a fill.

Daily execution, normally at **19:00 IST**, through the operational guard
also used by the session automation:

```powershell
.\.venv\Scripts\python.exe -B .\honest-test\india_forward_v2_guard.py
```

When a completed NSE session's official bhavcopy, or the provider close for
NIFTYBEES/held/pending names, isn't published yet, the guard returns
`waiting_for_data` with exit 0 and writes nothing (it opens the ledger
read-only). In every other case it delegates to the frozen runner unchanged,
so real errors still exit non-zero. The guard isn't part of the frozen
`code_sources`; the V2 (and V4) config/code hashes are unchanged and no new
version was needed. Readiness probes don't write data caches or calendar
snapshots either. The runner records only the current session, not backfills.
There is no V2 row for 10 Nov 2026: NSE's official calendar lists that date as
Diwali-Balipratipada, a trading holiday, not a missing trading session.

The frozen runner itself checks [NSE's official cash-market holiday API](https://www.nseindia.com/api/holiday-master?type=trading),
keeps hashed daily calendar snapshots, skips non-session/incomplete dates,
refreshes the batched NSE scan and Yahoo histories on completed trading days,
then atomically updates all three accounts. Unknown holiday-year coverage
stops with an explicit error rather than guessing. The known Muhurat override
is sourced, not inferred from Yahoo weekend bars; future unannounced special
sessions need official calendar verification, never fabricated bars.

Monthly target generation uses the **last official session close**, including
holiday/weekend effects, not merely the last calendar date. Initial stock
holdings start empty; later buffer retention uses actual saved holdings.
Stocks are ranked only within official common equities, never the competing
ETFs. The V2 top-200 selection uses point-in-time median NSE turnover across
63 completed sessions and price >= INR50; Yahoo adjusted history is only
required after that screen, for holdings, and for the ETFs. LIQUIDBEES must
pass the frozen eligibility checks; a failed monthly
ETF gate leaves that account unchanged and is reported, not replaced with a
new hindsight defensive asset. The buy-and-hold benchmark is not rebalanced.

Saved account marks chain the same Yahoo **adjusted-return proxy** from the
previous recorded mark. This handles later rescaling of historical adjusted
prices without rewriting previously recorded units or returns; it is
fractional synthetic total-return accounting, **not** a demat share/dividend
unit ledger. Next-open fills and closes use the same chained basis.
Costs use saved signal-day ADV20 and the existing exact Indian model; fixed
DP and asymmetric tariffs are included. Capital-gains taxes remain excluded.
Missing required opens/adjusted marks or >1% official/Yahoo disagreement
abort the entire account transaction and produce an explicit error.

SQLite `ledger.sqlite` is the transactional source of truth, with one unique
session key; `state.json`, daily/trade CSVs and reports are derived exports.
Reruns do not duplicate fills, rebalance fees or P&L, and can regenerate
exports after an interrupted write. A missed session does **not** create
retrospective orders: expired pending fills are canceled and disclosed.
Existing holdings are marked by chained returns across the gap. If the
initial common fill was missed, all three accounts remain cash until a new
close-based initial target fills at a future open. Pending targets cannot
be created after the open they claim to fill. Never manually edit SQLite
or append historical rows to make coverage appear complete.

Read `india-forward\reports\YYYY-MM-DD.md` for each day's equity, return,
excess versus NIFTYBEES in **percentage points**, drawdown, holdings count,
pending future weights and data issues. `india-forward\cumulative.csv` is
the active version's daily comparison. Each version preserves its own
`daily.csv`, `trades.csv`, `state.json`, manifest and report copies; the
initial freeze report honestly shows cash and no executed trades.
`india-forward\errors` contains explicit failed-run records.

Any config or imported implementation change refuses the current ledger.
An explicitly authorized change requires `--freeze --new-version`, which
creates new cash accounts/version files and preserves the old ones; it
never extends the old performance record with a changed design. Do not use
this flag merely to suppress a data outage or improve observed results.
There is no broker, credentials, commit or push involved.

The session automation should notify the coordinator **only** on a failure/
data problem, or a monthly rebalance signal day with a three-line equity
versus NIFTYBEES / drawdown / holdings-change summary. Routine successful
daily runs and weekend skips do not need coordination messages.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q .\honest-test\test_india_forward_paper.py
```

**Amendment 1 (14 November 2026, user-approved): catch-up for missed sessions; no refreeze.** Each run now processes every completed, unrecorded post-freeze session in date order (previously only the latest session; a gap was chained over and that row was lost). Each caught-up session uses only data as of its own close: the official bhavcopies ending that day, the listing snapshot saved that day (or a copy of the latest earlier one, never a later one), Yahoo histories truncated to that day, and no live market scan. An order saved before a missed session's open still fills at that historical open. A signal day reached only by catch-up is computed from that close, but its orders are timestamped when saved and fill at the first open after saving, never at a past open (disclosed in the day's issues). If two signal days fall inside one gap, the newer one supersedes the older unfilled targets (recorded as an issue). Any session whose data are incomplete (bhavcopy not published, a held/filled-target/NIFTYBEES bar missing, an ETF close missing on a signal day, or more than 10% of the top-200 closes missing on a signal day; missing provider bars are re-fetched once) returns `waiting_for_data`; nothing is written for it or any later session, and the next run retries. A session whose data never become available keeps the ledger waiting until reviewed; it is never skipped silently. **Limits (disclosed, not corrected):** Yahoo back-adjusts later splits into raw closes, so a split inside a gap can move a price filter (the 1% official-close check then fails closed); a catch-up across a year boundary fails closed until the calendar covers both years. The amendment is pinned in `AMENDMENTS` (only `india_forward_paper.py` may change, from its frozen hash), recorded once in the version `manifest.json` with the code archived under `amendments/1/code/`; config, accounts, ledger rows and strategy parameters are unchanged. `india_forward_v2_guard.py` accepts the amended hashes and still delegates to the runner.

*Catch-up safeguards (all three runners).* An amendment is accepted only if the resulting config+code digest and every file hash equal the reviewed destination pinned in `forward_amendment_pins.json` (a source file cannot contain its own hash), so any extra edit or config change is refused. A whole catch-up runs in one ledger transaction holding the write lock, so concurrent runs cannot interleave; an unexpected error rolls the whole run back. Orders created in a run are timestamped immediately before that commit and get the first open after it, however old the signal. A missing NIFTYBEES session bar is re-fetched once and then waits.

## Frozen U.S. forward paper test

`us_forward_paper.py` observes the existing **adjusted-basis** ETF
dual-momentum design and the monthly **80% SPY / 20% buffered stock
momentum** design, alongside SPY buy-and-hold. Each starts with USD100,000,
without importing historical P&L or positions. Stock selection is top 500
by 63-session dollar-volume proxy, price >= USD10, complete 253 closes,
63-return annualized volatility >0 and <=80%, dated unresolved-jump
exclusions, 12-1 momentum, top 50 with top-100 incumbent buffer. Satellite
targets are 0.4% per selected stock; insufficient selections leave their
allocation cash. SPY is 80%. No volatility target, stop or regime overlay
has been added to this design.

ETF candidates are SPY, QQQ, IWM, the 11 SPDR sectors, IEF and TLT, with
BIL as the momentum hurdle/fallback; top three strictly above BIL receive
one-third each, other slots BIL. Each requires its own 253-close warmup.
The core and satellite are rebalanced as one actual cash-funded account,
not an average of independently compounded curves. ETF costs are 5bp per
side; stock costs retain the existing prior-ADV20 5/10/25/50bp schedule.
Missing exit liquidity is explicitly assigned conservative 50bp, never
future volume. Fractional units and chained Yahoo dividend-adjusted
returns are synthetic paper accounting, not executable adjusted prices,
broker shares or verified cash-dividend accounting. Capital-gains tax is
not modeled; these designs still have no proven edge.

The initial version is **`20261107T160425-e3822d333a08`**, frozen at
**7 November 2026 16:04:25 IST**, with canonical config plus nine local
imported-code files SHA-256:
`e3822d333a08d2a5b08cd1831507c1b88956b8703193550af120d446d9b3d3b5`.
Source bytes and hashes are preserved in `us-forward\versions\<version>`.
No fills have occurred; all three accounts are cash. The decision close
is 6 November, and the first common future fill is pending for
**9 November 2026, 09:30 New York / 20:00 IST**. Initial ETF targets are
XLE, XLK and QQQ, one-third each; these are frozen paper targets, not
recommendations. The selected 50 satellite stocks are in version `state.json`.

Initialization used 5,469 official current common-stock candidates.
Thirty-five lack a latest usable raw history (including two no-valid-bar
errors); each is named in the frozen manifest/report, never silently
represented as scanned successfully. The available-history liquidity rank
is therefore not a verified complete point-in-time market universe.
All 500 selected liquidity candidates and 17 ETF histories were downloaded
on the adjusted basis: 493 complete stock lookbacks, 448 volatility/quality
passes, 50 selected. Those filter counts describe the top-500 pool, not
all price-pass names before the liquidity cut. All 517 decoded source
hashes are saved. Current listings omit delisted stocks; source corrections
and jump exclusions do not independently certify market data.

Run from the repository root:

```powershell
.\.venv\Scripts\python.exe -B .\honest-test\us_forward_paper.py
```

The existing **6-hourly IST** session automation runs **both** Indian and
U.S. forward commands independently, even if either fails. U.S. regular
close is 16:00 New York, **02:30 IST next day in winter / 01:30 in summer**;
the runner uses `America/New_York`, not a fixed UTC offset. At 19:00 IST
it normally records the preceding U.S. session, not the current unfinished
one. Until a post-freeze session has completed, it no-ops; weekends and
reruns never invent duplicate rows or fills.

The calendar is parsed from the [official NYSE holiday table](https://www.nyse.com/trade/hours-calendars),
currently covering 2026-2028, with hashed daily JSON/HTML snapshots.
Published 13:00 early closes include the day after Thanksgiving,
24 December 2026 and 3 July 2028. A missing table, unsupported year or
unavailable required source fails explicitly rather than guessing.
Unscheduled future closures still require official verification; calendar
predictions are not a guarantee of exchange availability.
Monthly signals use the last exchange-session close of the month, including
holidays and early closes. Saved targets must predate their intended open.
Targets created after a missed open use a future open, never retrospective
fills. Existing holdings can be marked across a missed run by chained
returns; expired fills are reported and not backfilled.

`us-forward\reports\YYYY-MM-DD.md` is dated by **U.S. exchange session**,
with an IST report timestamp, equity, return since start, excess vs SPY
in percentage points, drawdown, holdings count, pending weights and data
issues. `us-forward\cumulative.csv` is the active version's daily account
comparison. Each version keeps `ledger.sqlite`, `state.json`, `daily.csv`,
`trades.csv`, source/code manifest and its own report copies. SQLite is
the transactional source of truth; exports can be regenerated on a rerun.
Missing held/target opens or adjusted marks abort all accounts together.
No partial success or stale holding marks are fabricated.

Initial/month-end selection refreshes the whole raw liquidity universe;
ordinary days fetch only held/pending assets and ETFs. Downloads are
four-worker, cached, bounded-retry and resumable in Git-ignored
`.us-forward-cache` and the existing U.S. raw cache. Failed raw candidates
are explicitly listed; a failed required top-500 adjusted history stops
selection rather than being replaced invisibly by rank 501.

Any config or imported-code change refuses the existing forward version.
Only an explicitly authorized `--freeze --new-version` may create separate
fresh cash accounts; old versions are retained, not overwritten or spliced.
The initial `--freeze` command is already complete and must not be rerun
to reset results. The 6-month review / 12-month observation uses unchanged
designs. Notifications remain restricted to failures/data problems and
three-line monthly rebalance summaries; ordinary success/skips stay silent.
The Indian frozen source/config/ledgers remain byte-for-byte unchanged.

U.S. V2 is `20261108T181106-6633ad399979`, frozen at 18:11:06 IST with
config/code SHA-256
`6633ad39997945067fb172f24caedc6695ba2eb051d13242d32d27e71f396de9`.
It keeps the same rules, parameters, costs and benchmarks, starts fresh
$100,000 accounts, and hashes only its own runner plus the local modules in
its actual import dependency tree; it no longer imports the India runner.
Both preserved earlier U.S. versions had no fills; their files and ledgers
remain untouched and are marked superseded. Performance is not combined
across versions. V2's first eligible next-open fill is 9 November 2026,
09:30 New York / 20:00 IST. Only the top-500 liquidity candidates, current
holdings, and ETF symbols require adjusted histories; failures for other
raw-universe symbols are recorded in the scan failure file and daily data
issues without stopping the run. Missing required histories still fail closed.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q .\honest-test\test_us_forward_paper.py
```

**Amendment 1 (14 November 2026, user-approved): catch-up for missed sessions; no refreeze.** Each run now processes every completed, unrecorded post-freeze session in date order (previously only the latest session; a gap was chained over and that row was lost). Each caught-up session uses only data as of its own close: adjusted histories and the liquidity universe truncated to that session. An order saved before a missed session's open still fills at that historical open. A signal day reached only by catch-up is computed from that close, but its orders are timestamped when saved and fill at the first open after saving, never at a past open (disclosed in the day's issues). If two signal days fall inside one gap, the newer one supersedes the older unfilled targets (recorded as an issue). Any session whose data are incomplete (SPY, a held/filled-target bar, or an ETF bar on a signal day missing) returns `waiting_for_data`; nothing is written for it or any later session, and the next run retries. A session whose data never become available keeps the ledger waiting until reviewed; it is never skipped silently. **Limits (disclosed, not corrected):** the U.S. listing files for a past session are fetched now if none were saved that day, and Yahoo back-adjusts later splits into raw prices (both affect only the liquidity rank on a caught-up signal day). Pinned in `AMENDMENTS` (only `us_forward_paper.py` may change, from its frozen hash), recorded once in the version `manifest.json` with archived code; config, accounts, ledger rows and parameters unchanged.

## Cross-sectional U.S. momentum portfolio

### Improvement experiment specification (7 November 2026, before execution)

Four fixed designs, each evaluated once on dividend-adjusted return prices and
once on price-only data; no tuning after results. Conservatively count both
bases as trials: **3 prior specifications + 8 new evaluations = 11 trials**.
Benchmarks are not strategy-search trials. Stock comparisons retain the frozen
2022-12-01–2026-11-05 period; ETF long history ends on the same date.

1. Liquid-stock momentum (a **liquidity proxy**, not a verified market-cap
   universe): at each monthly close, take the top 500 current-survivor common
   stocks by trailing 63-session mean dollar volume among prices >= $10.
   Then require a complete 252-session lookback, annualized trailing
   63-session volatility <=80%, and no unresolved audited >50% positive or
   >60% negative close jump in the trailing 253 closes (252 returns).
   Rank 12-1 momentum. Initially hold top 50, equally weighted. At subsequent
   rebalances keep eligible holdings ranked <=100, then fill vacancies from
   the highest ranks until 50 names; do not increase holdings beyond 50.
   No volatility targeting, stop, or regime overlay. With fewer than 50
   eligible names, keep the unavailable 2%-per-name allocation in cash.
2. Same selection and buffer, SPY regime only: 100% target exposure above
   its SMA200, 50% otherwise. No stop or volatility targeting.
3. ETF dual momentum: SPY, QQQ, IWM, XLB, XLC, XLE, XLF, XLI, XLK, XLP,
   XLRE, XLU, XLV, XLY as risk assets; IEF and TLT also compete; BIL is the
   defensive hurdle and fallback. At each month-end select the top three
   available assets by 12-1 momentum strictly greater than BIL's momentum,
   one-third each; unavailable/nonqualifying slots go to BIL. Require 252
   prior sessions and never backfill pre-inception ETFs. Use the earliest
   common SPY/RSP/BIL usable history for the long test (BIL starts in 2007;
   XLC/XLRE join only after their own warmup). Also show the stock-period
   ETF comparison separately, without retuning.
4. Core/satellite: 80% SPY plus 20% design 1, reset monthly at next open,
   including actual rebalance costs; do not average independently compounded
   strategy equity curves.

All signals use the completed close; executions use the next open. Equal
weights refer to target weights, not daily rebalancing. Stocks use the existing
5–50 bp per-side liquidity cost schedule; ETFs use 5 bp per side. Price-only
and dividend-adjusted open/close series are never mixed within a portfolio.
Adjusted prices are a Yahoo dividend-reinvestment proxy, not verified cash
dividend accounting. Stock liquidity and $10 eligibility use split-adjusted
price/volume history, not dividend-adjusted price. On the adjusted basis,
ranking and volatility use adjusted returns. RSP and SPY are reported on both
bases. This is exploratory paper research on an already-inspected, biased
sample, not authorization to replace the forward paper strategy.

Run this separate experiment from `honest-test`:

```powershell
..\.venv\Scripts\python.exe -B momentum_improvements.py
..\.venv\Scripts\python.exe -m pytest -q test_momentum_improvements.py test_momentum_portfolio.py test_us_market_scan.py test_paper_signals.py
```

The runner uses the existing frozen stock cache to establish each historical
top-500 liquidity universe, then fetches free five-year dividend-adjustment
data only for its historical union, plus ETF daily histories from 2006 (or
later inception). BIL's 2007 inception plus momentum warmup determines the
earliest usable dual-momentum evaluation, so pre-2006 ETF data cannot extend
that test. Yahoo silently returned monthly/weekly candles for `range=max`
even with `interval=1d`; these were rejected, not interpreted as daily bars.
The runner instead fetches validated, bounded <=5-year date segments and
merges them without fabricating pre-inception observations.
Four workers, bounded backoff, and per-symbol compressed caches make downloads
rate-limit friendly and resumable. `.us-market-scan-cache\improvement-adjusted`
is Git-ignored. Failed required ETFs stop the comparison; failed stocks are
listed in `momentum-improvements\fetch_failures.csv` and are not silently
replaced with candidate #501. Frozen stock liquidity rankings use all available
original stock histories, including names later removed for quality/volatility.

`momentum-improvements\comparison.csv` and `summary.json` contain all four
designs and SPY/RSP benchmarks on both price bases. The ETF design and
benchmarks have both the common stock-period window and a separate long
history window. `annual_walk_forward.csv` reports each calendar window's
return, Sharpe, drawdown, exposure, turnover, costs and 11-trial DSR;
per-portfolio daily and hypothetical trade CSVs preserve accounting and
next-open timing. `monthly_filter_counts.csv` discloses universe/quality
stages; `latest_monthly_targets.csv` records research weights, not orders.
Source URLs, fetch times, history coverage, and data-frame SHA-256 values
are saved in the JSON. The runner does not change existing Nifty/SPY/QQQ
signals, the breadth scan, or either forward paper ledger.
An initial accounting check caught a cash-reservation convergence error when
some held stocks lacked an opening price during a fully invested rebalance.
The shared execution helper now solves transaction fees and frozen capital
together, preserves frozen units, and refuses a nonconvergent allocation.
The failed run produced no completed performance report; the corrected rerun
uses the same fixed designs, not a newly tuned variant.

### Improvement results (frozen through 5 November 2026)

The successful evaluation used 822 stock histories (the historical union of
the top-500 liquidity lists) and 18 ETF histories, with zero fetch failures.
The final monthly signal, 2026-10-30, had 2,861 price/ADV candidates, 500
liquidity names, 500 complete lookbacks, 466 volatility-pass names and 465
quality-pass names; it selected 50. AMTD was not selected. Across months,
quality-pass counts ranged from 421 to 494 on the adjusted basis.
The successful run took 153.58 seconds, with caches already populated by
the earlier data/accounting checks; this is not a cold-download estimate.

All accounts start with $100,000 and include estimated per-side costs.
The common window is **2022-12-01 to 2026-11-05** (986 sessions).
Rows marked `long` use **2008-06-02 to 2026-11-05** (4,638 sessions), the
first executable monthly rebalance after BIL's warmup. `TR` means Yahoo's
dividend-adjusted total-return proxy; `P` means price-only. Ranking and
volatility use the same basis as that account's returns, so the price-only
comparison can change holdings as well as omit dividend returns.

| Portfolio | Basis | Return | CAGR | Sharpe | Max DD | Avg gross exposure | Turnover/year | Costs | DSR, 11 trials |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Liquid-stock momentum | TR | 83.64% | 16.81% | 0.683 | -33.51% | 100.0% | 5.39x | $1,690 | 41.3% |
| Liquid-stock + regime | TR | 47.43% | 10.43% | 0.501 | -33.51% | 94.9% | 5.88x | $1,603 | 28.3% |
| Core 80 / satellite 20 | TR | 89.54% | 17.75% | 1.048 | -20.37% | 100.0% | 1.36x | $379 | 69.3% |
| ETF dual momentum | TR | 61.18% | 12.97% | 0.841 | -15.12% | 100.0% | 6.56x | $1,648 | 53.7% |
| SPY buy-and-hold | TR | 88.77% | 17.63% | 1.150 | -18.76% | 100.0% | 0.26x | $50 | -- |
| RSP buy-and-hold | TR | 54.81% | 11.82% | 0.865 | -17.81% | 100.0% | 0.26x | $50 | -- |
| ETF dual momentum, long | TR | 520.41% | 10.43% | 0.651 | -31.47% | 100.0% | 6.70x | $15,225 | 27.2% |
| SPY buy-and-hold, long | TR | 633.79% | 11.44% | 0.648 | -50.70% | 100.0% | 0.05x | $50 | -- |
| RSP buy-and-hold, long | TR | 534.91% | 10.56% | 0.585 | -55.19% | 100.0% | 0.05x | $50 | -- |
| Liquid-stock momentum | P | 81.31% | 16.42% | 0.670 | -32.84% | 100.0% | 5.27x | $1,632 | 40.4% |
| Liquid-stock + regime | P | 45.69% | 10.10% | 0.489 | -32.84% | 94.9% | 5.75x | $1,551 | 27.5% |
| Core 80 / satellite 20 | P | 81.36% | 16.43% | 0.979 | -20.59% | 100.0% | 1.33x | $363 | 64.3% |
| ETF dual momentum | P | 45.36% | 10.03% | 0.657 | -17.62% | 100.0% | 6.03x | $1,443 | 39.4% |
| SPY buy-and-hold | P | 79.23% | 16.08% | 1.060 | -19.00% | 100.0% | 0.26x | $50 | -- |
| RSP buy-and-hold | P | 44.87% | 9.94% | 0.745 | -18.49% | 100.0% | 0.26x | $50 | -- |
| ETF dual momentum, long | P | 257.08% | 7.16% | 0.475 | -30.13% | 100.0% | 6.69x | $10,572 | 8.8% |
| SPY buy-and-hold, long | P | 423.95% | 9.42% | 0.555 | -51.62% | 100.0% | 0.05x | $50 | -- |
| RSP buy-and-hold, long | P | 368.47% | 8.75% | 0.506 | -55.78% | 100.0% | 0.05x | $50 | -- |

Gross exposure includes BIL; 100% gross ETF exposure does **not** mean
100% equity exposure. Turnover is traded one-way notional/equity, including
initial investment, annualized by sessions/252; buy-and-hold's nonzero
turnover is its initial purchase. No terminal liquidation is assumed.
DSR uses all three prior inspected specifications plus these four designs
on two bases. The empirical dispersion combines correlated variants,
including the flawed legacy experiment, and does not adjust serial
correlation. These probabilities are approximate, not proof of an edge.

Liquidity/quality exclusions and the buffer improve the old weak stock
experiment, but the fully invested design still has much worse drawdown
and Sharpe than SPY. The regime overlay cuts return without improving
maximum drawdown here. Core/satellite only beats SPY by 0.77 percentage
points of cumulative adjusted return, with worse Sharpe and drawdown;
that is not a demonstrated advantage. RSP's 54.81% versus SPY's 88.77%
illustrates the equal-weight/cap-weight mismatch but does not validate the
broad survivor universe's earlier 10% result.

ETF momentum offers the clearest **risk/return tradeoff**, not a winner:
in the long adjusted sample it earns less than SPY, with drawdown reduced
from 50.70% to 31.47% and almost identical Sharpe. It returned +1.71% in
the partial 2008 window and +7.64% in 2022 versus SPY's -34.27% and -18.18%;
its 2020 within-year drawdown was still 31.47%. All calendar windows,
including partial December 2022 and 2026 through November 5, are in the
annual CSV. They are chronological descriptions of an already-inspected
continuous account, **not independent untouched walk-forward holdouts**.

Stock experiments remain survivorship-biased and use present split-adjusted
prices for absolute dollar-price eligibility, not historical point-in-time
share prices or market capitalization. The dated quality filter removes
known jumps; it does not certify Yahoo's data or eliminate survivor bias.
All 840 decoded-source hashes and 19,012 next-open fills were checked
against the saved snapshots; annual returns/costs reconcile to the full
accounts, with no negative cash, leverage or missing held-stock marks.
These checks establish internal consistency, not independently verified
market data or a reliable trading edge. Existing forward ledgers are unchanged.

Annual reports can be regenerated from saved simulations without fetching
data, executing strategies again or adding trials:

```powershell
..\.venv\Scripts\python.exe -B momentum_improvements.py --annual-report-only
```

### Safety-rule retest specification (7 November 2026)

Fixed before running this retest: at a close drawdown of 10% from the
current risk-episode high-water mark, halve exposure at the next open; at
15%, exit at the next open. Remain in cash for at least 21 completed
sessions, then re-enter only at a monthly rebalance whose signal close has
SPY above its 200-session SMA. Reset the **risk-episode** high-water mark
to current equity on re-entry, not the cumulative performance high-water
mark. Half exposure can return to full only at a monthly rebalance when
episode drawdown is less than 10%. No parameters are tuned to the retest.
The second current variant disables only this drawdown controller, keeping
the same ranking, volatility target, regime overlay, costs and dates.
Three strategy variants have now been inspected: the original permanent
lock and these two retests. DSR counts all three, not just the two current
variants. Calendar-year and chronological splits describe one continuous
account; they are not newly independent holdouts.

The frozen 2022-12-01–2026-11-05 retest returned **-7.10%** for the
recoverable stop, **+13.47%** without the stop, **+10.05%** for the monthly
equal-weight universe and **+79.23%** for SPY price-return buy-and-hold.
The recoverable stop actually re-entered on 2023-12-01, 2024-10-01 and
2025-06-02; it no longer spends every subsequent year permanently locked
out. It still did not improve this sample: Sharpe was -0.030 versus 0.264
without the stop and 1.060 for SPY. Cumulative maximum drawdown was -21.59%
with the recoverable stop, versus -20.91% without and -19.00% for SPY.
The 15% episode stop is a discrete next-open action, **not a guaranteed
cumulative drawdown limit**: gaps and multiple reset risk episodes can exceed it.

| Calendar window | Recoverable stop | No stop | Equal-weight | SPY |
|---|---:|---:|---:|---:|
| Dec 2022 only | -5.70% | -5.70% | -6.05% | -6.49% |
| 2023 | -3.17% | +1.84% | +9.91% | +24.29% |
| 2024 | -2.32% | +15.20% | +3.07% | +23.30% |
| 2025 | +3.83% | +9.85% | +2.46% | +16.35% |
| 2026 through Nov 5 | +0.31% | -6.64% | +0.93% | +7.49% |

The audit did **not** find an adjustment fix that closes the equal-weight/SPY
gap. Accounting fixes on the original prices yield +10.075%; four verified
split-date discontinuity corrections yield +10.053%. Per-stock net P&L
reconciles to account P&L: about $63,885 of gains offset by $53,831 of losses
on $100,000 initial capital, including costs. This is a monthly equal-dollar
liquid stock universe, not SPY's capitalization-weighted large-cap basket.
Only one held-stock/session close was missing; that holding was explicitly
marked stale. SPY's same-provider historical prices matched the frozen
cache, and its dividend-adjusted sensitivity was +88.77% versus +79.23%
price return. These checks cannot verify all corporate actions or prove
that the remaining gap is a clean market effect.

The audit checked 1,465 flagged/control symbols, with no metadata fetch
failures, and found four matching unadjusted split-date jumps (IPDN, JL, NUWE,
YAAS). It still flags 4,896 large jumps across 1,460 symbols; these can
include genuine volatile-stock moves as well as bad data. Same-provider
metadata is not independent validation, and the current-survivor universe
and missing dividends/spin-off proceeds remain material limitations.
Three-trial DSR approximations are 19.8% for the recoverable stop and 39.5%
without it. Neither this score nor these already-inspected, data-limited
results establish an edge or justify a buy recommendation.

`momentum_portfolio.py` is a fixed-rule, paper-only portfolio experiment using
the liquid common-stock histories cached by `us_market_scan.py`. The signal is
12–1 momentum: close at t−21 divided by close at t−252, minus one. At each
month-end close it ranks stocks that then meet the $5 price and $1 million
20-session average dollar-volume filters, selects the top decile, and forms
long-only inverse-volatility weights capped at 2% per stock. Prices and
liquidity are evaluated as of that signal close; simulated fills occur only
at the next session's open. No quality factor is included because this
free-data set has no verified point-in-time fundamentals panel. No machine
learning is used. If fewer than 50 names are selected, the 2% cap leaves the
unallocatable share in cash rather than relaxing the cap.

The portfolio scales exposure down to a 15% annualized volatility target
using the prior 21 portfolio returns, never leverages, and uses SPY's
200-session close regime as a risk scaler (1.0 above its average, 0.5
otherwise), not as an entry signal. The recoverable drawdown rule is specified
above; the no-breaker variant disables only that controller. Per-side transaction costs
are an explicit, approximate liquidity schedule: 5 bp at $100 million or more
average daily dollar volume, 10 bp at $25 million, 25 bp at $5 million, and
50 bp below $5 million. These are research assumptions, not measured execution
costs.

First populate or refresh the five-year cache, then run the evaluation:

```powershell
..\.venv\Scripts\python.exe -B us_market_scan.py --refresh
..\.venv\Scripts\python.exe -B momentum_portfolio.py
```

To reproduce the safety-rule retest on the original cached sample without
updating the live paper ledger:

```powershell
..\.venv\Scripts\python.exe -B audit_momentum_data.py
..\.venv\Scripts\python.exe -B momentum_portfolio.py --backtest-only
```

The audit freezes its checks at 5 November 2026 to match the original
2022-12–2026-11 comparison. It requests free Yahoo split/dividend metadata
with four workers for symbols with a >50% gain or >60% loss in one close,
plus split-adjustment controls. Metadata is cached in the ignored scan cache.
Only a dated split event with a matching open/previous-close discontinuity
authorizes a historical price correction; earlier volume receives the inverse
factor, preserving dollar volume. Already adjusted NVDA/WMT-type histories
are not adjusted a second time. The original OHLCV cache remains unchanged.
`data_audit.json`, `raw_price_jumps.csv`, `unresolved_price_jumps.csv` and
`audit_fetch_failures.csv` disclose coverage and unresolved flags. Large
unresolved jumps may be genuine moves or data problems; they are not
automatically removed or "repaired."

The equal-weight audit also fixes future-liquidity leakage in transaction
costs, freezes missing-open holdings without shrinking their units or recording
fictional sales, and includes the first open-to-close return in Sharpe/DSR.
`summary.json` compares original cached prices with accounting fixes against
split-corrected prices. `equal_weight_attribution.csv` reconciles per-stock
gross P&L and fees with account P&L. All portfolio comparisons remain
**price-return** comparisons: dividends and spin-off proceeds are omitted
consistently, not mixed with Yahoo adjusted-close total returns. The freely
available SPY adjusted-close series is a sensitivity check, not a substitute
for verified stock-level total returns. Historical price eligibility is on
the provider's adjusted share basis, not reconstructed point-in-time share
prices.

Afterward, run `us_market_scan.py` after each completed U.S. close, followed by
`momentum_portfolio.py`. The scanner cache is local and Git-ignored; it makes
the next run resumable and avoids redownloading successful histories. A full
five-year first download has to fetch several thousand symbols and may take
several minutes; the runner prints progress and reports missing/short histories
in `momentum-portfolio\data_failures.csv`. The portfolio runner does not
silently promote missing data to a successful observation, and it will not
initialize a forward paper ledger while the U.S. regular session is still open.

`momentum-portfolio\summary.json` records the fixed strategy specification,
number of variants tested, Deflated Sharpe Ratio (DSR), comparison periods,
data limitations, and results against SPY buy-and-hold and a monthly
equal-weight liquid universe. `annual_walk_forward.csv` has calendar-year
metrics; the JSON also reports fixed chronological early/later splits.
`strategy_daily.csv`, `strategy_rebalances.csv`, and the benchmark CSVs hold
the daily equity, hypothetical next-open trades, turnover, fees, and costs.
`no_breaker_daily.csv` and `no_breaker_rebalances.csv` hold the second current
variant. The archived `legacy_permanent_lock_summary.json` retains the
previously inspected flawed design rather than relabeling it as a valid
market outcome.
`latest_ranked_portfolio.csv` is the current top-decile mechanical ranking,
not a buy recommendation. The append-only `paper_portfolio_ledger.csv` starts
with close-based target weights, then records next-open hypothetical fills,
daily account snapshots, P&L, and drawdown controls as new completed sessions
arrive. It is separate from the Nifty/SPY/QQQ instrument ledger and the
breadth-only whole-market scan.

The backtest uses today's exchange listings and Yahoo histories, which do not
provide a point-in-time history of delisted stocks. It is therefore
materially survivorship- and IPO-biased, including for the equal-weight
comparison; it is not evidence that these weights were historically
investable. Yahoo OHLCV is unofficial, can be corrected, and is not
dividend-adjusted total return. The 15% target, position cap, cost bands,
regime overlay, and two circuit-breaker choices are specified research
variants, not an optimized or proven edge. DSR follows Bailey and López de
Prado's multiple-testing adjustment, counts three inspected specifications
including the legacy permanent lock, and uses their empirical daily-Sharpe
dispersion for its expected-maximum benchmark. They are correlated and the
legacy result had accounting flaws, so this is only an approximation, not a
precise selection-adjusted success probability. DSR cannot account for
undocumented research choices, serial correlation, or repair biased source
data. Results are exploratory; the momentum rule has not demonstrated a
reliable edge over buy-and-hold. No recommendation, broker, paid data, API key,
or real order is involved.

Background references:

- Jegadeesh and Titman, [Returns to Buying Winners and Selling Losers:
  Implications for Stock Market Efficiency](https://www.jstor.org/stable/pdf/2328882)
  (1993).
- Moreira and Muir, [Volatility-Managed Portfolios](https://www.nber.org/papers/w22208.pdf)
  (NBER Working Paper 22208).
- Bailey and López de Prado, [The Deflated Sharpe Ratio](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)
  (2014).
- [Survivorship Bias in Performance Studies](https://www.sciencedirect.com/science/article/pii/S1062976996900216).

Run the targeted ranking, cost, execution-timing, and existing scan tests:

```powershell
..\.venv\Scripts\python.exe -m pytest test_momentum_portfolio.py test_us_market_scan.py test_paper_signals.py -q
```

## Fixed-rule chronological experiment

`walkforward_strategy_experiment.py` compares six rules without tuning them
against the result: buy-and-hold, the original 5/20 SMA crossover, 50-day and
200-day SMA regimes, a 50/200 SMA crossover, and a 252-session momentum
regime. It uses the official cached OHLC series and a common 252-close warmup.
Signals are formed at each close, executed at the next open, positions are
fractional but cash-funded and long-only, and each buy/sell incurs 0.05%.
Accounts are liquidated at each window's last open.

The report separates an early period (post-warmup through 2022-12-30), a later
period (2023-01-02 through 2026-11-05), and the combined post-warmup history.
Each period starts each strategy afresh in cash; the later-period signal may
use only earlier closes for indicator history. Two indexes without 252
post-warmup sessions before 2023 are omitted from the early-period summary;
all 25 are present in later and full-history comparisons. Run:

```powershell
..\.venv\Scripts\python.exe -B walkforward_strategy_experiment.py
..\.venv\Scripts\python.exe -m pytest -q test_walkforward_strategy_experiment.py
```

In the already-inspected later period, the 50-day SMA regime had median return
28.38%, median max drawdown -19.67%, and median invested exposure 62.3%; the
200-day regime had 20.41%, -24.00%, and 73.8%; buy-and-hold had 46.01%,
-24.70%, and 99.9%. The 50-day rule beat buy-and-hold on only 5/25 indexes
and paid median simulated fees of 3,935 per 100,000 starting cash, versus
123 for buy-and-hold. It is a possible drawdown-conscious paper-test
candidate—not a return winner or established edge. The test period and these
indexes have already been examined, and the six-way comparison adds
multiple-testing risk. No drawdown threshold was assumed to define
"unacceptable." Indexes overlap and are not directly tradable; taxes,
slippage, spreads, dividends, fund fees, financing, and tracking differences
are excluded. The 252-session momentum and 50/200 crossover did not improve
the median return/drawdown trade-off in this experiment. Results are saved in
`walkforward-experiment\comparison.csv` and `summary.json`.

## Saved U.S. ETF experiment

`us-market-experiment` contains 17 files restored from the preserved
`trading-model-handoff-2026-11-06\honest-test\us-market-experiment` snapshot:
15 OHLC CSV files for DIA, IWM, QQQ, SPY, XLB, XLC, XLE, XLF, XLI, XLK,
XLP, XLRE, XLU, XLV, and XLY; `comparison.csv`; and `summary.json`.
Each restored file was verified against its source using SHA-256, without
overwriting existing files. The original handoff remains untouched.

`comparison.csv` contains 270 rows covering 15 ETFs, six strategies, and
early, later, and full periods. Use its per-row start/end dates rather than
assuming identical coverage for every ETF. `summary.json` aggregates the
full and later periods only. These are saved historical results, not new
forward-test measurements or trade instructions.

No standalone script to reproduce these U.S. results was found in the
handoff or this project. All 19 saved Python scripts in the handoff already
matched their project copies byte-for-byte, so no extra code was copied.
The existing `walkforward_strategy_experiment.py` is the Indian-index runner,
not a documented U.S. reproduction command. The restored reports therefore
remain archival outputs: their calculations and data adjustment/provenance
have not been independently revalidated by this restoration.

The historical periods have already been inspected; they are not a fresh
holdout. Comparing six strategies adds multiple-testing risk. Saved results
do not establish a trading edge, guarantee future returns, or account for
every real-world cost. Keep this work paper-only, with no broker connection
or real orders.

## Survivorship-bias measurement (8 November 2026; four new trials)

`survivorship_bias.py` re-runs the two frozen stock-momentum rules, unchanged, on point-in-time
universes built from free no-signup sources (`trading_system/data`, see `docs/data.md`). It changes no
forward ledger or production strategy. Each market compares two universes on identical prices, costs,
calendar and rule, so the difference isolates universe selection (survivorship/look-ahead):

* **India** - buffered top-30 12-1 momentum among the 200 most liquid >= INR 50 stocks
  (`india_momentum.stock_rank`, 1/30 weights, next-open fills, Indian delivery costs). Prices: official
  NSE bhavcopy archives for all 1,244 sessions 2021-11-01..2026-11-05 (665 legacy, 579 UDiFF; none
  missing), EQ/BE company shares (`INE` ISINs) including every name that later stopped trading (368 of
  2,954), 134 renamed series merged via NSE `symbolchange.csv`, annotated with NSE `delisted.xlsx`.
  Splits/bonuses/dividends from BSE corporate actions: 10,110 mapped by ISIN/symbol, 7,816 applied, 58
  rejected because the ex-date price did not confirm them; 118 unexplained jumps remain for the frozen
  jump filter. *PIT* = everyone trading on each signal date; *control* = only names still trading on
  2026-11-05 (what a current-listings universe sees).
* **U.S.** - buffered top-50 12-1 momentum among the most liquid >= USD 10 stocks
  (`momentum_improvements.liquid_rank`, 2% weights, total-return proxy, liquidity-scaled costs), restricted
  to S&P 500 members. *PIT* = members on each signal date (fja05680/sp500; 15 ticker renames such as
  FB->META applied, 1 weak match skipped); *control* = today's 503 members back-tested over the whole
  window. Yahoo had no history for 37 of 593 tickers (mostly acquired/delisted members): on average 3.1%
  (max 5.4%) of PIT members per rebalance could not be held - residual, unmeasured bias.

Results, 1 Dec 2022 - 5 Nov 2026 (`survivorship-bias/comparison.csv`, DSR with 78 counted trials =
74 documented + these 4, empirical Sharpe dispersion 0.0144):

| Market | Universe | Return | CAGR | Sharpe | Max DD | DSR |
|---|---|---:|---:|---:|---:|---:|
| IN | point-in-time incl. later-delisted | 120.20% | 22.63% | 0.934 | -34.82% | 0.761 |
| IN | survivors only (control) | 119.41% | 22.52% | 0.932 | -34.21% | 0.760 |
| US | point-in-time S&P 500 members | 79.02% | 16.05% | 0.783 | -24.61% | 0.669 |
| US | today's S&P 500 members (control) | 160.33% | 27.70% | 1.125 | -28.62% | 0.864 |

* **India: survivorship bias is negligible for this design** (control minus PIT: -0.79 pp total,
  -0.11 pp CAGR). The top-200 liquidity and quality filters rarely admit names that later delist: on
  average 2.6% of PIT members per rebalance later stopped trading, and the only held name that stopped
  trading (IDFC, merged into IDFC First Bank in Oct 2024) had been sold in January 2024. The earlier
  Yahoo-based 145.76% differs mainly through data (official archive vs. Yahoo adjusted history and
  current-listing coverage), not survivorship; neither number establishes an edge.
* **U.S.: back-testing today's S&P 500 members overstates this momentum design by about 81 percentage
  points (+11.7 pp CAGR, +0.34 Sharpe)** over under four years - names that were added after big rallies
  are bought before they joined. The PIT run is itself still optimistic to the extent of the ~3% of
  members without free price history.
* Limitations: already-inspected period; India values names that stop trading at their last price
  (payouts not modelled); BSE mapping/verification may miss events; membership data is
  community-maintained and ends 2026-08-18; estimated costs, fractional units, no taxes. Research only -
  no forward ledger, production strategy or parameter was changed.

Run (cached data under `.survivorship-data-cache\` and `.us-market-scan-cache\`, both gitignored):

```powershell
..\.venv\Scripts\python.exe -B survivorship_bias.py            # both markets (~15 min cold, ~7 min cached)
..\.venv\Scripts\python.exe -B survivorship_bias.py --markets IN
```

## U.S. strategy research (9 November 2026; 14 new trials, DSR count now 92)

Pre-registered, price-only search for anything that beats holding SPY (total return):

* Risk-managed SPY: vol targeting, 10-month SMA, absolute momentum, 60/40.
* Factor tilts inside the point-in-time S&P 500: low-vol, momentum, composite, residual momentum,
  52-week high.
* A LightGBM ranker with purged/embargoed CV.
* Core/satellite blends.

Finalists were frozen on 2017–2022 validation (S5 52-week high, S1 low-vol, C1 70% SPY + 30% S5).
On the one-time 2023-01-03 – 2026-11-05 holdout:

* SPY TR returned **+101.0%** (Sharpe 1.00, max DD -18.8%).
* The best finalist, C1, returned +81.4% (Sharpe 0.90, max DD -16.8%, DSR 0.74).

**Nothing passed the success criterion; keep SPY.** Point-in-time stock coverage is only 73–97%
(delisted names lack free data), so pre-2023 stock results are survivor-flattered. SEC-fundamental
variants were not run (no `TS_SEC_CONTACT`). See
[`us-strategy-research/README.md`](us-strategy-research/README.md).

## U.S. SEC-fundamentals addendum (10 November 2026; 9 new trials, DSR count now 101)

Pre-registered follow-up with SEC point-in-time fundamentals (by 10-K filing date) and Tiingo prices for
delisted S&P 500 members. Candidates:

* gross profitability (Novy-Marx);
* a quality composite;
* momentum + quality;
* PEAD (3-day earnings-announcement return around the 8-K Item 2.02 filing);
* 70/30 and 50/50 SPY-core combos;
* Tiingo-filled re-runs of the 9 November finalists.

Tiingo raised point-in-time price coverage from 73.6% to 89.2% (2010–16), 88.5% to 97.0% (2017–22)
and 97.0% to 99.6% (2023–26).

Finalists were frozen on 2017–2022: F3 momentum + GP/A, F1 GP/A, F2 quality. On the 2023–2026
**second look** (already used once):
* SPY TR returned +101.0% (Sharpe 1.00);
* the best finalist, F3, returned +62.4% (Sharpe 0.59, DSR 0.51);
* the best strategy overall, C3 70% SPY + 30% F3, returned +88.9% (DSR 0.73).

**Nothing passed; keep SPY.** Filling the survivorship gap slightly lowered the earlier finalists'
pre-2023 results. See [`us-sec-research/README.md`](us-sec-research/README.md).

## India momentum v2: crash filters, tax and Momentum 30 (11–12 November 2026; 5 new trials, DSR count now 106)

Pre-registered round on the frozen India stock-momentum rule using a new point-in-time NSE panel for
2005–2026 (official bhavcopies incl. later-delisted names, BSE corporate actions plus a pre-registered
split-inference rule). Variants: V1 Nifty SMA200 regime -> cash, V2 20% vol target, V3 inverse-vol
weights, V4 = V1 + V2. Pre-tax and after Indian capital-gains tax (current rates).

* **Holdout 2006-04 – 2022-11 (never evaluated before):** V0 10.9% pre-tax / 9.6% after tax with a -73%
  drawdown, versus NIFTYBEES 11.2% / 10.5% (-60%). V1 14.5% / 11.9% (-46%), V4 13.3% / 10.9% (-46%).
  DSRs 0.11–0.29.
* **No variant passes the decision rule** (DSR < 0.90 for all; V1/V4 also lag V0 by > 3 pp/yr after tax in
  2022–2026). No production change recommended.
* **Versus the UTI Nifty200 Momentum 30 index fund (2021-04 – 2026-11, after tax):** V0 22.4%/yr vs 12.1%
  — it beat the fund, but mostly in the already-inspected period.
* Independent GPT-6.1 Sol review: "the research supports the conservative statement 'no variant passes the
  pre-registered rule'"; its fixes were applied (run 3). Statutory bonus-share tax lots remain a disclosed
  approximation.

Details, tables, crash windows, run history and the review: [`india-momentum-v2-research/README.md`](india-momentum-v2-research/README.md).

## Frozen India V4 forward paper test (12 November 2026; no new backtest trials)

`india_forward_v4_paper.py` forward-tests the pre-registered **V4** (Nifty SMA200 regime filter to
LIQUIDBEES + 20% vol target) from the momentum v2 round, alongside production, which is unchanged. One
ledger in `india-forward-v4/` holds three INR10 lakh paper accounts: `v4_regime_voltarget`, a
`v0_control` (unchanged production rules) and `NIFTYBEES_buy_hold`. V4 holds the V0 control's 30 names.
The `india-forward` V1/V2 ledgers, production code and `var\paper` are not touched. This is a forward
observation of an already-counted trial, so the DSR count stays at 106.

* Frozen config + code SHA-256 in `versions/<v4-...>/manifest.json`; a code or config change refuses the
  ledger. The regime/vol functions are verbatim copies of `india_momentum_v2.regime_off`/`vol_exposure`
  (a unit test checks they match).
* Vol target σ: the research run-3 V0 pre-tax daily returns (seed, SHA-256 in the manifest) then the
  `v0_control` forward returns, last 126 sessions, at least 63. Sessions between the seed end
  (2026-11-05) and the first forward mark are missing from the window. Returns spanning a missed run are
  not added.
* Differences from the backtest (disclosed, not corrected): live Yahoo top-200 universe (survivor/free-data
  bias), LIQUIDBEES ETF as the cash sleeve instead of a liquid-fund NAV, Yahoo NIFTYBEES close for the
  regime. The ledger is pre-tax: no capital-gains tax is deducted.
* Each run processes only the **latest completed official session** and records at most one row per session.
  Orders fill at the first open after they were saved. A missed run never backfills trades. If the
  bhavcopy is not published yet, or Yahoo lacks the session close for more than 10% of the top-200, the
  run returns `waiting_for_data` and writes nothing. While no version is active, the same command attempts
  the one-time freeze (from the latest completed close) and likewise waits if data are incomplete.

```powershell
.\.venv\Scripts\python.exe -B .\honest-test\india_forward_v4_paper.py           # every 6 h, idempotent; auto-freezes once
.\.venv\Scripts\python.exe -B .\honest-test\india_forward_v4_paper.py --freeze  # explicit freeze; refuses if active
.\.venv\Scripts\python.exe -B -m pytest -q .\honest-test\test_india_forward_v4_paper.py
```

**Amendment 1 (14 November 2026, user-approved; no refreeze).** Yahoo returned null 13-Nov closes for about 40
of the top-200 (including NIFTYBEES and LIQUIDBEES) for more than 40 hours. The official NSE bhavcopy had every
close, matching Yahoo to within 1e-7 wherever both existed. Because only the latest session is processed, a
gap that outlasts the next close loses that row and could skip a month-end rebalance. From amendment 1:

* **Decision-session bar only:** if Yahoo lacks the close, use the bhavcopy `CLOSE_PRICE` (already loaded by
  the same run and published after that close, so no look-ahead). AdjustedClose = previous Yahoo
  AdjustedClose × close / previous Yahoo close. Open = Yahoo open, else bhavcopy `OPEN_PRICE`.
* **Guard:** the fallback is used only if Yahoo's last close is the previous official session and NSE
  `PREV_CLOSE` matches it within 0.5%; otherwise (e.g. a split/bonus day) the symbol stays missing and the
  usual 10% / waiting rules apply. Earlier history and all lookbacks remain Yahoo.
* **Missing ETF bar:** a missing, unusable NIFTYBEES or LIQUIDBEES bar now returns `waiting_for_data`
  instead of an error.
* **Known approximation:** a same-day ex-dividend drop on a fallback bar is not adjusted (small).
* **What is unchanged:** frozen config, manifest SHA-256, accounts, ledger rows and V4 parameters. The runner
  pins the approved change (`AMENDMENTS`: only `india_forward_v4_paper.py` may change, starting from its
  frozen hash). On its first run it records the amendment once in the version `manifest.json` (new code
  hashes, reason, time), archives the code under `versions/<v4-...>/amendments/1/code/`, and then accepts only
  those hashes. Any other code change is still refused.
* **Tests:** a parity test shows that on complete Yahoo data the bundle, features and targets are identical
  even when bhavcopy rows disagree. Daily reports list every fallback and rejection.

**Amendment 2 (14 November 2026, user-approved): catch-up for missed sessions; no refreeze.** Each run now processes every completed, unrecorded post-freeze session in date order (previously only the latest session; a gap was chained over and that row was lost). Each caught-up session uses only data as of its own close: official bhavcopies ending that day, the as-of listing snapshot, Yahoo histories truncated to it, and the amendment-1 bhavcopy fallback for that day's bar. An order saved before a missed session's open still fills at that historical open. A signal day reached only by catch-up is computed from that close, but its orders are timestamped when saved and fill at the first open after saving, never at a past open (disclosed in the day's issues). If two signal days fall inside one gap, the newer one supersedes the older unfilled targets (recorded as an issue). Any session whose data are incomplete (bhavcopy not published, more than 10% of top-200 closes, an ETF bar, a held-symbol close or a fill-day open missing) returns `waiting_for_data`; nothing is written for it or any later session, and the next run retries. A session whose data never become available keeps the ledger waiting until reviewed; it is never skipped silently. **Limits (disclosed, not corrected):** as for India V2. The vol-target window receives every caught-up V0 return. Amendment 2 changes `india_forward_v4_paper.py` and the imported `india_forward_paper.py` from their amendment-1 hashes and is recorded the same way.

## Intraday research: India NSE + U.S. (13 November 2026; 8 new trials, DSR count now 114)

Pre-registered, research/paper-only test of four classic intraday rules (opening-range breakout, Gao-Han-Li-Zhou
intraday momentum, VWAP mean reversion, overnight-gap fade) on SPY/QQQ + 10 mega-caps (Alpaca SIP 5-minute bars,
2016-2026) and NIFTYBEES/BANKBEES + 10 Nifty heavyweights (Yahoo 60-minute bars, the only free NSE intraday
history: ~3 years). Realistic costs (India ≈16 bp, U.S. ≈4 bp per round trip incl. slippage), next-bar fills,
fail-closed on bad bars, exchange calendars.

* **Nothing passes (0/8).** Seven of eight lose money after costs in the holdout; their gross edges are 0–2 bp
  per trade (India ≤ 5 bp) against 4–16 bp of costs.
* The U.S. gap fade earned +3.9%/yr net in 2023-2026 (Sharpe 0.75) but lost in 2016-2022 and trailed SPY
  (+20.7%/yr, Sharpe 1.33). Every rule trailed buy-and-hold NIFTYBEES/SPY.
* India's sample (361 holdout sessions, hourly bars) can only detect a large edge.
* Independent GPT-6.1 Sol review: "Supports with caveats"; corrections applied, results unchanged.

Details: [`intraday-research/README.md`](intraday-research/README.md).
