# Risk management (`trading_system/risk`)

Paper-first, fail-closed risk layer for a long-only cash portfolio of Indian
(NSE) and U.S. equities/ETFs. It implements the `RiskEngine` protocol from
`trading_system/core/interfaces.py` with the shared models in
`trading_system/core/models.py`. No margin, shorting or derivatives are ever
approved: RBI's Liberalised Remittance Scheme (LRS) does not permit overseas
margin trading, and the Indian book is run as delivery-only cash.

Dependencies: Python 3.12 standard library, `pydantic` v2, and optionally
`PyYAML` for YAML configs (TOML/JSON need nothing extra). Tests use `pytest`
and, when installed, `hypothesis`.

```
trading_system/risk/
  config.py        validated configuration (pydantic, extra keys forbidden)
  engine.py        DefaultRiskEngine: orchestration, state, reservations, audit
  rules.py         gate rules + monotone sizing rules (the rule catalogue)
  portfolio.py     drawdown levels, daily loss, volatility-target scaler
  market_hours.py  session/holiday/MOO-window checks and fee estimates
  kill_switch.py   latching file/flag/programmatic kill switch
  audit.py         hash-chained append-only JSONL audit log + verifier
  state.py         persisted engine state (atomic JSON)
  lrs.py           LRS remittance + TCS tracker
  cli.py           operator CLI (python -m trading_system.risk)
  examples/        risk.example.yaml, risk.example.toml
```

## Quick start

```python
from decimal import Decimal
from trading_system.risk import DefaultRiskEngine, load_config, calendar_from_provider

engine = DefaultRiskEngine(
    load_config("trading_system/risk/examples/risk.example.yaml"),
    trading_day=calendar_from_provider(market_data_provider),   # required in PAPER/SANDBOX/LIVE
    fx_rate=lambda src, dst: fx_table.get((src, dst)),          # only for cross-currency accounts
)
engine.set_start_of_day_equity("paper-in", broker_prior_close_equity, risk_day)  # once per risk day
decision = engine.check(order, account_snapshot, {"NIFTYBEES": Decimal("280.45")})
if decision.approved:
    qty = decision.adjusted_quantity or order.quantity
    broker.submit(order if qty == order.quantity else dataclasses.replace(order, quantity=qty))
```

`DefaultRiskEngine()` with no arguments uses safe defaults entirely in memory
(suitable for backtests). For paper/live runs set every entry under `paths:`
so state, audit log and kill switch survive restarts.

## OMS integration contract

1. Construct one engine per state file. With `paths.state_path` set the
   engine takes an OS-level single-writer lock; a second engine on the same
   state rejects every order. Call `engine.close()` (or use `with`) on shutdown.
   In PAPER/SANDBOX/LIVE (`require_durable_paths_in`) the state, audit-log and
   kill-switch paths must all be set; in-memory operation is for backtests.
2. In PAPER/SANDBOX/LIVE (`require_calendar_in`) an exchange holiday calendar
   is mandatory: pass `trading_day=calendar_from_provider(data_provider)` or
   list the year's holidays under `markets.<M>.holidays`. Weekday-only
   fallback is never trusted outside backtests.
3. Call `check(order, account, prices)` once per order immediately before
   submission. `prices` maps `symbol` (or `"MARKET:SYMBOL"`, which wins when
   both are present) to the reference price — the last close or latest mark in
   the instrument currency — and must cover **every holding** (an unpriced
   holding blocks buys). The snapshot's timezone-aware `as_of` must be within
   `limits.max_account_age_seconds` of now.
4. `RiskDecision.approved` is the only go/no-go signal. `reasons` always
   explains the outcome (all violations are listed together, not just the
   first; approvals may carry warnings). `adjusted_quantity` is `None` unless
   the engine downsized the order (`limits.allow_downsize: true`); then submit
   exactly that quantity.
5. Report `engine.on_fill(fill)` for every fill and
   `engine.on_order_closed(client_order_id, status)` when an order is
   cancelled/rejected/expired. These release cash and sell-quantity
   reservations and maintain per-strategy books. Fills are de-duplicated by
   `broker_order_id|quantity|price|filled_at`. A fill for an order the engine
   never approved, a fill arriving after the order was closed (applied, since
   it happened), or one whose side/instrument differs or that overfills trips
   the kill switch (`reconciliation failure`). Reservations are **never**
   released on a timer: an order left open longer than
   `paths.stale_order_hours` blocks all new orders until it is reconciled.
   While the engine is latched (see *State*), `on_fill`/`on_order_closed`
   raise `RiskStateError`; replay them after recovery (duplicates are ignored).
