# Launch Kit — Trading Desk

Ready-to-use, honest, non-hype launch copy and deployment checklist for **GitHub**, **Product Hunt**, **Show HN**, and developer communities. Every claim below matches the actual codebase (`trading_system`) and research record.

---

## 1. Live Demo Deployment (3 No-Card Free Options — ~2 Minutes)

Before publishing on Product Hunt or Show HN, deploy the hosted read-only synthetic demo so visitors can click straight into the live terminal without installing anything.

> **Launch-day recommendation:** Use **Vercel Hobby** or **GitHub Pages / Cloudflare Pages** for Product Hunt & Show HN launch day — both wake up fast with **no 60-second Render free-tier sleep**, require **no credit card**, and serve the exact same deterministic synthetic demo (zero `var/paper` access, zero external CDNs).

| Option | Credit card? | Cold start | Includes `/api/*` & `/healthz`? | Best for |
| --- | --- | --- | --- | --- |
| **A. Vercel Hobby** (`api/index.py` + `vercel.json`) | No | Fast serverless wake-up (no 60s sleep) | Yes (live FastAPI, `GET`/`HEAD` only, `405` on writes) | **Product Hunt / Show HN launch day** (full dynamic filters + JSON API) |
| **B. GitHub Pages / Cloudflare Pages** (`scripts/export_static_demo.py`) | No | **Zero** (pure CDN static HTML + vendored ECharts) | HTML + all interactive ECharts + client-side table sort/filter | **Zero-sleep fallback & permanent docs URL** (handles traffic spikes effortlessly) |
| **C. Render Blueprint** (`render.yaml`) | No | ~60s spin-up after 15 min idle | Yes (Docker container, full FastAPI) | Container-parity deployment (`deploy/demo/Dockerfile`) |

### Option A: Vercel Hobby — Native FastAPI ASGI (~2 Minutes, Recommended)

1. Push the repository to GitHub (public, MIT licensed).
2. Open **Vercel → Add New Project** (`https://vercel.com/new`) and import the repository — no credit card required on Hobby.
3. Vercel automatically detects the **FastAPI** framework via [`vercel.json`](../vercel.json), installs the lean runtime + UI requirements from [`api/requirements.txt`](../api/requirements.txt) on Python 3.12, and boots [`api/index.py`](../api/index.py):
   * Seeds deterministic synthetic paper & research data into `/tmp/trading-desk-demo` once per cold start (never touches `var/paper`)
   * Serves strictly read-only (`GET`/`HEAD` only, `405` on all mutations, SQLite `mode=ro`)
   * Serves all 7 HTML tabs, `/api/*`, `/healthz`, and vendored `/static/*` assets
4. Click **Deploy** and test after ~60–90 seconds:
   * `https://<your-project>.vercel.app/`
   * `https://<your-project>.vercel.app/positions`
   * `https://<your-project>.vercel.app/risk`
   * `https://<your-project>.vercel.app/research`
   * `https://<your-project>.vercel.app/healthz`
5. *(Optional hardening)* Add environment variable `TS_ALLOWED_HOSTS=<your-project>.vercel.app` in Vercel Project Settings so `TrustedHostMiddleware` pins your exact hostname.

### Option B: GitHub Pages or Cloudflare Pages — Static Export (~2 Minutes, Zero Cold Start)

Export all 7 pages plus vendored ECharts and subpath-safe relative links offline (works on both root domains like Cloudflare Pages and subpath URLs like `https://<user>.github.io/<repo>/`):

```bash
python -m pip install -c requirements.lock -e ".[ui,dev]"
python scripts/export_static_demo.py --out dist/demo
```

* **Cloudflare Pages (zero card, root domain):**
  1. Open **Cloudflare Dashboard → Workers & Pages → Create → Pages → Direct Upload** (or connect GitHub with build command `pip install -c requirements.lock -e ".[ui,dev]" && python scripts/export_static_demo.py --out dist/demo` and output directory `dist/demo`).
  2. Upload `dist/demo` (or deploy from Git) — instant global CDN at `https://<project>.pages.dev/`.
* **GitHub Pages (zero card, subpath-safe):**
  1. Export into `docs/demo` (or push `dist/demo` to a `gh-pages` branch; `.nojekyll` is written automatically).
  2. Enable **Repository Settings → Pages** from that branch/folder and open `https://<user>.github.io/<repo>/`.

### Option C: Render Blueprint — Docker Container (~3 Minutes)

