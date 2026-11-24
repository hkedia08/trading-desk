# Strategies (`trading_system/strategies`)

> **Paper only. These strategies are research ports with no proven edge.** They reproduce the frozen
> `honest-test/` forward-paper designs (separate research repository, `../trading-research`) so the production pipeline can paper-trade them; nothing here is
> evidence that they will make money. Survivorship/free-data bias, small samples and many prior trials
> (see `honest-test/README.md`) apply unchanged.

The package ports the research logic (it never imports `honest-test`; the parity tests that do live in the research
repository's `tests/parity`):

| Research source | Port |
|---|---|
| `india_momentum.features`, `stock_rank`, `dual_weights`, `ETF_RISK`/`ETFS` | `signals.india_features`, `india_stock_rank`, `dual_weights`, `instruments.INDIA_*` |
| `india_momentum_v2.regime_off` / `india_forward_v4_paper.regime_off` | `signals.india_regime_off`, `IndiaMomentumV1Strategy` (`in_momentum_v1`) |
| `india_factors.eligible`/`rank` / `india_forward_lv_paper.lv_rank` | `signals.india_low_vol_rank`, `IndiaLowVolStrategy` (`in_low_vol`) |
| `momentum_improvements.stock_features`, `liquid_rank`, `buffered_holdings`, `dual_weights`, `ETF_SYMBOLS`/`ETF_RISK` | `signals.us_stock_features`, `us_liquid_rank`, `buffered_holdings`, `dual_weights`, `instruments.US_*` |
| `india_forward_paper.DESIGNS` + `make_pending` (+ `month_end`) | `IndiaMomentumStrategy`, `IndiaEtfDualMomentumStrategy`, `BuyAndHoldStrategy(NIFTYBEES)` |
| `us_forward_paper.DESIGNS` + `pending_targets` (+ `is_month_end`) | `USCoreSatelliteStrategy`, `USEtfDualMomentumStrategy`, `BuyAndHoldStrategy(SPY)` |
| `momentum_portfolio.monthly_signal_dates` | `signals.month_end_sessions` / `month_end_signal` |

## Common interface

Every strategy implements the core `Strategy` protocol and adds:

```python
strategy.strategy_id: str
strategy.market: Market
strategy.target_weights(as_of, data) -> list[TargetWeight]   # [] when not due ("no rebalance today")
strategy.rebalance_due(as_of, data) -> bool
strategy.due_reason(as_of, data) -> "month_end" | "initial_build" | None
strategy.compute_targets(as_of, data) -> list[TargetWeight]  # always computes (parity tests, forced runs)
strategy.last_diagnostics: dict                              # signal date, filter stage counts, exclusions...
```

* **Signal date** = the last session `<= as_of` from `data.trading_calendar(market, ...)`; it is the
  `TargetWeight.as_of`. The research signal is the session close and the fill is the next session open; the
  OMS/scheduler owns the fill timing.
* **Bars**: `data.get_daily_bars(instrument, first_window_session, signal_date)` — never later than the signal
  date (tests assert no look-ahead). Bars are aligned to the exchange calendar window; a session with no bar is
  NaN (so e.g. the 253-close completeness check fails, exactly as research reindexing did).
  `close` (raw) drives price/traded-value filters, `adj_close` drives momentum/volatility, `volume` x `close`
  is traded value.
* **Window**: `lookback_calendar_days` (default 500 ≈ 340 NSE / 345 NYSE sessions) must yield at least
  254 sessions (`signals.required_sessions()`): the 253-session completeness/jump windows plus one prior close.
  With >= 254 sessions every feature at the signal row equals a full-history computation, so results do not
  depend on how much history is fetched. Fewer sessions raises `ValueError`.
* **Weights** are `Decimal`, converted with `signals.to_decimal_weight`: `Decimal(str(w))` truncated
  (ROUND_DOWN) to 1e-10. Truncation guarantees a target list summing to <= 1 as floats sums to <= 1 as
  Decimals (30 x 1/30 = 0.999999999; error < 1e-10 per weight). Zero weights are never emitted — the OMS
  planner liquidates any holding missing from a (non-empty) target list.
* **Reason** strings are short human text, e.g. `momentum rank 3 of 187; buffered top-30 (buffer 60)`,
  `...; incumbent retained`, `dual momentum rank 1 of 6 eligible; 21.30% beats LIQUIDBEES 6.10%`,
  `core SPY 80%`, `buy and hold NIFTYBEES 100%`.

### Rebalance cadence (`RebalancePolicy`)

`rebalance_due(as_of, data)` is true when `as_of` is a trading session **and** either

1. `month_end=True` and `as_of` is the last session of its calendar month (research: the next official
   session is in another month). Only `trading_calendar(market, as_of, last calendar day of the month)` is
   consulted, so a December month end never needs next year's (possibly unpublished) holiday list; or
2. `initial_build=True` and **none of the strategy's own symbols is currently held** (per
   `holdings_provider`): stock strategies own held symbols that are not ETFs (US core also owns SPY); ETF
   strategies own their ETF set; buy-and-hold owns its symbol. This mirrors the research "freeze" that builds
   the first portfolio from the latest completed close regardless of date.

