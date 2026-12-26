# Paper broker and order management

Packages: `trading_system/broker` (the local paper simulator `PaperBroker`, cost models, audit log, errors,
rate limiter, mode gating) and `trading_system/oms` (order lifecycle). Both implement and consume the frozen
contracts in `trading_system/core` (`Broker`, `RiskEngine`, `Order`, `Fill`, `AccountSnapshot`, ...).
Standard library only at runtime.

> **Paper only.** The only broker in this build is `PaperBroker` (local SQLite; no network writes; modes
> `PAPER` and `BACKTEST`). It refuses `LIVE` at construction (`LiveTradingNotAuthorizedError`), and the
> application factory refuses any other broker or the `live` environment (`LiveNotWiredError`).
> `safety.ensure_order_mode` rejects any order whose `Order.mode` differs from the broker's mode.

## Paper broker (`PaperBroker`)

Deterministic, persistent (SQLite) and idempotent.

* **No look-ahead**: an order fills only in the first `process_session(as_of, bars)` with `as_of`
  strictly after `order.created_at` (signal on close T, fill at open T+1).
* **MOO/MARKET** fill at the bar `open` plus slippage (bps from the cost model) rounded *adversely*
  to the tick; a sell price never rounds below one tick (it cannot slip to zero). **LIMIT** fills at the open if marketable, else at the limit if `high`/`low`
  trades through it; slippage never makes a limit fill worse than the limit.
* **Partial fills** (optional `max_participation`): each fill is capped at that fraction of bar
  volume, lot-floored; the remainder re-queues (`PARTIALLY_FILLED`).
* **Lot/tick**: quantities must be lot multiples, limit prices on tick.
* Sells process before buys; no shorting (pending sells reserve the position); a buy whose cost
  plus fees exceeds cash is rejected at fill time like a broker RMS check. The account is
  cash-only on sells too: a sell whose fees exceed cash plus its own proceeds is rejected with an
  explicit reason and leaves cash and holdings unchanged; a fully funded sell fills normally.
* **Per-order fees**: a per-order minimum commission is charged once, on the first fill of the
  order; later partial fills of the same order pay only the proportional fees. Realized P&L on
  fractional quantities is kept unrounded (the broker and OMS ledger agree).
* Re-processing an `as_of` is a no-op; resubmitting the same `client_order_id` returns the same
  broker id; reusing it with a different payload raises `DuplicateOrderError`.
* `expire_open_orders()`, `mark_to_market()`, `open_orders()`, `positions()`, `realized_pnl()`.

### Cost models (`costs.py`)

Current-rate estimates, dated and sourced, overridable via `IndiaRates` / `USRates`. Default
values come from the single dated registry `trading_system/reference/rates.toml`; a monthly
`rate_staleness` job alerts (never edits) when a rate is overdue for re-verification or a source
page changed. See [reference-rates.md](reference-rates.md).

**India delivery (CNC), Zerodha schedule** - mirrors the research repository's `honest-test/india_momentum.trade_cost`:
zero brokerage; STT 0.1% buy and sell on stocks (rounded to the rupee as on contract notes),
equity ETFs 0.001% sell only, gold/liquid/international ETFs none; stamp duty 0.015% buy;
NSE transaction charge 0.00307% (BSE 0.00375%); SEBI INR10/crore; IPFT INR0.01/crore (NSE);
GST 18% on brokerage + exchange + SEBI + IPFT + DP; DP INR13 per scrip per day on the first
sell (LIQUIDBEES INR9.50). Default slippage 25 bp stocks, 10 bp ETFs (per-symbol overrides).
Security class defaults to *stock* (the most expensive STT case) unless mapped.

**U.S.**: commission-free; on sells only, SEC Section 31 fee $20.60 per $1M (effective
2026-04-04, FY2026 order) and FINRA TAF $0.000195/share capped at $9.79 per trade (2026 schedule),
each rounded up to the cent. Default slippage 5 bp.

Sources are listed in `IndiaRates.sources` / `USRates.sources` (derived from the registry);
re-verify them when the staleness job asks (see [reference-rates.md](reference-rates.md)).