1. Push the repository to GitHub (public, MIT licensed).
2. Open **Render → New → Blueprint** (`https://dashboard.render.com/select-repo?type=blueprint`) and select the repository.
3. Render reads [`render.yaml`](../render.yaml) and builds [`deploy/demo/Dockerfile`](../deploy/demo/Dockerfile) (installs `.[ui]` with `requirements.lock`, pre-seeds `/demo` at build time, runs as non-root `trading`, honors `$PORT`, health-checks `/healthz` over loopback with a `TS_ALLOWED_HOSTS` Host header so a pinned hostname stays healthy, strictly read-only).
4. Wait ~3 minutes for the build and `/healthz` check to turn green, then test `https://<your-service>.onrender.com/` (note: Render Free spins down after 15 minutes idle, adding a ~60s wake-up on the first visit).
5. *(Optional hardening)* Add environment variable `TS_ALLOWED_HOSTS=<your-service>.onrender.com` in Render so Starlette's `TrustedHostMiddleware` pins the exact host.

---

## 2. Product Hunt Launch Copy

* **Name:** `Trading Desk`
* **Tagline** *(55 chars — limit 60)*:
  > Open-source, paper-first systematic trading & risk desk
* **Short Description** *(244 chars — limit 260)*:
  > Paper-only systematic trading and risk workbench for NSE and U.S. equities. Fail-closed free market data, crash-safe OMS, latching kill switch, single-file SQLite storage, and a strictly read-only FastAPI + ECharts terminal you can try offline.
* **Topics:** `Open Source`, `Developer Tools`, `Fintech`, `Analytics`, `Python`
* **Pricing:** Free / Open Source (MIT)

### Media Gallery Order

1. `docs/assets/desk-overview.png` — **Hero:** Multi-market Desk overview (NSE ₹ + U.S. $, equity curves, drawdowns, treemaps, gauges, order blotter, freshness)
2. `docs/assets/positions.png` — **Positions:** Holdings map, ETF/stock exposure breakdown, sortable blotter with days held and unrealized P&L
3. `docs/assets/risk-data.png` — **Risk & Data:** Kill switch status, limit gauges, rejected & downsized order audit, whole-share skipped targets, data quality
4. `docs/assets/research.png` — **Research:** Four isolated forward paper ledgers vs. benchmarks plus hypothetical backtests labeled honestly

### First Maker Comment

> Hey Product Hunt! I'm Harsh, and I built **Trading Desk** because running a systematic equity portfolio across two time zones (NSE in India and NYSE/Nasdaq in the U.S.) on a personal machine kept breaking in quiet, frustrating ways — laptops sleeping through runs, U.S. DST shifts, partial Yahoo Finance bars (`close=None`), unadjusted splits, and survivorship bias.
>
> A few design choices that make it different from typical algo-trading repos:
>
> 1. **Strictly paper-only by construction.** There is no live broker adapter in this repo (`LIVE` is blocked in config, risk, and factory layers). It's built for disciplined paper evaluation and systems engineering — not selling a "magic alpha bot."
> 2. **Honest negative research results.** Across 330+ historical strategy trials (accounting for statutory Indian/U.S. fees, taxes, slippage, and Deflated Sharpe Ratio), *zero* variants cleared a strict DSR ≥ 0.90 hurdle. That led directly to simplifying the U.S. paper account to 100% SPY and India to 40% NIFTYBEES + 30% low-volatility + 30% SMA200-guarded momentum.
> 3. **Fail-closed engineering.** Official NSE bhavcopy primary + Yahoo/Nasdaq cross-checks, automatic holding freezes on ambiguous mergers/demergers/rights, a write-ahead `orders_submitted` barrier so orders never double-submit on crash recovery, SHA-256 hash-chained audit logs, and a single latching kill switch.
> 4. **Strictly read-only web UI.** FastAPI + vendored offline Apache ECharts (zero CDNs), `GET`/`HEAD` only (`405` on mutations), and `mode=ro` SQLite connections.
>
> You can try the offline synthetic demo locally in 30 seconds (`pip install -c requirements.lock -e ".[ui]" && python -m trading_system demo` or `docker compose -f docker-compose.demo.yml up`), or browse the live read-only hosted demo above. Would love feedback from anyone building quant tooling, risk engines, or local-first SQLite apps!

---

## 3. Show HN Post

* **Title** *(82 chars)*:
  > Show HN: Trading Desk – Paper-first, fail-closed trading & risk workbench (Python)
* **URL:** GitHub repo URL (or live Render demo URL with GitHub linked in the first line of the comment)
* **Maker Comment:**