`target_weights` returns `[]` when not due. Non-sessions (weekends, holidays) are never due.
`BuyAndHoldStrategy` defaults to `RebalancePolicy(month_end=False)`: research buys the benchmark once and never
rebalances it.

### Injected dependencies

* `universe_provider: Callable[[date], Sequence[Instrument]]` — candidate stocks for the signal date (stock
  strategies only), e.g. an NSE bhavcopy liquidity prefilter or the Nasdaq Trader common-stock list. ETFs in
  the returned list are dropped (noted in `last_diagnostics["universe_notes"]`).
* `holdings_provider: Callable[[], Collection[str]] | None` — symbols currently held in the account (buffer
  incumbents and the initial-build rule). Default: nothing held. Held stocks outside the injected universe are
  added to the candidate pool and ranked under the same rules (research ranked the full listed universe).
* `instrument_factory(symbol) -> Instrument` — builds instruments for such held symbols (default: NSE/INR or
  US/USD via `instruments.default_instrument`).
* Each strategy takes a frozen `*Config` dataclass whose defaults are the frozen research parameters.

### Data-failure policy (fail closed)

* A **candidate** stock whose bars raise any `trading_system.data.DataError` (including `DataQualityError`,
  `TransientSourceError`, or `SchemaError` for malformed frames) is excluded from the ranking and recorded in
  `last_diagnostics["excluded"]` (`symbol -> "ErrorType: message"`).
* If more than `max_candidate_failure_fraction` (default 20%) of candidates fail, `ValueError` is raised rather
  than ranking a silently reduced universe (research refused any stock fetch failure; see deviations).
* A **required** instrument's error propagates: every ETF of an ETF strategy (risk set and defensive), SPY for
  the US core, the buy-and-hold symbol, and every currently held stock. Required/target symbols must also have
  a valid close (and SPY a valid adjusted close) on the signal session, otherwise `ValueError`
  ("Missing signal-close anchor") — the research "atomic failure" rule; nothing is silently replaced.
* Non-data exceptions are not caught.

## Strategies

### `IndiaMomentumStrategy` (`in_momentum`) — research account `stock_momentum`

`IndiaMomentumStrategy(universe_provider, holdings_provider=None, config=IndiaMomentumConfig(), *, strategy_id="in_momentum", instrument_factory=None)`

1. Liquidity: raw close >= INR 50 and a 63-session mean traded value (`close*volume`); keep the top 200 by it.
2. Quality: 253 complete adjusted closes; 63-session annualized volatility (adjusted returns, x sqrt 252)
   <= 80%; no daily raw **or** adjusted move > +50% or < -60% within 253 sessions; momentum defined.
3. Momentum = `adj[t-21] / adj[t-252] - 1`, ranked descending (stable sort; ties keep universe order).
4. Buffer: incumbents ranked within the top 60 are kept (sorted by symbol), vacancies filled from rank 1 down
   to 30 names. Weight 1/30 each.
5. Fewer than 30 eligible names raises `ValueError` (research: "requires review, no tuning").

Config: `holdings=30, buffer_rank=60, top_liquidity=200, min_price=50, max_annual_vol=0.8, momentum_skip=21,
momentum_lookback=252, vol_sessions=63, adv_sessions=63, lookback=253, jump_up=0.5, jump_down=-0.6,
require_full_count=True, max_candidate_failure_fraction=0.2, lookback_calendar_days=500`.