### Fractional shares

`Instrument.fractionable` / `Instrument.qty_step` (default `0.000001`) enable fractional quantities;
`Order`/`Fill`/`Position` quantities are `Quantity = int | Decimal` (`trading_system.core.quantity`):
whole amounts are always `int` (so India and every pre-existing order, fingerprint and JSON payload is
unchanged), only genuinely fractional amounts are `Decimal`. Whole-share instruments (all of India,
`lot_size >= 1`) still require multiples of `lot_size`.

* **Planner**: with `[US.planner] fractional_shares = true` (packaged paper U.S. default) every
  U.S. instrument is planned fractionable: target quantity = floor(investable x weight / price, `qty_step`);
  fractional trades must clear `max(min_notional, fractional_min_notional)` (`min_notional` = USD 50,
  `fractional_min_notional` = USD 1). India planning is unchanged.
* **PaperBroker**: validates multiples of `qty_step`, fills fractional MOO orders at the next open like
  whole ones; cash moves by the exact `qty x price` (the OMS ledger books the same amount, so they
  reconcile); a split keeps the fraction of a fractional holding (whole-share holdings still get
  cash-in-lieu). SEC fee and FINRA TAF apply to fractional sells too (each rounded up to the cent).
* **Risk**: the order-sanity rule checks the `qty_step` multiple; downsizing searches in `qty_step` units.
* **Storage - no migration**: quantity columns are SQLite `INTEGER` affinity; a fractional value is written
  as decimal text and stored as REAL. Any quantity with <= 15 significant digits (6 decimals and up to
  999,999,999 shares) round-trips exactly through an IEEE double and is read back with
  `as_quantity(repr(float))`; existing integer rows load unchanged as `int`. JSON payloads store fractional
  quantities as strings (`"0.385386"`) and whole ones as ints. Covered by a property test.
* **Completion of earlier whole-share skips** (`trading_system/app/completion.py`): when fractional shares
  are on and the strategy is *not* due, the targets the latest planning run skipped only because of whole
  shares are re-emitted with their original weights as buy-only completion targets (never held symbols,
  never sells or liquidations, latest plan only, at most 14 days old; a completion order that ends
  unfilled - rejected, cancelled, expired - is not retried, the next month-end rebalance covers it). Strategies and weights are
  unchanged; this finishes executing the portfolio already decided.

## Order management (`trading_system/oms`)

```python
from decimal import Decimal
from trading_system.broker import AuditLog, PaperBroker
from trading_system.core.models import Market
from trading_system.oms import OmsStore, OrderManager, PlannerConfig

broker = PaperBroker("state/paper_in.sqlite", market=Market.IN, initial_cash=Decimal("1000000"))
audit = AuditLog("state/audit.jsonl")
oms = OrderManager(broker, risk_engine, OmsStore("state/oms.sqlite"), audit,
                   planner_config=PlannerConfig(cash_buffer=Decimal("0.02"), min_notional=Decimal("2000")))

result = oms.rebalance(target_weights, prices)        # after the close: plan + risk + submit (MOO)
broker.process_session(next_open, bars)               # paper only: simulate the open
oms.sync()                                            # fills + statuses -> ledger/state machine
oms.end_of_day_statement(session_date, tz=ist, marks=closes).write("state/statements")
```

* **Planner** (`plan_rebalance`): equity x (1 - `cash_buffer`) x weight / price, floored to
  lot; diff against broker positions; holdings without a target are liquidated
  (`liquidate_unlisted`); trades under `min_notional` are skipped except full exits; buys are
  scaled down (lot-floored) if cash + estimated sell proceeds cannot fund them (with a
  `cost_reserve_bps` fee/slippage reserve). Long-only, gross weight <= `max_gross_weight`,
  single strategy and date per plan. Sells are ordered before buys. Skips are reported.
* **Idempotent ids**: `make_client_order_id(strategy, as_of, symbol, side, qty, run_tag)` is
  deterministic. Re-running the same plan replays (no new broker orders); a *different* plan
  for the same strategy/date raises `RebalanceConflictError` unless a new `run_tag` is given.