> Hi HN — I built Trading Desk, an open-source (MIT), strictly paper-only end-of-day systematic trading and risk workbench in Python 3.12 + SQLite + FastAPI for Indian (NSE) and U.S. (NYSE/Nasdaq) equities.
>
> GitHub: <GITHUB_URL>
> Read-only live demo (synthetic data): <DEMO_URL>
> Design doc (with architecture diagrams): <GITHUB_URL>/blob/main/docs/DESIGN.md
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
> - **Strictly read-only UI:** FastAPI + vendored Apache ECharts (zero external CDNs, `default-src 'self'` CSP), rejects non-GET/HEAD with 405, opens SQLite via `file:...?mode=ro` + `PRAGMA query_only = ON`, and binds `127.0.0.1` only for real state (`python -m trading_system ui`).
> - **Zero external services:** Everything lives in plain SQLite files with hot `.backup()` zips and a single idempotent 15-minute OS timer tick (`scheduler --once`).
>
> To try it locally with zero network calls or API keys:
>
>     pip install -c requirements.lock -e ".[ui]"
>     python -m trading_system demo
>
> (Or `docker compose -f docker-compose.demo.yml up --build`.)
>
> Live trading is deliberately not wired (`LiveNotWiredError`). Happy to answer questions on the OMS state machine, SQLite read-only patterns, NSE/Yahoo data quirks, or the negative research findings!

---

## 4. Developer & Community Posts

### X / Twitter Thread

**Post 1 (attach `docs/assets/desk-overview.png`):**
> I open-sourced **Trading Desk** (MIT) — a paper-first, fail-closed systematic trading & risk workbench for NSE (India) and U.S. equities in Python + SQLite + FastAPI.
>
> Zero live broker risk. Zero external DBs. Offline synthetic demo in 30 seconds:
> `python -m trading_system demo`
>
> GitHub: <GITHUB_URL>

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
> - **Strictly read-only terminal UI:** FastAPI + offline vendored Apache ECharts, `GET`/`HEAD` only, `mode=ro` SQLite connections, and `127.0.0.1`-only binding by default.
> - **Honest research:** Across 330+ trials tracking statutory fees, taxes, survivorship bias, and Deflated Sharpe Ratio, zero active strategies cleared DSR ≥ 0.90 — driving a much simpler, lower-churn portfolio mix.
>
> Live trading is deliberately disabled (`LIVE` is not wired). You can run an offline synthetic demo locally in 30 seconds (`python -m trading_system demo` or `docker compose -f docker-compose.demo.yml up`) or read the full architecture & trade-offs in `docs/DESIGN.md`.
>
> GitHub: <GITHUB_URL>

### Reddit (`r/algotrading` / `r/Python`)

* **Title:** `I open-sourced my paper-only systematic trading & risk workbench (Python 3.12, SQLite, FastAPI) — plus what 330+ negative backtest trials taught me`
* **Body:**
  > Sharing **Trading Desk** (MIT, strictly paper-only — no live broker wired): <GITHUB_URL>
  >
  > Rather than pitching another strategy that promises 40% CAGR, I built this around the systems-engineering side of running end-of-day portfolios cleanly on NSE (India) and NYSE/Nasdaq (U.S.) using free data and zero external databases:
  > - **Data quality fails closed:** Official NSE bhavcopy + Yahoo/Nasdaq reconciliation; partial `close=None` bars are caught before caching; mergers/demergers/rights from BSE/SEC EDGAR freeze only that single holding for manual review.
  > - **Crash-safe OMS:** Deterministic `client_order_id`s, write-ahead `orders_submitted` barrier (data retries, orders never auto-retry), stale-approval release on crash recovery, hash-chained audit logs, and a latching kill switch at 25% drawdown or any broker-vs-ledger reconciliation break.
  > - **Strictly read-only UI:** FastAPI + vendored offline ECharts (`GET`/`HEAD` only, `mode=ro` SQLite). Try it offline in 30 seconds with `python -m trading_system demo` (seeds ~60 sessions of synthetic data into `var/demo`).
  > - **Honest research takeaway:** Across 330+ trials net of statutory costs/taxes and survivorship checks, zero variants cleared Deflated Sharpe Ratio ≥ 0.90 — so U.S. paper moved to 100% SPY and India to 40% NIFTYBEES / 30% low-vol / 30% SMA200-guarded momentum.
  >
  > Full architecture & trade-offs are in `docs/DESIGN.md`. Happy to get critique on the OMS state machine, risk rules, or data quality gates!