### `IndiaMomentumV1Strategy` (`in_momentum_v1`) — research variant V1 (`india-momentum-v2-research`)

`IndiaMomentumV1Strategy(universe_provider, holdings_provider=None, config=IndiaMomentumConfig(regime_symbol="NIFTYBEES"), *, strategy_id="in_momentum_v1", instrument_factory=None, regime_instrument=None, defensive_instrument=None)`

* Same buffered top-30 momentum selection as `IndiaMomentumStrategy` when `NIFTYBEES` split-adjusted close is
  at or above its 200-session SMA (`close >= SMA200`).
* When `NIFTYBEES` close `< SMA200`, returns 100% `LIQUIDBEES` (cash sleeve). Fails closed if fewer than
  200 valid `NIFTYBEES` closes exist, if `NIFTYBEES` is stale or missing its signal-close anchor, or if
  `NIFTYBEES`/`LIQUIDBEES` fails data quality.
* Both `NIFTYBEES` (`regime_instrument`) and `LIQUIDBEES` (`defensive_instrument`) are required symbols in the
  app wiring, and `owned_symbols` includes `LIQUIDBEES` so risk-off periods do not trigger mid-month initial builds.

### `IndiaLowVolStrategy` (`in_low_vol`) — research factor LV (`india-factors-research` / `india_forward_lv_paper`)

`IndiaLowVolStrategy(universe_provider, holdings_provider=None, config=IndiaLowVolConfig(), *, strategy_id="in_low_vol", instrument_factory=None)`

1. Universe and data-quality filters identical to `IndiaMomentumStrategy` without the momentum requirement:
   raw close >= INR 50, top 200 by 63-session mean traded value, 253 complete adjusted closes, 63-session
   annualized volatility <= 80%, no +50%/-60% raw or adjusted daily jump in 253 sessions.
2. Ranked by lowest 252-session annualized daily adjusted-close volatility (`std(ddof=1) * sqrt(252)`), ties
   broken by symbol ascending.
3. Buffered top-30 (`holdings=30, buffer_rank=60`), equal weight `1/30` each. Fewer than 30 eligible names
   raises `ValueError` (fail closed; no tuning).

### `IndiaEtfDualMomentumStrategy` (`in_etf_dual_momentum`) — research account `etf_dual_momentum`

`IndiaEtfDualMomentumStrategy(holdings_provider=None, config=IndiaEtfDualMomentumConfig(), *, strategy_id=..., risk_instruments=None, defensive_instrument=None)`

* Risk set: NIFTYBEES, BANKBEES, JUNIORBEES, ITBEES, PSUBNKBEES, PHARMABEES, MON100, GOLDBEES; defensive
  (hurdle and fallback) LIQUIDBEES. All `Instrument(..., Market.IN, "NSE", "INR")`.
* Eligible: 253 complete adjusted closes, 20-session **median** traded value >= INR 1 crore (1e7), no
  +50%/-60% raw or adjusted jump in 253 sessions. Ineligible momentum is NaN.
* The top 3 eligible risk ETFs whose momentum beats LIQUIDBEES' get 1/3 each; unfilled slots go to LIQUIDBEES.
* LIQUIDBEES ineligible: `RebalanceSkipped` (so `target_weights` returns `[]`, no orders, reason in
  `last_diagnostics["skipped"]`); on an initial build it raises `ValueError` instead.

### `USEtfDualMomentumStrategy` (`us_etf_dual_momentum`) — research account `etf_dual_momentum`

Risk set SPY, QQQ, IWM, XLB, XLC, XLE, XLF, XLI, XLK, XLP, XLRE, XLU, XLV, XLY, IEF, TLT (research `ETF_RISK`;
RSP is not traded); defensive BIL. Exchanges NYSEARCA (QQQ/IEF/TLT: NASDAQ), currency USD. Eligibility is
only 253 complete adjusted closes. Same top-3 / hurdle / skip / initial rules with BIL.

### `USCoreSatelliteStrategy` (`us_core_satellite`) — research account `core80_satellite20`

`USCoreSatelliteStrategy(universe_provider, holdings_provider=None, config=USCoreSatelliteConfig(), *, strategy_id=..., core_instrument=None, instrument_factory=None)`

