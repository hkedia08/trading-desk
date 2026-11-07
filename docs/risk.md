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
    trading_day=calendar_from_provider(market_data_provider),   # optional exchange calendar
    fx_rate=lambda src, dst: fx_table.get((src, dst)),          # only for cross-currency accounts
)
decision = engine.check(order, account_snapshot, {"NIFTYBEES": Decimal("280.45")})
if decision.approved:
    qty = decision.adjusted_quantity or order.quantity
    broker.submit(order if qty == order.quantity else dataclasses.replace(order, quantity=qty))
```

`DefaultRiskEngine()` with no arguments uses safe defaults entirely in memory
(suitable for backtests). For paper/live runs set every entry under `paths:`
so state, audit log and kill switch survive restarts.

## OMS integration contract

1. Call `check(order, account, prices)` once per order immediately before
   submission. `prices` maps `symbol` (or `"MARKET:SYMBOL"`, which wins when
   both are present) to the reference price — the last close or latest mark in
   the instrument currency. The account snapshot must be current.
2. `RiskDecision.approved` is the only go/no-go signal. `reasons` always
   explains the outcome (all violations are listed together, not just the
   first). `adjusted_quantity` is `None` unless the engine downsized the order
   (`limits.allow_downsize: true`); then submit exactly that quantity.
3. Report `engine.on_fill(fill)` for every fill and
   `engine.on_order_closed(client_order_id, status)` when an order is
   cancelled/rejected/expired. These release cash and sell-quantity
   reservations and maintain per-strategy books. Reservations not released
   expire after `paths.reservation_ttl_hours` (conservative by design).
4. Optionally call `engine.set_start_of_day_equity(account_id, equity, day)`
   at the open with the broker's prior-close equity; otherwise the first
   snapshot seen on each portfolio day is the daily-loss baseline.
5. `engine.portfolio_status(account, prices)` returns a
   `PortfolioRiskStatus` (drawdown, active level, daily return, vol scale,
   effective gross cap, sector weights) for dashboards and notifications;
   strategies may scale target weights by `effective_gross_cap`.

The `client_order_id` must be unique per account; IDs are remembered for
`paths.order_record_retention_days`. Only **approved** IDs count as
duplicates, so a rejected order may be corrected and resubmitted under the
same ID.

## Decision flow

```mermaid
flowchart TD
  A[check order] --> B{state readable?}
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
into a rejection and rolls back the reservation.

## Rule catalogue

Gate rules do not depend on quantity. Sizing rules are monotone in quantity
(if `q` fails, every larger `q` fails), which is what makes downsizing exact.
Money is compared in the account currency. "≤" means the exact boundary is
allowed and anything beyond it is rejected; each boundary has a test.

| Rule | Applies to | Config | Passes when |
|---|---|---|---|
| Mode | all | `allowed_modes` (default BACKTEST, PAPER, SANDBOX) | order mode allowed **and** equals account mode |
| Order sanity | all | — | qty > 0, multiple of `lot_size`; LIMIT has positive on-tick price; other types carry no limit; IDs non-empty; market configured |
| Restricted list | buys (and sells unless `allow_reducing_sells`) | `restricted.blocked`, `restricted.allowed` | symbol not blocked; on allow-list if one is set. Entries are `SYMBOL` or `MARKET:SYMBOL`, case-insensitive |
| Market hours | all | `markets.<M>.*` | MARKET/LIMIT: trading day and `open ≤ t < close` in exchange time (DST-aware). MOO: outside the session, at least `moo_cutoff_minutes` before the next open and at most `moo_max_lead_hours` ahead |
| Stale/skew | non-backtest | `max_order_age_seconds`, `max_clock_skew_seconds` | `now − created_at ≤ max age` and `created_at − now ≤ skew` |
| Duplicate | all | `duplicate_window_seconds` | ID never approved; no identical order (account, strategy, instrument, side, qty, type, limit) approved within the window (`≤` window is a duplicate) |
| Reference price / FX | all | `fx_rate` hook | positive reference price; FX available for cross-currency |
| Price collar | LIMIT | `price_collar_pct` | `|limit / reference − 1| ≤ collar` |
| Account | all | — | equity > 0; cash ≥ 0 for buys (negative cash = borrowing) |
| Orders per day | all | `max_orders_per_day` | approved orders today `<` cap (portfolio-timezone day) |
| Strategy known | all | `strategies.allocations`, `require_known_strategy` | strategy has an allocation when allocations are configured |
| Portfolio blocks | buys | `portfolio.*` | no daily-loss breach today, no halt level |
| Max positions | buys of new instruments | `max_positions` | holdings + pending new instruments `<` cap |
| Order notional (sizing) | all | `max_order_pct_equity`, `markets.<M>.max_order_notional` | `qty × price ≤ min(pct × equity, absolute × fx)` |
| Turnover (sizing) | all | `max_turnover_pct_per_day` | today's approved notional + order `≤ pct × start-of-day equity` |
| No shorting (sizing) | sells | — | `qty ≤ held − pending sells` |
| Position weight (sizing) | buys | `max_position_weight` | `(position + pending buys + order) / equity ≤ cap` |
| Gross exposure (sizing) | buys | `max_gross_exposure` (≤ 1, validated) | `(positions + pending buys + order) / equity ≤ min(cap, drawdown cap) × vol scale` |
| Cash (sizing) | buys | `cash_buffer_pct`, `markets.<M>.fees` | `notional + est. fees ≤ cash − reserved − buffer × equity` |
| Strategy allocation (sizing) | buys | `strategies.allocations` | `(strategy book value + pending + order) ≤ allocation × equity` |
| Sector (sizing) | buys | `portfolio.sectors` | `(sector value + pending + order) / equity ≤ max_sector_weight` (or `max_unclassified_weight` for unmapped symbols) |
| Min notional | final qty | `markets.<M>.min_order_notional` | `notional ≥ floor` |