6. Call `engine.set_start_of_day_equity(account_id, equity, day)` each risk
   day (see below) with the broker's prior-close equity before buying. Without
   a pinned baseline, buys are blocked outside backtests
   (`portfolio.allow_inferred_start_of_day: false`, the default); setting it to
   `true` falls back to the last equity the engine saw on an earlier risk day,
   or the first snapshot ever — both flagged as inferred in the reasons.
7. When `strategies.allocations` is configured, holdings must be attributed to
   strategies: fills attribute automatically; pre-existing holdings need
   `engine.attribute_position(account_id, strategy_id, "IN:INFY", qty, reason,
   actor)`. Unattributed holdings block buys, and a strategy can only sell what
   it owns.
8. `engine.portfolio_status(account, prices)` returns a
   `PortfolioRiskStatus` (drawdown, active level, daily return, vol scale,
   effective gross cap, sector weights) for dashboards and notifications;
   strategies may scale target weights by `effective_gross_cap`.

The `client_order_id` must be unique across all accounts; IDs are remembered
for `paths.order_record_retention_days` after the order closes. Only
**approved** IDs count as duplicates, so a rejected order may be corrected and
resubmitted under the same ID.

## Decision flow

```mermaid
flowchart TD
  A[check order] --> B{engine healthy? state, audit chain, single-writer lock}
  B -- no --> R[reject + audit]
  B -- yes --> C{kill switch active?}
  C -- yes --> R
  C -- no --> D[observe snapshot: HWM, start-of-day equity, equity history]
  D --> E{portfolio breach requires kill switch?}
  E -- yes --> K[activate kill switch] --> R
  E -- no --> F[gate rules + sizing rules at full quantity]
  F --> G{any violation?}
  G -- none --> H[approve, record reservation]
  G -- sizing only and allow_downsize --> I[binary-search largest lot multiple] --> J{> 0 and >= min notional?}
  J -- yes --> H
  J -- no --> R
  G -- otherwise --> R
  H --> S[persist state] --> L[append audit] --> O[return decision]
```

Any exception, a failed state save or a failed audit append turns the outcome
into a rejection and rolls back the reservation. Commits are write-ahead: the
state is saved with a `pending` marker, the audit record is appended, then the
marker is cleared (also checkpointing the audit `seq`). A crash in between
leaves the marker, and the engine refuses to trade at the next start until an
operator reconciles and runs `state clear-pending`.

## Rule catalogue

Gate rules do not depend on quantity. Sizing rules are monotone in quantity
(if `q` fails, every larger `q` fails), which is what makes downsizing exact.
Money is compared in the account currency. "≤" means the exact boundary is
allowed and anything beyond it is rejected; each boundary has a test.