* SPY 0.8 core plus up to 50 stocks at 0.004 each (total 1.0).
* Rank: close >= $10, top 500 by 63-session mean dollar volume, 253 complete adjusted closes,
  0 < volatility <= 80%, no raw +50%/-60% jump in 253 sessions, momentum descending; buffer rank 100.
* Fewer than 50 eligible names leaves the remainder in cash (research behaviour, `require_full_count=False`).

### `BuyAndHoldStrategy` (`in_buy_hold` = NIFTYBEES, `us_buy_hold` = SPY)

`BuyAndHoldStrategy(instrument, holdings_provider=None, *, strategy_id=None, rebalance=RebalancePolicy(month_end=False), lookback_calendar_days=14)` — weight 1.0; the instrument is required.

As an app-config sleeve its cadence is the only configurable item (`params = { rebalance = ... }`):

* `"initial_only"` (default, research): `RebalancePolicy(month_end=False, initial_build=True)` — bought once
  when the account holds none of it; it still contributes its full target whenever another sleeve makes the
  account due, so it is re-weighted at those rebalances anyway.
* `"month_end"` (production IN index sleeve): `RebalancePolicy(month_end=True, initial_build=False)` — due at
  every month end (re-weighted to its allocation together with the other sleeves) and **never** due mid-month,
  so a missing/failed position cannot trigger a mid-month rebalance of the whole account.

## Sleeve allocator

```python
from decimal import Decimal
from trading_system.strategies import SleeveAllocator, build_strategy

held = lambda: account_symbols()                       # one account, shared by all sleeves
in_core = SleeveAllocator("IN-core", [
    (build_strategy("in_momentum", universe_provider=nse_universe, holdings_provider=held), Decimal("0.5")),
    (build_strategy("in_etf_dual_momentum", holdings_provider=held), Decimal("0.3")),
    (build_strategy("in_buy_hold", holdings_provider=held), Decimal("0.2")),
])
targets = in_core.target_weights(as_of, data)
```

* Allocations must be positive and sum to <= 1; sleeves must share one market and have unique ids.
* Combined weight per symbol = sum over sleeves of `allocation x sleeve weight` (each product truncated to
  1e-10), single `strategy_id` (e.g. `IN-core`), reason lists the contributing sleeves.
* **Due if ANY sleeve is due**; when due **all** sleeves are recomputed with `compute_targets`, so the combined
  list is complete (a not-due buy-and-hold sleeve still contributes its 1.0 target and is not liquidated).
* If any sleeve raises `RebalanceSkipped` the whole combined rebalance is skipped (`[]`), because a partial
  list would liquidate that sleeve's holdings. Other errors propagate.
* `last_diagnostics["sleeves"][sleeve_id]` holds each sleeve's diagnostics; `due_sleeves(as_of, data)` lists
  which sleeves triggered. `combine_sleeves(strategy_id, [(sleeve_id, allocation, targets), ...])` is the pure
  merge function (rejects mixed signal dates and conflicting `Instrument`s for one symbol).

### Scheduled sleeve mix (dated sleeves)

`Sleeve(strategy, allocation, effective_from=None, effective_until=None)` is active for signal sessions in
`[effective_from, effective_until)`; in the app config the same keys go on `[[<M>.sleeves]]` entries (TOML dates).
This switches a market's mix at one month-end rebalance without touching earlier sessions:

* On a session `as_of` only the sleeves active on `as_of` exist. Sessions before a changeover behave exactly as
  without the new sleeves - in particular a new sleeve (holding none of its symbols) can never fire its
  initial-build rule early.
* Every period between changeovers is validated like a plain allocator (at least one sleeve, unique ids,
  allocations > 0 summing to <= 1); the same strategy may appear in consecutive periods (e.g. 0.5 then 1.0).
* A changeover date must be the **last session of its month** on the market calendar (the month-end signal).
  It is checked on every session of that month; otherwise `ValueError` (the run fails, no orders) - e.g. if an
  exchange declares a late holiday on the planned date, move the date to the new month-end session.
* On the changeover session the account is due even if no new sleeve is: all newly active sleeves are
  computed and the planner sells holdings of retired sleeves (no longer in the target list).
* `last_diagnostics["regime"]` shows the active period and mix; `"changeover": true` marks the switch.
* `last_diagnostics["sleeve_targets"]` records per-sleeve target symbols on every rebalance; the app factory
  persists this in `ops.sqlite` and intersects each sleeve's latest targets with live broker holdings (following
  NSE symbol renames) so multiple stock sleeves (`in_low_vol` and `in_momentum_v1`) keep isolated rank-60
  incumbent buffers.