Sizing price: the limit price for LIMIT orders; for MARKET/MOO buys the
reference price × (1 + `market_order_price_buffer_pct`); for MARKET/MOO sells
the reference price. Fees are estimated as
`max(min_per_order, fixed + notional × bps / 10 000)` per side. Default fee
figures (India ≈ 12 bps buy, 11 bps + ₹20 DP sell for delivery; U.S. 5 bps,
$1 minimum) are conservative placeholders — verify against your broker.

Positions without a price are valued at `avg_cost` and the decision carries a
`valuation:` warning. A short position in a snapshot is treated as a broken
invariant and every order is rejected.

## Portfolio controls

- **Daily loss limit** — `daily_return = equity / start_of_day_equity − 1`. At
  `≤ −daily_loss_limit_pct`, new buys are blocked for the rest of that
  portfolio day (latched even if equity recovers); sells remain allowed. With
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
  unreadable or malformed state file counts as active.
- While active, **every** new order (buys and sells) is rejected with
  `kill switch active: <reason>`. Cancelling existing orders is the OMS's job.
- Reset only with an explicit reason (≥ 5 characters) and operator name; the
  reset removes the flag file and is written to the audit log with the
  previous reason and source.

```powershell
python -m trading_system.risk kill-switch status   --config risk.yaml   # exit 1 when active
python -m trading_system.risk kill-switch activate --config risk.yaml --reason "broker outage"
New-Item -ItemType File $HOME\.paper-trading\risk\KILL                  # same effect, no Python
python -m trading_system.risk kill-switch reset    --config risk.yaml --reason "outage resolved, positions reconciled" --actor harsh
```

## Audit log

`paths.audit_log_path` is append-only JSONL, fsynced per line. Every record
has `seq`, `ts`, `event`, `prev_hash` and `hash` (SHA-256 over the canonical
record), so edits, deletions and reordering are detectable:

```powershell
python -m trading_system.risk audit verify --config risk.yaml
```

Events: `engine_started`, `decision` (order, approved, reasons,
adjusted quantity, metrics such as reference price, notional, estimated fees,
reserved cash, drawdown, vol scale, config fingerprint), `fill`,
`order_closed`, `fill_unknown_order`, `daily_loss_breach`, `sod_equity_set`,
`kill_switch_activated`, `kill_switch_reset`. Decimals are written as
strings. Rotate by archiving the file while the engine is stopped; a new file
starts a new chain.

## State

`paths.state_path` holds per-account HWM, start-of-day equity, daily-loss
latch, equity history, approved-order records (reservations, daily counters,
duplicate fingerprints) and per-strategy books. Writes are atomic
(temp file + fsync + replace). A corrupt or unknown-version file makes the
engine reject every order until an operator fixes or removes it — removing it
resets HWM, so restore from backup where possible.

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

- Single-writer: one engine process per state file. The kill switch is safe
  across processes (re-read on every check); the state file is not locked.
- Exposure limits use the supplied account snapshot and prices; stale or
  wrong snapshots produce wrong decisions. HWM and daily returns are not
  adjusted for deposits/withdrawals — pin start-of-day equity and expect HWM
  to rise after a deposit.
- Exchange holidays come from `markets.<M>.holidays` and/or the injected
  `trading_day` hook (e.g. the data package's calendar); weekends alone are
  not enough. Special sessions (muhurat, half days) need the hook.
- Strategy attribution comes from fills reported via `on_fill`; positions that
  pre-date the engine are not attributed to any strategy.
- Fee and TCS figures are estimates, not tax or brokerage advice.
- Cross-currency accounts require an `fx_rate` hook; without it such orders
  are rejected.
- The engine approves orders; it does not cancel open orders when the kill
  switch trips — the OMS must do that.