| Rule | Applies to | Config | Passes when |
|---|---|---|---|
| Mode | all | `allowed_modes` (default BACKTEST, PAPER, SANDBOX) | order mode allowed **and** equals account mode |
| Order sanity | all | — | qty > 0, multiple of `lot_size` (fractionable instruments: multiple of `qty_step`); LIMIT has positive on-tick price; other types carry no limit; IDs non-empty; market configured |
| Restricted list | buys (and sells unless `allow_reducing_sells`) | `restricted.blocked`, `restricted.allowed` | symbol not blocked; on allow-list if one is set. Entries are `SYMBOL` or `MARKET:SYMBOL`, case-insensitive |
| Market hours | all | `markets.<M>.*`, `require_calendar_in` | holiday calendar available in the required modes; MARKET/LIMIT: trading day and `open ≤ t < close` in exchange time (DST-aware). MOO: outside the session, at least `moo_cutoff_minutes` before the next open and at most `moo_max_lead_hours` (elapsed time) ahead |
| Stale/skew | non-backtest | `max_order_age_seconds`, `max_account_age_seconds`, `max_clock_skew_seconds` | order and account snapshot are fresh, timezone-aware and not in the future beyond the skew |
| Duplicate | all | `duplicate_window_seconds` | ID never approved (any account); no identical order (account, strategy, instrument, side, qty, type, limit) approved within the window (`≤` window is a duplicate) |
| Reference price / FX | all | `fx_rate` hook | positive reference price; FX available for cross-currency |
| Price collar | LIMIT | `price_collar_pct` | `|limit / reference − 1| ≤ collar` |
| Account | all | — | equity > 0; cash ≥ 0 for buys (negative cash = borrowing) |
| Orders per day | all | `max_orders_per_day` | approved orders for this market on its exchange-local session day `<` cap; MOO orders submitted outside the session count against the session they target |
| Strategy known | all | `strategies.allocations`, `require_known_strategy` | strategy has an allocation when allocations are configured |
| Portfolio blocks | buys | `portfolio.*` | no daily-loss breach today, no halt level |
| Max positions | buys of new instruments | `max_positions` | holdings + pending new instruments `<` cap |
| Reconciliation | all | `paths.stale_order_hours` | no approved order open longer than the limit |
| Valuation | buys | — | every holding has a positive price |
| Attribution | buys | `strategies.allocations` | every holding is attributed to strategies |
| Start of day | buys (non-backtest) | `portfolio.allow_inferred_start_of_day` | today's daily-loss baseline was pinned with the broker's prior close (or inferred baselines are allowed) |
| Durable paths | modes in `require_durable_paths_in` | `paths.*` | state, audit log and kill-switch state are file-backed |
| Order notional (sizing) | all | `max_order_pct_equity`, `markets.<M>.max_order_notional` | `qty × price ≤ min(pct × equity, absolute × fx)` |
| Turnover (sizing) | all | `max_turnover_pct_per_day` | this market's approved notional for the session day + order `≤ pct × start-of-day equity` |
| No shorting (sizing) | sells | — | `qty ≤ held − pending sells`, and with allocations `qty ≤ min(held, strategy book) − strategy's pending sells` |
| Position weight (sizing) | buys | `max_position_weight` | `(position + pending buys + order) / equity ≤ cap` |
| Gross exposure (sizing) | buys | `max_gross_exposure` (≤ 1, validated) | `(positions − same-open sells¹ + pending buys + order) / equity ≤ min(cap, drawdown cap) × vol scale` |
| Cash (sizing) | buys | `cash_buffer_pct`, `markets.<M>.fees` | `notional + est. fees ≤ cash + same-open sell proceeds¹ − reserved − buffer × equity` |
| Strategy allocation (sizing) | buys | `strategies.allocations` | `(strategy book value + pending + order) ≤ allocation × equity` |
| Sector (sizing) | buys | `portfolio.sectors` | `(sector value + pending + order) / equity ≤ max_sector_weight` (or `max_unclassified_weight` for unmapped symbols) |
| Min notional | final qty | `markets.<M>.min_order_notional` | `notional ≥ floor`, except a sell that (with pending sells) closes the whole position |

¹ Only with `limits.credit_pending_sells = true` (enabled in the packaged `risk_in.toml` / `risk_us.toml`)
and only for MOO buys: MOO sells of the same market and trading day (the same opening auction) that are
still open and were approved within `max_order_age_seconds` (the current planning run) fund the buy.
Credited value = reference price × (1 − `market_order_price_buffer_pct`) per share; proceeds also net of the
sell's estimated fees. A sell the risk engine rejected is never recorded, a withdrawn one is removed, and a
sell the broker does not accept is revoked (`revoke_sell_credit`): the executor then withdraws and
re-checks every later buy, which is trimmed or rejected against the cash actually available. The paper
simulator fills MOO sells before buys at the open and refuses a buy it cannot fund, so cash never goes
negative. The application factory forces the flag **off for every broker except the paper simulator**
(`app.factory.SELL_CREDIT_BROKERS`): real broker APIs may send fractional MOO orders as DAY orders that execute
after the auction, give paper accounts margin buying power, or (cash accounts) reject buys funded by
pending sells - so a credited buy could fill on margin or be lost instead of trimmed.
Without the flag a rebalance that switches holdings can only buy with the cash it had before the open.

Sizing price: the limit price for LIMIT orders; for MARKET/MOO buys the
reference price × (1 + `market_order_price_buffer_pct`); for MARKET/MOO sells
the reference price. Fees are estimated as
`max(min_per_order, fixed + notional × bps / 10 000)` per side. Default fee
figures (India ≈ 12 bps buy, 11 bps + ₹20 DP sell for delivery; U.S. 5 bps,
$1 minimum) are conservative placeholders — verify against your broker.

Positions without a price are valued at `avg_cost` for reporting only; any
unpriced holding blocks new buys. A short position in a snapshot is treated as
a broken invariant and every order is rejected.

## Portfolio controls

- **Daily loss limit** — `daily_return = equity / start_of_day_equity − 1`.
  Days are *risk days* running from `portfolio.day_boundary` (default 06:00
  in `portfolio.timezone`, Asia/Kolkata) to the next boundary, so neither the
  NSE session nor a U.S. session (which crosses midnight IST) is split. At
  `≤ −daily_loss_limit_pct`, new buys are blocked for the rest of that risk
  day (latched even if equity recovers); sells remain allowed. With
  `daily_loss_action: kill_switch` the kill switch is tripped instead.
