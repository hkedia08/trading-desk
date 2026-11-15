# Broker adapters and order management

Packages: `trading_system/broker` (broker adapters and shared infrastructure) and
`trading_system/oms` (order lifecycle). Both implement and consume the frozen contracts in
`trading_system/core` (`Broker`, `RiskEngine`, `Order`, `Fill`, `AccountSnapshot`, ...).
Standard library only at runtime; `keyring` is optional.

> **Paper first.** Every adapter defaults to a non-live mode. Nothing in this slice places a
> real-money order unless an operator deliberately sets two independent switches (see below).

## Safety model

| Adapter | Default mode | Non-live meaning | LIVE requires |
|---|---|---|---|
| `PaperBroker` | `PAPER` | Local SQLite simulator (`PAPER`, `SANDBOX`, `BACKTEST`) | LIVE is never possible |
| `KiteBroker` (Zerodha, India) | `SANDBOX` | **Dry-run**: validates, audits the exact payload, never sends writes | `allow_live=True` **and** `TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK` |
| `AlpacaBroker` (U.S.) | `PAPER` | `https://paper-api.alpaca.markets` (`SANDBOX` is the same) | `allow_live=True` **and** `TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK` |
| `DhanBroker` (DhanHQ, India) | `SANDBOX` | `https://sandbox.dhan.co/v2` (endpoint `SANDBOX`) or local **dry-run** (endpoint `DRY_RUN`, writes never sent) | **Not wired**: LIVE and the production host `api.dhan.co` are refused |
| `IBKRBroker` (U.S.) | `PAPER` | IB Gateway paper `127.0.0.1:4002` (TWS paper 7497); paper (`D…`) accounts only | **Not wired**: LIVE, ports 4001/7496 and non-paper accounts are refused |

* `safety.resolve_mode` raises `LiveTradingNotAuthorizedError` at **construction** if either switch
  is missing, so misconfiguration fails before any order exists.
* `safety.ensure_order_mode` rejects any order whose `Order.mode` differs from the broker's mode
  (a `LIVE` order can never ride a paper broker, and vice versa).
* Alpaca refuses a non-live `base_url` that points at the live host.
* Zerodha has no official sandbox; dry-run is the only non-live Kite mode. Read-only calls
  (`get_account`) may still reach the API in dry-run when credentials are present.

## Credentials

Read by `credentials.get_secret`: environment variable first, then the OS keyring service
`trading_system` (if the optional `keyring` package is installed). Values are never logged,
never written to the audit log, and adapter `repr()`s are redacted. `.gitignore` already
excludes `.env*`, `secrets/` and key files; never commit credentials.