* **Risk gate**: every order goes through `RiskEngine.check` with the account snapshot and
  prices. Rejections -> `REJECTED` with reasons; `adjusted_quantity` trims the order (lot-floored)
  before it is sent. The kill switch is checked before planning (`KillSwitchActiveError`),
  before risk, and again before every send attempt; `enforce_kill_switch()` cancels open orders.
* **Lifecycle** (`oms/state.py`), persisted with an event history:
  `NEW -> SUBMITTED -> PARTIALLY_FILLED -> FILLED`, plus `CANCELLED`, `REJECTED`, `EXPIRED`
  (terminal). Illegal transitions raise `InvalidTransitionError`; repeats are no-ops.
* **Retries**: `TransientBrokerError` retried with exponential backoff (`RetryPolicy`) using the
  same `client_order_id`; if attempts are exhausted the order stays `NEW` and
  `resume_pending()` retries it later without re-running risk. Permanent broker errors ->
  `REJECTED`.
* **Stranded approved orders after a crash (paper only)**: if a run crashed after risk approved
  orders but before any send attempt, re-running the *identical* plan sends exactly those orders
  once via `resume_approved_unsent(prices, only_ids)`. This path runs only in `PAPER` mode with the
  real `PaperBroker`, only for the persisted order ids of the same plan hash, market and session
  that have zero send attempts, and only after the kill-switch and run-lock checks. It never
  sends on a fresh or empty plan, an all-risk-rejected run, another market or session, an older
  plan, or an order whose earlier send may have reached the broker (those stay with the
  ambiguous-send rules below).
* **Same-open fills** are booked in broker order: by fill time, then sells before buys, then
  client order id, so the OMS ledger matches the paper broker's cash path.
* **Ambiguous sends are never assumed absent**: once any attempt may have reached the broker,
  the OMS only finalises a `NEW` order (kill switch, cancel, or a later non-rejection error)
  after the broker confirms it is unknown or cancelled. If the broker reports it working, the
  order is adopted as `SUBMITTED` (so `sync`/`enforce_kill_switch` keep managing it); if the
  broker cannot be reached it stays `NEW` with `last_error` set and an `order_state_unresolved`
  audit event. The withdrawal intent is persisted, so `resume_pending()` retries the withdrawal
  and never resends a cancelled or kill-switch-refused order.
* **Fill de-duplication**: fills are keyed on order, broker id, time, side, quantity and price,
  plus an occurrence index for genuinely identical trades in the same batch (auction fills).
* **Rate limit**: a sliding-window `RateLimiter` (default 8/s; `max_per_second` must be < 10 and
  `window` >= 1 s) gates every submission and cancel, below SEBI's 10 orders/second algo threshold.
* **Ledger and reconciliation**: the OMS keeps its own ledger seeded once from the broker and
  updated only from de-duplicated fills. `reconcile()` compares broker vs ledger positions
  (exact) and cash (within `cash_tolerance`) and returns a `ReconciliationReport` listing every
  discrepancy; fills for orders the OMS did not place are reported as unknown.
* **End-of-day statement**: orders by status, fills, gross bought/sold, fees, realized P&L
  (gross of fees), marked positions, cash/equity and the reconciliation, as JSON + Markdown.
* **Audit log** (`AuditLog`): append-only JSONL; every record has `seq`, `prev_hash` and a
  SHA-256 `hash`, so `verify()` detects edits, deletions and reordering. Events include
  `order_created`, `risk_decision`, `submit_attempt`, `submit_transient_error`, `order_status`,
  `fill`, `order_refused_kill_switch`, `reconciliation`, `eod_statement` and broker-level
  `paper_*` events.

## Limitations

* No order modification/replace; no shorting, margin or derivatives. Fractional shares: U.S. only;
  India is whole shares.
* Corporate actions (splits, bonuses, dividends) are not applied to the paper ledger;
  reconcile and re-baseline (`initialize_ledger(force=True)`) after such events.
* The OMS ledger is single-currency per store; use one OMS store per broker account.
* Tests: `python -m pytest tests/broker tests/oms` (no network).