- **Drawdown from high-water mark** — HWM is the highest equity ever observed
  (persisted). `drawdown_levels` are evaluated deepest-first:
  `drawdown ≥ level.drawdown` caps gross exposure at
  `level.max_gross_exposure` (buys only; reductions always allowed). A level
  with `kill_switch: true` trips the kill switch. Levels must be strictly
  increasing in drawdown with non-increasing caps.
- **Volatility target** — annualised realised volatility of daily equity
  returns over `lookback_days`; scale `= clip(target / realised, min_scale, 1)`.
  It never exceeds 1 (no leverage) and is 1 until `min_observations` returns
  exist. The effective gross cap is `min(max_gross_exposure, drawdown cap) ×
  scale`. `vol_target_scale(returns, cfg)` is also usable directly by
  strategies.
- **Concentration/sector** — per-instrument weight (`max_position_weight`),
  `max_positions`, and sector caps from `portfolio.sectors.sector_map`
  (`SYMBOL` or `MARKET:SYMBOL` → sector). Unmapped symbols form an
  `UNCLASSIFIED` bucket with its own optional cap.

## Kill switch

- Activate programmatically (`engine.activate_kill_switch(reason, actor)`),
  from the CLI, or by creating the flag file (`paths.kill_switch_flag_path`),
  whose text becomes the reason. Portfolio controls activate it automatically.
- Activation is **latched** into `paths.kill_switch_state_path`; deleting the
  flag file does not resume trading, and restarts keep it active. An
  unreadable or malformed state file counts as active, as does a file that
  disappears while an engine is running or that is missing after the engine
  has run before (an `engine_started` audit record exists). Portfolio controls
  and fill reconciliation failures activate it automatically. Transitions
  take an inter-process lock, so concurrent activate/reset calls cannot lose
  an activation.
- While active, **every** new order (buys and sells) is rejected with
  `kill switch active: <reason>`. Cancelling existing orders is the OMS's job.
- Reset only with an explicit reason (≥ 5 characters) and operator name. The
  reset is written to the audit log (with the previous reason and source)
  **before** the switch is cleared, so a failing audit leaves it active; the
  flag file is removed.

```powershell
python -m trading_system.risk kill-switch status   --config risk.yaml   # exit 1 when active
python -m trading_system.risk kill-switch activate --config risk.yaml --reason "broker outage"
New-Item -ItemType File $HOME\.paper-trading\risk\KILL                  # same effect, no Python
python -m trading_system.risk kill-switch reset    --config risk.yaml --reason "outage resolved, positions reconciled" --actor harsh
```

## Audit log

`paths.audit_log_path` is append-only JSONL, fsynced per line. Every record
has `seq`, `ts`, `event`, `prev_hash` and `hash` (SHA-256 over the canonical
record), so edits, deletions and reordering are detectable. Appends take an
inter-process lock and re-read the chain tail, so the CLI and a running engine
extend one chain. The engine verifies the whole chain at start-up
(`paths.verify_audit_on_start`) and refuses to trade on a broken chain; the
state file checkpoints the last audit `seq` after every commit, so truncation
is detected too.

```powershell
python -m trading_system.risk audit verify --config risk.yaml
```

Events: `engine_started`, `decision` (order, approved, reasons,
adjusted quantity, metrics such as reference price, notional, estimated fees,
reserved cash, drawdown, vol scale, snapshot `as_of`, config fingerprint),
`fill`, `fill_duplicate`, `fill_inconsistent`, `fill_unknown_order`,
`order_closed`, `position_attributed`, `daily_loss_breach`, `sod_equity_set`,
`state_initialized`, `state_pending_cleared`, `kill_switch_activated`,
`kill_switch_reset`, `kill_switch_reset_failed`. Decimals
are written as strings. Rotate by archiving the file together with the state
file while the engine is stopped and running `state init`.

## State

`paths.state_path` holds per-account HWM, start-of-day equity and its source,
daily-loss latch, equity history, approved-order records (reservations,
per-market daily counters, duplicate fingerprints, fill keys), per-strategy
books and the audit checkpoint. Writes are atomic (temp file + fsync +
replace). The first engine run creates the file. A corrupt, unknown-version or
— after a prior run — missing file makes the engine reject every order. Restore
it from backup; only if that is impossible, reconcile open orders and run:

```powershell
python -m trading_system.risk state init --config risk.yaml --reason "state lost; open orders reconciled"
```

This resets HWM, reservations and daily counters and **activates the kill
switch** (`source: state_init`). Reconcile orders and positions with the
broker, re-pin start-of-day equity, re-attribute holdings, then reset the kill
switch with a reason. If start-up reports an incomplete transaction instead,
check the broker for the last order/fill and run
`state clear-pending --config risk.yaml --reason "..."`, which also activates
the kill switch until you reset it after reconciliation. An audit log that
shrinks below the checkpoint while the engine runs latches it immediately.