| Variable | Used by |
|---|---|
| `KITE_API_KEY`, `KITE_ACCESS_TOKEN` | Kite reads (dry-run) and all LIVE calls |
| `KITE_API_SECRET` | Kite daily token exchange only |
| `KITE_USER_ID` (optional) | Kite `AccountSnapshot.account_id` |
| `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY` | Alpaca (paper keys for paper, live keys for live); the sandbox factory also accepts the secrets-CLI names `alpaca_key_id` / `alpaca_secret_key` |
| `TS_DHAN_CLIENT_ID`, `TS_DHAN_ACCESS_TOKEN` (keyring `dhan_client_id`, `dhan_access_token`) | DhanHQ sandbox (token valid 24 h; obtaining them now requires a KYC'd Dhan account) |
| *(none)* | IBKR: you log into IB Gateway/TWS yourself; no API key exists and the IBKR password is never stored |
| `TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK` | Second switch for LIVE on any adapter |

Store in the keyring instead of the environment with, e.g.
`python -c "import keyring; keyring.set_password('trading_system', 'KITE_API_KEY', '...')"`, or for the
registry-managed names `python -m trading_system secrets set dhan_access_token` (hidden prompt; `status`
shows presence only).

### Zerodha Kite daily login

Kite access tokens expire daily (around 06:00 IST). Each trading day:

1. Open `trading_system.broker.login_url(api_key)` in a browser and log in. Zerodha redirects to
   your app's registered redirect URL with `?request_token=...`.
2. Exchange it: `exchange_request_token(request_token, api_key=...)` POSTs `/session/token` with
   `checksum = sha256(api_key + request_token + api_secret)` (secret from `KITE_API_SECRET`) and
   returns the access token.
3. Export it as `KITE_ACCESS_TOKEN` for the session (or put it in the keyring). The adapter never
   persists tokens to disk.

## Paper broker (`PaperBroker`)

Deterministic, persistent (SQLite) and idempotent.

* **No look-ahead**: an order fills only in the first `process_session(as_of, bars)` with `as_of`
  strictly after `order.created_at` (signal on close T, fill at open T+1).
* **MOO/MARKET** fill at the bar `open` plus slippage (bps from the cost model) rounded *adversely*
  to the tick. **LIMIT** fills at the open if marketable, else at the limit if `high`/`low`
  trades through it; slippage never makes a limit fill worse than the limit.
* **Partial fills** (optional `max_participation`): each fill is capped at that fraction of bar
  volume, lot-floored; the remainder re-queues (`PARTIALLY_FILLED`).
* **Lot/tick**: quantities must be lot multiples, limit prices on tick.
* Sells process before buys; no shorting (pending sells reserve the position); a buy whose cost
  plus fees exceeds cash is rejected at fill time like a broker RMS check.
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

## Real-broker adapters

**Kite** (`KiteBroker`): Kite Connect v3 REST (`X-Kite-Version: 3`). `MARKET`/`LIMIT` -> variety
`regular`; `MOO` -> variety `amo` MARKET (after-market order sent for the next open; an
approximation, rejected by Kite during market hours). Product `CNC`, validity `DAY`.
Kite has no client order id, so each order gets a `tag` of up to 12 strategy characters + 8 hex
of `sha256(client_order_id)` (SEBI algo-order tagging and crash recovery). Before **every** live
POST the adapter searches today's `GET /orders` by tag, so a retry after a timeout or a process
restart cannot duplicate an order.
The exchange-assigned SEBI algo id (`algo_id=`) is recorded in the audit log only.

**Alpaca** (`AlpacaBroker`): `POST /v2/orders` with native `client_order_id`; `MOO` -> `market` +
`time_in_force=opg`. A 422 duplicate triggers `GET /v2/orders:by_client_order_id` and returns the
existing id (only if symbol/side/qty match). Fills from `/v2/account/activities/FILL` (paginated).
**Fractional caveat:** Alpaca accepts fractional quantities only with `time_in_force=day` (no `opg`),
so a *fractional* MOO is sent as a DAY `market` order. Submitted outside market hours (our 09:00 IST
run) Alpaca queues it and executes it at the next regular-session open - at market just after the
opening auction, not in it (the price can differ slightly from the official open). Whole-share MOO
orders keep `opg`. Alpaca rejects fractional orders for assets it does not mark `fractionable`; the OMS
records the rejection (no retry) and the target shows as rejected in the report. Fractional positions
and fills are parsed exactly (`Decimal`).

### Fractional shares

`Instrument.fractionable` / `Instrument.qty_step` (default `0.000001`) enable fractional quantities;
`Order`/`Fill`/`Position` quantities are `Quantity = int | Decimal` (`trading_system.core.quantity`):
whole amounts are always `int` (so India and every pre-existing order, fingerprint and JSON payload is
unchanged), only genuinely fractional amounts are `Decimal`. Whole-share instruments (all of India,
`lot_size >= 1`) still require multiples of `lot_size`; Kite rejects any fractional quantity.

* **Planner**: with `[US.planner] fractional_shares = true` (packaged paper/sandbox U.S. default) every
  U.S. instrument is planned fractionable: target quantity = floor(investable x weight / price, `qty_step`);
  fractional trades must clear `max(min_notional, fractional_min_notional)` (`min_notional` = USD 50,
  `fractional_min_notional` = USD 1, Alpaca's minimum). India planning is unchanged.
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

**Dhan** (`DhanBroker`, DhanHQ v2 REST): India cash equity/ETF **delivery (CNC)**, whole shares,
`MARKET` (regular) and `MOO` -> `MARKET` with `afterMarketOrder=true` + `amoTime` (`[IN.broker_options]
amo_time`, default `OPEN` = released at 09:15; `PRE_OPEN` joins the pre-open call auction whose price is
the official open). LIMIT is not supported. `securityId` comes from Dhan's official per-segment instrument
list (`https://api.dhan.co/v2/instrument/NSE_EQ`, public, ~1.6 MB), filtered to `EQUITY` rows of type
`ES`/`ETF` (series `EQ` preferred over `BE`; ambiguous symbols refused; ISIN cross-checked when known) and
cached in `<state_dir>/brokers/dhan/dhan_NSE_EQ.json` with provenance (URL, fetch time, SHA-256, row
counts; refreshed daily, stale copy used if the refresh fails). Idempotency: a deterministic
`correlationId` (8 chars of strategy + 20 hex of `sha256(client_order_id)`, <= 30 chars); before **every**
POST the adapter queries `GET /orders/external/{correlationId}` and today's order book and refuses to send
if the answer is ambiguous. Dhan's lookups cover the current day only, so the first send attempt is persisted
(`order_attempts` table of the id map): an order attempted on an earlier IST day that Dhan no longer shows
raises `AmbiguousOrderStateError` - never resent; the OMS keeps it unresolved for manual reconciliation. Rate limits: order writes 8/s, 200/min, 900/h, 6500/day (Dhan: 10/s, 250/min,
1000/h, 7000/day); reads 8/s. Errors: `DH-901/902` -> `CredentialError` (renew the 24 h token),
`DH-904/908/909`, 429, 5xx -> `TransientBrokerError`, `DH-903/905/906` on writes -> `OrderRejectedError`.
`get_account` merges `/holdings` (incl. T1) with today's CNC `/positions`; cash is `/fundlimit`
`availabelBalance` (Dhan's spelling); positions are marked at average cost (no LTP in these APIs).
Dry-run endpoint (`dhan_dry_run`): payload audited as `dhan_dry_run_submit`, never sent.

**IBKR** (`IBKRBroker`, TWS API via the optional `ib_async` package: `pip install -c requirements.lock -e
".[ibkr]"`): PAPER only, U.S. stocks/ETFs. Connects lazily to IB Gateway paper `127.0.0.1:4002`
(`[US.broker_options] host/port/client_id/account`). On every (re)connection it verifies that all managed
accounts are paper (`D…`) and that the account is **cash** (`TradingType-S` = `STKCASH`, else
`BuyingPower` vs `AvailableFunds`); margin/unknown is refused unless `allow_margin_paper_account = true`
(for free-trial paper accounts; buys are still planned from cash). Orders: `MKT`, `tif=OPG` for whole-share
MOO; a **fractional** MOO is sent as a `DAY` market order (IBKR refuses fractional OPG/MOC), like Alpaca.
`orderRef = client_order_id`; before placing, open + completed orders are searched for it (crash-safe, no
duplicates); fills are matched by `orderRef` and carry IBKR's commission when reported. Watchdog: TWS codes
1100/1101/1102 are tracked and every call reconnects (with backoff) when needed, else
`TransientBrokerError`. Base currency: `fx_mode = "usd_cash_only"` (default) counts only USD cash;
`"convert_base"` converts the base-currency cash (e.g. INR) at IBKR's `ExchangeRate`, else the ECB reference
rate, else Yahoo (`broker/fx.py`; rejected when older than 5 days, cached with provenance, audited as
`ibkr_fx_rate`). ib_async reads are bounded (`read_timeout`, default 8 s) and fall back to the session cache,
except the pre-placement duplicate lookup, which refuses to send on timeout - see
[brokers-onboarding.md](brokers-onboarding.md).

**Sandbox selection** (`app/config/sandbox.toml`): `broker` + optional `broker_fallback` per market
(IN: `dhan_sandbox` -> `kite_dry_run`; US: `alpaca_paper`, optionally `ibkr_paper`). The first broker that
can be built binds `markets/<M>/broker_binding.json`; later runs stay on it (state created before bindings
existed counts as the old default: IN Kite, US Alpaca). Switching brokers = archive that directory.
Check with `python -m trading_system broker check --market IN|US --env sandbox` (read-only): each broker
is `OK`, `FAILED` (built but a read failed), `UNAVAILABLE` (e.g. gateway not running) or `NOT CONFIGURED`
(no credentials / optional package); exit 0 only when the broker the next run would use is `OK`.

Kite/Alpaca/Dhan: injectable `HttpTransport` (unit tests never touch the network), an
`OrderIdMap` (SQLite) reserving each id *before* the HTTP call, a `RateLimiter` before every
request, `TransientBrokerError` for timeouts/429/5xx (safe to retry with the same id), estimated
fees on fills (contract notes / FEE activities are authoritative). In LIVE mode a file-backed
`id_map=OrderIdMap("state/kite_ids.sqlite")` is **mandatory** (construction fails otherwise) so
order ids, statuses and fills still map back to `client_order_id`s after a restart; use one for
paper/dry-run too if the process restarts between submit and fill.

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
  `paper_*`, `kite_*`, `alpaca_*` events.

## Limitations

* Fees on Kite/Alpaca fills are model estimates; the broker contract note/FEE activity is
  authoritative, so ledger cash can drift from broker cash by small amounts (`cash_tolerance`).
* Kite crash recovery by tag only covers the current day's order book; MOO uses AMO.
* No order modification/replace; no shorting, margin or derivatives. Fractional shares: U.S. only
  (paper and Alpaca, DAY orders - see above); India is whole shares.
* Corporate actions (splits, bonuses, dividends) are not applied to the paper ledger;
  reconcile and re-baseline (`initialize_ledger(force=True)`) after such events.
* The OMS ledger is single-currency per store; use one OMS store per broker account.
* Dhan and IBKR adapters are sandbox/paper only; LIVE is not wired for either. Dhan positions are marked at
  average cost; IBKR status lookups rely on the gateway's current-day open/completed orders and executions.
* With `fx_mode = "convert_base"` the IBKR USD cash moves with the exchange rate, so OMS cash reconciliation
  can drift beyond `cash_tolerance`; treat it as a paper-test convenience.
* Tests: `python -m pytest tests/broker tests/oms` (mocked HTTP / fake IB client; no network). Opt-in
  smoke tests against the Dhan sandbox and a local IBKR paper gateway:
  `TS_BROKER_SMOKE=1 python -m pytest -q tests/broker/test_broker_smoke.py -rs`.
