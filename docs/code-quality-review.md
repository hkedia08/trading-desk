# Code-quality review (2026-11-12)

Scope: `trading_system/` (~27k lines), `tests/` (~18k), `deploy/`, `docs/`, `scripts/`. `honest-test/`
was reviewed but not changed. Method: a manual read, AST scans (duplicate helpers, unreferenced
definitions, function length), ruff rule-set statistics, a `pytest --durations` profile, and an
independent review by a second agent. Only behaviour-preserving changes were made. Strategy, risk,
OMS and reconciliation semantics, schedules, config defaults, `var\paper` and the honest-test
ledgers and runners are untouched.

## Overall assessment

The codebase is in good shape for a project written quickly by several sessions in parallel:

- Strict typing: mypy is clean, with `disallow_untyped_defs` on `ops`; an AST scan found no public
  function without hints.
- Consistent package boundaries (`core` → `data`/`broker`/`risk`/`oms` → `app`/`ops` → `ui`).
- Explicit, injected clocks and sleeps, so no test sleeps on wall time.
- Fail-closed error handling with clear reasons, and thorough tests: 1,704 tests plus 186 research
  tests.

The main debt is **duplication of small infrastructure helpers**: clocks, atomic writes, JSON
serialisers, SQLite transaction wrappers and "safe alert" wrappers were each written separately in
every package. Some copies differ in subtle, behaviour-relevant ways (key order, newline translation,
fsync, rename retry), so they cannot all be merged blindly. Other debt:

- A few very long orchestration functions.
- State-file names hard-coded in several places.
- Two keyring service names.
- A 15-minute test suite, roughly 60–70% of which is end-to-end tests.

None of this is a correctness problem today. Most of it is cheap to fix in follow-ups once the
decisions below are made.

## Findings

Severity: **H** high, **M** medium, **L** low.