## LRS tracker

`LRSLedger` tracks INR→USD remittances per Indian financial year
(1 April–31 March, labels like `FY2026-27`) against the LRS limit of
USD 250,000 per resident individual per year, and estimates TCS.

- `check(inr, usd, date, purpose)` is a pure pre-check; `record(Remittance)`
  appends to the JSONL ledger only if allowed (exact limit allowed, one cent
  over refused). Duplicate IDs and malformed ledger lines raise.
- TCS estimate: cumulative INR across **all** purposes in the year counts
  toward the threshold; each remittance's TCS is
  `rate(purpose) × max(0, after − max(threshold, before))`, rounded to paise.
- Defaults: threshold ₹10,00,000 and 20 % for investment purposes, as
  understood for FY 2025-26 onwards. **These are configurable and UNVERIFIED**
  (`lrs.tcs_rates_verified: false` adds a warning to every result) — confirm
  with your bank or tax adviser. TCS is creditable against income tax; it is
  a cash-flow cost, not a final tax.
- The ledger only knows what you record: remittances through other banks or
  for other purposes (travel, gifts, education) share the same USD 250k limit.

```powershell
python -m trading_system.risk lrs check   --config risk.yaml --inr 850000 --usd 10000 --date 2026-11-07
python -m trading_system.risk lrs record  --config risk.yaml --id SBI-REF-123 --inr 850000 --usd 10000 --date 2026-11-07
python -m trading_system.risk lrs summary --config risk.yaml --fy FY2026-27
```

## Configuration

Formats: `.yaml`/`.yml` (PyYAML), `.toml`, `.json`. Unknown keys, out-of-range
fractions, `max_gross_exposure > 1`, allocations summing above 1, bad
timezones, non-monotone drawdown levels and unquoted YAML times (PyYAML reads
`15:30` as the integer 930) are rejected. Relative paths resolve against the
config file's folder; `~` and environment variables are expanded. Omitted
sections fall back to the defaults in `config.py`; note that a `markets`
mapping replaces the default markets, so a config listing only `IN` rejects
U.S. orders. See `examples/risk.example.yaml` (annotated, all sections) and
`examples/risk.example.toml` (minimal).

```powershell
python -m trading_system.risk validate-config trading_system\risk\examples\risk.example.yaml
python -m trading_system.risk schema > risk.schema.json
```

## Testing

```powershell
python -m pytest tests\risk -q
```

Table-driven tests cover every rule with its exact boundary; hypothesis
property tests (skipped if hypothesis is absent) check that approved orders
never breach hard limits, approval is monotone in quantity, downsizing returns
the largest feasible lot multiple, and order sequences never oversell or
overspend. Kill-switch, audit tamper detection, restart persistence, CLI and
LRS behaviour are tested separately.

## Assumptions and limitations

- Single writer per state file, enforced with an OS lock (released if the
  process dies). The kill switch, audit log and LRS ledger are safe across
  processes. Multiple engines on *different* state files for the same broker
  account would not see each other's reservations — don't do that.
- Exposure limits use the supplied account snapshot and prices; freshness is
  checked, correctness is not. HWM and daily returns are not adjusted for
  deposits/withdrawals — pin start-of-day equity and expect HWM to rise after
  a deposit.
- Exchange holidays come from `markets.<M>.holidays` and/or the injected
  `trading_day` hook (e.g. the data package's calendar). With the hook, the
  calendar also decides weekends, so a weekend special session (Budget-day
  Saturday/Sunday, Muhurat) is a trading day for the MOO window and for
  per-session order/turnover counts, as in the scheduler and the paper replay.
  Session times come from the optional `session_hours` hook (the app passes the
  exchange calendars: special-session hours, early closes), else from config.
- Account-level controls (daily loss, drawdown) use risk days
  (`portfolio.day_boundary`); order-count and turnover limits use each
  exchange's local session day.
- Fills for orders the engine never approved trip the kill switch and cannot
  be attributed; with allocations configured the resulting holding blocks buys
  until `attribute_position` is called.
- Records appended by other processes after the engine's last commit (e.g. a
  CLI kill-switch activation) are not covered by the truncation checkpoint;
  back up the audit log off-machine.
- Fee and TCS figures are estimates, not tax or brokerage advice.
- Cross-currency accounts require an `fx_rate` hook; without it such orders
  are rejected.
- The engine approves orders; it does not cancel open orders when the kill
  switch trips — the OMS must do that.