* Instruments of every scheduled sleeve (past and future) stay *required* for the data quality gate.

Production (paper) from the 2026-11-30 month end: IN `in_buy_hold` (NIFTYBEES, `rebalance = "month_end"`) 0.4
+ `in_low_vol` 0.3 + `in_momentum_v1` 0.3; US `us_buy_hold` (SPY, `rebalance = "month_end"`) 1.0 (ETF dual
momentum and US core-satellite are retired). See
[decisions/2026-11-strategy-mix.md](decisions/2026-11-strategy-mix.md). Preview the changeover orders on a
copy of the production state with `python scripts\changeover_dry_run.py --source var\paper --work <empty dir>`.

## Registry

`build_strategy(name, market=None, **deps)` with names `in_momentum`, `in_momentum_v1`, `in_low_vol`,
`in_etf_dual_momentum`, `in_buy_hold`, `us_etf_dual_momentum`, `us_core_satellite`, `us_buy_hold`
(`STRATEGY_NAMES`). `strategy_id` defaults to the name; `market` (optional) must match; stock strategies
require `universe_provider`; unknown deps raise `TypeError`.

## Deviations from the research runners

* **Quantities and costs**: research simulated fractional synthetic total-return units with its own cost
  model (`india_momentum.trade_cost`, ADV-tiered US rates). Production only emits target weights; the OMS
  converts them to quantities - whole shares (lot sizes) in India, fractional shares (0.000001 share) in the
  U.S. paper accounts - and broker cost models apply real fees. Rounding leaves small cash residuals;
  in India small targets may round to zero shares (reported as skipped targets).
* **Universe**: research ranked the full official listed universe (NSE `EQUITY_L` / Nasdaq Trader lists)
  fetched itself; production ranks the injected `universe_provider` pool plus held stocks. A prefilter that
  is stricter than the research filters changes results.
* **Candidate data failures**: research refused the whole run on any stock fetch failure (India) or disclosed
  missing raw histories (US). Production excludes failing candidates, records them, and refuses only above
  `max_candidate_failure_fraction`.
* **US audited jump flags**: research OR-ed a manually audited `unresolved_price_jumps.csv`; production uses
  only the price-derived jump flags (the data layer's quality gate separately blocks unexplained jumps).
* **Volatility at the signal row** is computed exactly (two-pass std of the last 63 adjusted returns) instead
  of pandas' online rolling std. They agree to ~1e-15 except for zero-variance (flat) series, where pandas
  leaves a history-length-dependent residue (~1e-8) that made research count a flat stock as `vol > 0`; the
  port reports exactly 0 and excludes it. Parity tests document this artifact.
* **Data basis**: `close`/`adj_close`/`volume` come from the production provider (Yahoo-adjusted basis,
  quality-gated) rather than research's own Yahoo/NSE caches with research split corrections.
* **Calendar**: sessions come from `data.trading_calendar` (verified NSE/NYSE calendars) instead of the
  research holiday snapshots; month-end logic is identical given the same sessions.
* **Skipped ETF rebalance inside a sleeve allocator** skips the whole combined rebalance (research rebalanced
  the stock account and skipped only the ETF account).
* **Incumbent order** for the buffer is alphabetical (research used ledger insertion order); this only matters
  if more than `holdings` held stocks qualify for the buffer (e.g. manual positions in the same account).

## Tests

`python -m pytest tests/strategies -q` — deterministic synthetic fixtures (230 NSE + 530 US random-walk stocks
with injected jumps, splits, gaps, short histories, low prices, wild volatility, stale feeds, flat prices and
a quality-gate failure; all research ETFs) served through a fake `MarketDataProvider`. Parity tests call the
real `make_pending` / `pending_targets` runners on identical data across 13+ chained month ends (buffered
incumbents carried forward) and assert identical symbols, weights (1e-9), full ranking order and filter stage
counts, plus the <30-eligible error, LIQUIDBEES/BIL hurdle fallback and skip rules, and month-end parity with
`month_end` / `is_month_end` / `monthly_signal_dates`. Research modules are imported read-only with bytecode
writing disabled.