| # | Sev | Area | Issue | Status |
|---|-----|------|-------|--------|
| 1 | H | docs | `docs/ops.md` (token refresh), `deploy/README.md` and `.env.example` named broker credentials (`TS_BROKER_IN_TOKEN`, `TS_BROKER_US_KEY`, `TS_BROKER_US_SECRET`) that no code reads, and implied a single keyring service. | **Fixed**: they now give the real names (`KITE_*`, `ALPACA_*`, `TS_DHAN_*` / `secrets set`) and explain both services. |
| 2 | M | config | Two keyring services: alert secrets use `trading-system` (`ops/config.py:56`, `defaults.toml`); broker/data credentials use `trading_system` (`broker/credentials.py:12`, `secrets.py:31`). | Documented. **Proposal P1**: unifying them needs a keyring migration. |
| 3 | M | core/dup | 15 identical `datetime.now(UTC)` helpers (`_utcnow` in broker/oms/ops, `utc_now` in data). | **Fixed**: `core/clock.utc_now`. |
| 4 | M | core/dup | About 9 atomic-write implementations. `calendar_sync._atomic_write` ≡ `reference.atomic_write_bytes`; `symbol_changes.atomic_write_text` is the same plus a retrying rename. | **Fixed** for those three: `core/fsutil.atomic_write_bytes(retry=...)`. The others (`killswitch`, `risk/_io` JSON writers; the `.tmp` writer in `ops/dashboard`) write different bytes (CRLF translation, key order) or skip fsync. **Proposal P2**. |
| 5 | M | broker/risk | `to_jsonable`/`canonical_json` exist in both `broker/serialization` and `risk/_io` with different output (Instrument special-casing, set sorting, `ensure_ascii`). They feed order fingerprints and audit hashes. | Deferred. Do **not** merge; a rename to make the difference explicit is in P3. |
| 6 | M | persistence | Five SQLite `_tx()` context managers (`oms/store`, `broker/paper`, `data/store`, `ops/state` ×2). They differ in nesting support and in whether a failed COMMIT rolls back. | Deferred (touches OMS/broker persistence). **Proposal P4**. |
| 7 | M | naming | Same class names for different classes: `ops.pipeline.DataQualityError` vs `data.errors.DataQualityError` (an `isinstance` check matches only one); `ops.testing.PaperBroker` (demo) vs `broker.paper.PaperBroker`. Also two `ConfigError`, `PathsConfig`, `RetryPolicy`, `RateLimiter` and `HttpResponse`. | Deferred. Renames change stored error text and public names. **Proposal P3**. |
| 8 | M | layout | State-file names (`ops.sqlite`, `oms.sqlite`, `market_data.sqlite`, `maintenance.json`, kill-switch files) are re-hard-coded in `ui/production.py`, `app/factory.py`, `app/jobs/calendars.py` and `app/action_review.py`. | **Fixed (P5)**: side-effect-free `core/layout.py` (`StateLayout`/`MarketLayout`) wired into `app/factory.py`, `ui/config.py`/`production.py`/`pages.py`, `app/action_review.py`, `app/jobs/*`, `ops/config.py`, `ops/maintenance.py` and `data/calendar_sync/store.py`. |
| 9 | M | functions | Functions over 100 lines: `app/factory.assemble` (218, ~10 closures), `ops/cli.main` (122, if-chain dispatch), `ops/config._build` (121), `data/calendar_sync.verify_nse_sessions` (118), `ops/orchestrator._execute` (115), `oms/planner.plan_rebalance` (102). | **Fixed (P6)** for `app/factory.assemble` (extracted `app/incumbents.py` + `app/runtime.py`), `ops/cli.main` (`set_defaults(handler=...)` table dispatch), `ops/config._build` (per-section builders), `data/calendar_sync/` (split into subpackage + decomposed `verify_nse_sessions`), and `ui/production.py` (split into `ui/config.py`, `ui/market_data.py`, `ui/broker_views.py`). `ops/orchestrator._execute` and `oms/planner.plan_rebalance` left untouched (run-path core). |
| 10 | M | errors | Four `except Exception` blocks returned a fallback with no trace at all (`app/data`, `app/execution`, `ops/orchestrator`, `ops/schedule`). | **Fixed**: the same fallbacks, now logged at DEBUG with the traceback. The remaining silent ones (`risk/market_hours.py:44`, `ops/schedule.session_close`, `app/factory` `suppress`) are deliberate "unknown" signals and were left alone. |
| 11 | M | tests | The suite takes about 15 minutes. The 36 tests in `tests/e2e` take roughly 60–70% of that (up to 60 s each). The `slow` marker was declared but never used. | **Fixed**: `tests/e2e` is marked `slow`, so `pytest -m "not slow"` gives a fast loop. CI still runs everything. |
| 12 | M | CLI | CLI conventions are inconsistent. Kill-switch verbs are `on/off` in ops vs `activate/reset` in risk. Errors go to stdout in ops vs stderr in risk. The config-error exit code is 3 vs 1. Markets are case-insensitive in ops but upper-case only in `data/__main__`. Dates are validated in argparse in ops but later in risk. | Deferred (interface change). **Proposal P7**. |
| 13 | M | config | The risk config loader reads UTF-8 without BOM tolerance (`risk/config.py`); the ops and app loaders use `utf-8-sig`. | **Fixed (P8)**: `risk/config.load_config` now reads with `utf-8-sig` (unit-tested for TOML/JSON/YAML with BOM). |
| 14 | M | deploy | `open-dashboard.ps1` does not import `.env`, unlike `run-task.ps1`. If `TS_HOME`/`TS_CONFIG_FILE` live in `.env`, the dashboard may read a different `var\` tree. | **Fixed (P9)**: `Import-DotEnv` extracted into `deploy/windows/common.ps1` and dot-sourced by both `run-task.ps1` and `open-dashboard.ps1`. |
| 15 | L | lint | Ruff rule sets C4, PIE, LOG, G, PGH, FLY, RET and T20 were not enabled. | **Fixed**: enabled, and the 15 findings fixed. `print` is now allowed only in CLIs, scripts and tests. PERF, ISC and ERA were tried and rejected: false positives and less readable rewrites. |
| 16 | L | magic numbers | Retry/deny HTTP status sets were repeated in 9 providers; the dashboard port 8787 was repeated in `ops/cli.py`. | **Fixed**: `data.http.TRANSIENT_STATUSES` / `REFUSED_STATUSES`; `ui.DEFAULT_PORT`. Still repeated: the SQLite `timeout=30` (5 stores, see P4), the S&P 500 cache age `timedelta(days=30)` ×2 in `data/sp500.py`, and port 8787 in two PowerShell scripts. |
| 17 | L | dead code | `ui/production._today_ist` was unused. | **Fixed**: removed. |
| 18 | L | dead code | These public names have no references: `PaperBroker.is_session_processed`, `serialization.instrument_to_dict`/`fill_to_dict`/`fill_from_dict`, `quantity.is_fractional`, `ExchangeCalendar.local_date`, `sec_edgar.delistings_by_cik` and `secrets.status_all`. The `HEALTH_JOBS` binding is also unused, though its `register()` calls are needed. | **Fixed (P10)**: verified unreferenced across both `paper-trading-demo` and `trading-research`, and removed (keeping the `register()` calls in `app/jobs/health.py`). |
| 19 | L | dup | Smaller duplicates: `_sha256_hex` (kite/dhan); `ZoneInfo("Asia/Kolkata")` ×4; the "previous session" lookup in `app/data` vs `app/factory` (different failure behaviour); six try/except "safe alert" wrappers; same-named `_decimal` parsers with different semantics. | Deferred. Low value or behaviour-relevant; listed for opportunistic cleanup. |
| 20 | L | tests | Some identical helpers are copied across test files: `holdings_of` ×3, `ist` ×5, `Alerts` ×2, `Clock` ×2, `base_env` ×2, and near-identical `FakeTransport`/`CountingLimiter`/`make_order` in three broker tests. | **Fixed** for `holdings_of` (moved into `strategy_fixtures`). The rest are 2–7-line helpers in directories that share no module; left as is. |
| 21 | L | logging | Loggers are named by hard-coded strings rather than `__name__` (all match except `ui/app.py`, which uses `"trading_system.ui"`). `ops/config.py` creates its logger inline. | Left as is: the names are consistent, and changing them could break log filters. |
| 22 | L | repo hygiene | The repository root holds about 30 one-off research files: `check_nifty_*.py`, `demo.py`, CSV/JSON results. The README documents them. | **Done (15 Nov 2026)**: moved with `honest-test/` and `all-index-month/` into the separate research repository `C:\Users\harshkedia\Downloads\trading-research` (history preserved). |
| 23 | L | docs | `README.md` said the repository had no commits. | **Fixed**. |

### `honest-test/` (report only, no changes)

- 41 top-level research modules. `momentum_portfolio.py` is 1,495 lines; seven others are over
  580 lines.
- It is excluded from ruff and mypy. An isolated `ruff --select E,F,W,B` pass finds about 450
  issues: mostly long lines, plus 36 `zip()` calls without `strict=`, 21 unused variables and
  16 unused imports.
- `*/versions/*/code/` holds frozen provenance copies (40 `.py` files), for example five copies of
  `momentum_improvements.py`. That is intentional, but they swamp repo-wide grep and refactors.
- Suggestion: if desired, add a lightweight ruff profile (F + B only) for `honest-test/*.py`,
  excluding `versions/` and the frozen runners. Not done, because the frozen runners and ledgers
  must stay byte-identical.

## Proposals for your decision

| # | Proposal | Risk / why not done here |
|---|----------|--------------------------|
| P1 | One keyring service name, plus a one-time `secrets migrate`. | Existing keyring entries must move; touches credentials. |
| P2 | Move the remaining JSON/`.tmp` writers onto `core/fsutil`, with explicit names for each byte format, and fsync + retry everywhere. | Changes on-disk bytes and adds fsync for `ops/dashboard`. |
| P3 | Renames: `ops.pipeline.DataQualityError` → `QualityGateBlockedError`; `ops.testing.PaperBroker` → `DemoPaperBroker`; make the two `canonical_json` variants explicit (`order_fingerprint_json` / `audit_json`). | Public names, and stored error strings, change. |
| P4 | One `sqlite_tx()` helper and a `SQLITE_TIMEOUT_S` constant for the five stores. | Unifying rollback-on-commit-failure and nesting touches OMS/broker persistence. |
| P5 | ~~`core/layout.py`: a single, side-effect-free source of state-file paths, used by the UI and jobs.~~ **Done (28 Nov 2026)**: `StateLayout`/`MarketLayout` in `trading_system/core/layout.py`, wired across app, ops, data and UI. | Completed. |
| P6 | ~~Split `app/factory.assemble` into a small per-market runtime class; table-driven dispatch for `ops/cli.main` (`set_defaults(handler=...)`); per-section builders for `ops/config._build`.~~ **Done (28 Nov 2026)**: also split `data/calendar_sync/` into a subpackage (including `verify_nse_sessions`) and `ui/production.py` into `ui/{config,market_data,broker_views,production}.py` with 100% backwards-compatible re-exports. | Completed. |
| P7 | Shared CLI conventions (`core/cliutil.py`): `_market`/`_date` parsers, exit codes, stderr for errors, one kill-switch vocabulary. | Changes the CLI interface and scripts' expectations. |
| P8 | ~~Read risk configs with `utf-8-sig`.~~ **Done (28 Nov 2026)**. | Completed. |
| P9 | ~~`deploy/windows/common.ps1` with `Import-DotEnv`, dot-sourced by `run-task.ps1` and `open-dashboard.ps1`.~~ **Done (28 Nov 2026)**. | Completed. |
| P10 | ~~Delete the unreferenced public functions in finding 18.~~ **Done (28 Nov 2026)** after verifying zero references across `paper-trading-demo` and `trading-research`. | Completed. |
| P11 | ~~Move the root research one-offs into `research/` and update the README.~~ Done: research split into its own repository. | Repository reorganisation; paths in docs change. |
