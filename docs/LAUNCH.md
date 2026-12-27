# Launch Kit — Trading Desk

Deployment notes and reusable launch copy for GitHub, Product Hunt, Show HN and developer communities. The [README](../README.md) is the current feature and version reference.

---

## Demo deployment

The [public read-only guest demo](https://paper-trading-demo-pink.vercel.app/) opens the guest holdings analyzer at `/`, Backtest Lab at `/lab` and a synthetic paper ledger at `/paper`; its `/healthz` and page footer show the deployed commit and Lab engine. A separate, older [Azure deployment](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/) runs an earlier Lab engine. Check the [README version note](../README.md) before describing what is deployed.

For a separate mirror, these entry points seed synthetic state, never `var/paper`. Check each provider's current plan terms, build requirements and cold-start limits before publishing.

| Option | What it serves |
| --- | --- |
| **Vercel** ([`api/index.py`](../api/index.py) + [`vercel.json`](../vercel.json)) | FastAPI pages, dynamic Backtest Lab, JSON API and `/healthz` |
| **GitHub Pages / Cloudflare Pages** ([`scripts/export_static_demo.py`](../scripts/export_static_demo.py)) | Static HTML, private holdings analysis and a labeled synthetic Lab example; no dynamic simulations, account routes or API |
| **Render Blueprint or container host** ([`deploy/demo/Dockerfile`](../deploy/demo/Dockerfile)) | FastAPI, dynamic Backtest Lab, JSON API and `/healthz` |

### Vercel: FastAPI ASGI

1. Push the repository to GitHub (public, MIT licensed).
2. Import the repository at [Vercel](https://vercel.com/new). The configuration uses Python 3.12 and [`api/requirements.txt`](../api/requirements.txt), and seeds `/tmp/trading-desk-demo` on first start.
3. Set `TS_ALLOWED_HOSTS=<your-project>.vercel.app` to pin the host. Deploy and check `/`, `/lab`, `/paper` and `/healthz`.

### GitHub Pages or Cloudflare Pages: static export

Export pages and vendored ECharts with subpath-safe links:

```bash
python -m pip install -c requirements.lock -e ".[ui,dev]"
python scripts/export_static_demo.py --out dist/demo
```

Upload `dist/demo` to Cloudflare Pages or publish it with a GitHub Pages workflow. For branch-based Pages publishing, put the exported contents at the root of your Pages branch and select that branch in **Settings → Pages**. The exporter includes `.nojekyll`.

### Render Blueprint or another container host

Create a Render Blueprint from [`render.yaml`](../render.yaml), or build [`deploy/demo/Dockerfile`](../deploy/demo/Dockerfile) with the repository root as build context. The image seeds `/demo`, runs as non-root, honors `PORT`, and checks `/healthz` over loopback. Set `TS_ALLOWED_HOSTS` to the hostname visitors use.

### Identify the deployed release

`/healthz` returns `release` (`engine_version`, `commit`, `source`) and every page footer shows the same release and Lab engine. The commit comes from `TS_RELEASE_SHA`, then `VERCEL_GIT_COMMIT_SHA` or `RENDER_GIT_COMMIT` when the platform exposes them; otherwise it reads "unidentified build". For container images pass it at build time:

```bash
docker build -f deploy/demo/Dockerfile --build-arg TS_RELEASE_SHA=$(git rev-parse HEAD) .
```

CI builds the demo image this way and checks that `/healthz` reports the built commit.

### Before publishing an ASGI mirror

- Set `PUBLIC_BASE_URL` to the canonical public HTTP(S) origin (no path, query or fragment) so canonical links, Open Graph and `/sitemap.xml` use the right host. `GOOGLE_SITE_VERIFICATION` is optional. `/robots.txt` advertises the sitemap; `/paper` is `noindex` but not access-controlled by that directive.
- Keep account and planner settings unset for a guest-only demo. Check `/api/account` and `/api/lab/ai/status`; pricing and privacy pages do not imply billing or sign-in is enabled. See [account configuration](accounts.md) and the [Lab guide](ui.md#backtest-lab-saved-runs-and-cost-reconciliation) before exposing optional services.
- Verify `/` starts empty, `/paper` shows synthetic data, `/healthz` reports `environment: demo`, and a Lab run works with **Offline** selected. Account or planner writes, when configured, do not touch the paper ledger.

---

## Product Hunt launch copy

* **Name:** `Trading Desk`
* **Tagline:**
  > Private holdings review and an NSE/U.S. Backtest Lab
* **Short Description:**
  > Review a broker holdings CSV in your browser without uploading it, simulate Indian and U.S. equity strategies, or self-host a paper trading desk. No live broker or orders.
* **Topics:** `Open Source`, `Developer Tools`, `Fintech`, `Analytics`, `Python`
* **Pricing:** Free / Open Source (MIT)

### Media Gallery Order

1. [Holdings review](assets/holdings-overview.png) — **Hero:** Browser-local CSV, unrealized P&L and concentration
2. [Backtest Lab](assets/backtest-comparison.png) — Strategy comparison
3. [Paper desk](assets/desk-overview.png) — Separate NSE and U.S. simulated accounts
4. [Positions](assets/positions.png) · [Risk & Data](assets/risk-data.png) · [Research](assets/research.png) — Supporting paper and research views

### First Maker Comment

> Hey Product Hunt! I'm Harsh, and I built **Trading Desk** because running a systematic equity portfolio across two time zones (NSE in India and NYSE/Nasdaq in the U.S.) on a personal machine kept breaking in quiet, frustrating ways — laptops sleeping through runs, U.S. DST shifts, partial Yahoo Finance bars (`close=None`), unadjusted splits, and survivorship bias.
>
> A few design choices that make it different from typical algo-trading repos:
>
> 1. **Strictly paper-only by construction.** There is no live broker adapter in this repo (`LIVE` is blocked in config, risk, and factory layers). It's built for disciplined paper evaluation and systems engineering — not selling a "magic alpha bot."
> 2. **Honest negative research results.** Across 330+ historical strategy trials (accounting for statutory Indian/U.S. fees, taxes, slippage, and Deflated Sharpe Ratio), *zero* variants cleared a strict DSR ≥ 0.90 hurdle. That led directly to simplifying the U.S. paper account to 100% SPY and India to 40% NIFTYBEES + 30% low-volatility + 30% SMA200-guarded momentum.
> 3. **Fail-closed engineering.** Official NSE bhavcopy primary + Yahoo/Nasdaq cross-checks, automatic holding freezes on ambiguous mergers/demergers/rights, a write-ahead `orders_submitted` barrier so orders never double-submit on crash recovery, SHA-256 hash-chained audit logs, and a single latching kill switch.
> 4. **Read-only paper ledger.** FastAPI and vendored Apache ECharts display the paper ledger through `mode=ro` SQLite connections. Holdings CSV analysis runs separately in the browser.
>
> Try the hosted holdings page or run `python -m trading_system demo` after installing `.[ui]`. Use Offline in the Lab for synthetic prices. I would love feedback from anyone building quant tooling, risk engines or local-first SQLite apps!

---

## Show HN post

* **Title** *(82 chars)*:
  > Show HN: Trading Desk – Paper-first, fail-closed trading & risk workbench (Python)
* **URL:** [GitHub repository](https://github.com/hkedia08/trading-desk) or [hosted demo](https://paper-trading-demo-pink.vercel.app/)
* **Maker Comment:**

> Hi HN — I built Trading Desk, an open-source (MIT), strictly paper-only end-of-day systematic trading and risk workbench in Python 3.12 + SQLite + FastAPI for Indian (NSE) and U.S. (NYSE/Nasdaq) equities.
>
> [GitHub repository](https://github.com/hkedia08/trading-desk) · [Hosted demo](https://paper-trading-demo-pink.vercel.app/) · [Design doc](DESIGN.md)
>
> **Why I built it:**
> Most open-source trading repos focus on strategy code and skip the operational failure modes that actually break real pipelines: DST switches between `Asia/Kolkata` and `America/New_York`, special weekend NSE sessions (Budget/Muhurat), free data providers silently returning `close=None` on today's bar, unconfirmed splits, crash recovery between risk approval and broker submit, and survivorship bias.
>
> **What 330+ research trials actually showed:**
> Before settling on the paper portfolios, I ran 330+ trials across U.S. and Indian equities tracking after-tax returns, statutory costs (STT, stamp duty, SEC/FINRA fees, slippage), point-in-time universes, and Deflated Sharpe Ratios (DSR). Not a single variant cleared DSR >= 0.90.
>
> Instead of tuning parameters until a backtest looked good, I used that negative result to simplify:
> - U.S. paper account: 100% SPY (`us_buy_hold`, fractional shares).
> - India paper account: 40% NIFTYBEES + 30% 252-day low-volatility + 30% buffered top-30 momentum with an NIFTYBEES < SMA200 crash guard to LIQUIDBEES (which cut 2008 drawdown from -73% to -42% and COVID 2020 from -37% to -7.6% in historical testing).
>
> **Engineering highlights:**
> - **Fail-closed free data:** Official NSE bhavcopy primary (`sec_bhavdata_full` + archives) adjusted only when `prev_close / ex_open` confirms the split ratio; Yahoo/Nasdaq fallback & cross-check; complex corporate actions (BSE mergers/demergers/rights, SEC DEFM14A/8-K 5.01) freeze only that holding for manual review while the rest of the account keeps running.
> - **Crash-safe OMS:** Deterministic `client_order_id`s, a write-ahead `orders_submitted` barrier in SQLite (data fetches retry; order submission never auto-retries), stale-approval withdrawal on crash recovery, SHA-256 hash-chained audit logs, 8 orders/sec rate cap, and a single latching kill switch (25% drawdown or any reconciliation break).
> - **Read-only paper UI:** FastAPI and vendored Apache ECharts, with SQLite `mode=ro` and `PRAGMA query_only = ON`. The local paper dashboard (`python -m trading_system ui`) binds to `127.0.0.1`.
> - **Local paper state:** SQLite files, verified `.backup()` zips and a single idempotent 15-minute OS timer tick (`scheduler --once`). Hosted accounts are separate and optional.
>
> Install the UI, then run the synthetic demo. Its startup does not require market data or API keys:
>
>     pip install -c requirements.lock -e ".[ui]"
>     python -m trading_system demo
>
> (Or `docker compose -f docker-compose.demo.yml up --build`.)
>
> Live trading is deliberately not wired (`LiveNotWiredError`). Happy to answer questions on the OMS state machine, SQLite read-only patterns, NSE/Yahoo data quirks, or the negative research findings!

---

## Developer and community posts

### X / Twitter Thread

**Post 1 (attach `docs/assets/desk-overview.png`):**
> I open-sourced **Trading Desk** (MIT) — a paper-first, fail-closed systematic trading & risk workbench for NSE (India) and U.S. equities in Python + SQLite + FastAPI.
>
> No live broker. The local paper desk uses SQLite. After setup, start the synthetic demo:
> `python -m trading_system demo`
>
> GitHub: https://github.com/hkedia08/trading-desk

**Post 2 (attach `docs/assets/risk-data.png`):**
> Most hobby trading projects ignore the unglamorous failure modes that actually hurt:
> - Yahoo returning `close=None` partial bars
> - Unconfirmed splits & silent delistings
> - Crash recovery double-submitting orders
> - DST shifts between Mumbai (IST) and New York (ET)
>
> Trading Desk fails closed on all of them: official NSE bhavcopy primary, per-holding corporate-action freezes, write-ahead order barriers, hash-chained audit logs, and a single latching kill switch.

**Post 3 (attach `docs/assets/research.png`):**
> The most useful result came from 330+ historical trials net of statutory costs & taxes: **zero variants cleared Deflated Sharpe Ratio >= 0.90**.
>
> Instead of overfitting, I simplified the U.S. paper account to 100% SPY and India to 40% NIFTYBEES + 30% low-vol + 30% SMA200-guarded momentum — and wrote up the full architecture & trade-offs in `docs/DESIGN.md`.

### LinkedIn Post

> I just open-sourced **Trading Desk** under the MIT License — a paper-first systematic trading and risk workbench for Indian (NSE) and U.S. equities built in Python 3.12, SQLite, and FastAPI.
>
> What started as a personal project to run end-of-day portfolios hands-off across two time zones turned into an engineering deep dive on reliability:
> - **Fail-closed free market data:** Official NSE bhavcopy primary + Yahoo/Nasdaq cross-checks, automatic corporate-action adjustments, and per-holding freezes on ambiguous mergers/demergers/rights.
> - **Crash-safe OMS & risk engine:** Deterministic order IDs, write-ahead submission barriers, SHA-256 hash-chained audit trails, an 8 orders/sec rate cap, and a single latching kill switch.
> - **Read-only paper UI:** FastAPI, vendored Apache ECharts, `mode=ro` SQLite ledgers, and loopback-only binding for the local paper dashboard.
> - **Honest research:** Across 330+ trials tracking statutory fees, taxes, survivorship bias, and Deflated Sharpe Ratio, zero active strategies cleared DSR ≥ 0.90 — driving a much simpler, lower-churn portfolio mix.
>
> Live trading is not wired. Run the synthetic demo after installing the UI, or read the [architecture and trade-offs](DESIGN.md).
>
> GitHub: https://github.com/hkedia08/trading-desk

### Reddit (`r/algotrading` / `r/Python`)

* **Title:** `I open-sourced my paper-only systematic trading & risk workbench (Python 3.12, SQLite, FastAPI) — plus what 330+ negative backtest trials taught me`
* **Body:**
  > Sharing **Trading Desk** (MIT, strictly paper-only — no live broker wired): https://github.com/hkedia08/trading-desk
  >
  > Rather than pitching another strategy that promises 40% CAGR, I built this around the systems-engineering side of running end-of-day portfolios cleanly on NSE (India) and NYSE/Nasdaq (U.S.) using free data and zero external databases:
  > - **Data quality fails closed:** Official NSE bhavcopy + Yahoo/Nasdaq reconciliation; partial `close=None` bars are caught before caching; mergers/demergers/rights from BSE/SEC EDGAR freeze only that single holding for manual review.
  > - **Crash-safe OMS:** Deterministic `client_order_id`s, write-ahead `orders_submitted` barrier (data retries, orders never auto-retry), stale-approval release on crash recovery, hash-chained audit logs, and a latching kill switch at 25% drawdown or any broker-vs-ledger reconciliation break.
  > - **Read-only paper UI:** FastAPI and vendored ECharts read SQLite ledgers in `mode=ro`. After installation, try `python -m trading_system demo` (seeds ~60 sessions of synthetic data into `var/demo`).
  > - **Honest research takeaway:** Across 330+ trials net of statutory costs/taxes and survivorship checks, zero variants cleared Deflated Sharpe Ratio ≥ 0.90 — so U.S. paper moved to 100% SPY and India to 40% NIFTYBEES / 30% low-vol / 30% SMA200-guarded momentum.
  >
  > Full architecture & trade-offs are in `docs/DESIGN.md`. Happy to get critique on the OMS state machine, risk rules, or data quality gates!
