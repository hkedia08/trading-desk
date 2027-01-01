# Optional customer accounts and research workspace

Trading Desk works without an account. That anonymous mode is the default: the dashboard, Backtest Lab, holdings CSV
workflow and MCP server need no setup. **Accounts are off** unless `SAAS_ENABLED=1` *and* every required setting
below is present and valid. A partial or invalid configuration never simulates sign-in. It logs only the *names* of the
missing settings and the app keeps serving anonymously.

On a hosted ASGI instance, `GET /api/account` distinguishes a guest-only deployment
(`enabled: false`) from one that offers sign-in (`enabled: true`, `authenticated: false` for
a guest). Pricing and legal pages alone do not establish that billing or accounts are enabled.

When accounts are on, a customer signs in with the organisation's OpenID Connect provider. They can then:

* **save a verified research plan and its result**. The plan is re-run on the server with verified inputs before
  anything is stored, and each result keeps its provenance, data quality, costs and drawdown;
* **resume on another device**, re-run a plan, and **compare historical outcomes**. Like the Lab's research
  comparison, a ranking by net return after costs is shown only when the runs are like-for-like: the same data
  (fingerprints, dates, sessions, source, exchange), engine and cost rates, and every Lab setting except the strategy,
  including the risk settings (stop loss, take profit, position size). Runs are never ranked when one failed, every
  buy attempt in a run was rejected (unaffordable or rounded to zero), data is incomplete (benchmark gaps or missing
  metrics), a ticker or benchmark price is provisional, or a run was saved before these fields were recorded.
  Returns equal at the displayed 2 decimals share a rank and are marked as a tie. "No buy signals" is shown
  separately from "all buys rejected". Otherwise the runs are shown side by side with the reasons;
* opt in to a **scheduled refresh** (daily or weekly) per plan, with an **in-app results inbox**. Refreshes can be
  paused. Failures are recorded as failures with exponential backoff and pause automatically after 3 in a row. No
  outcome is ever fabricated;
* set onboarding preferences, **export** all their Trading Desk data as JSON, and **delete** it after typing `DELETE`.
  The usual market and lookback pre-fill a fresh Backtest Lab plan (see below);
* send product feedback, and opt in to counting their use of the product (see *Usage metrics*).

No broker, order, ledger or kill-switch capability is exposed. The account layer (`trading_system/saas`) never imports
broker, OMS or ledger code. The only writes it adds to the read-only dashboard are a narrow allowlist of `POST` routes
for account data, listed below.

What is sent where:

* **Lab simulations** are computed by the server. Each run sends the ticker and Lab settings to the stateless
  `GET /api/lab/run`, with or without an account. The run is not linked to an account or stored unless the
  customer chooses **Save to workspace**.
* **Save to workspace** is the only step that adds research to an account. A saved plan may contain public Lab
  settings only; holdings fields are rejected.
* **The holdings CSV and saved Lab snapshots** stay in the browser and are never sent.

**Lab defaults.** When a signed-in customer opens a fresh Lab, it starts from their usual market (India: `RELIANCE.NS`
with India delivery costs; United States: `SPY` with US costs; *Choose per ticker* leaves the ticker alone) and usual
lookback. It shows a note saying so. Nothing runs until they choose *Run Simulation*. Defaults are never applied
over a shared or saved plan link (`/lab?symbol=...`, including *Open plan in Lab*), a ticker handoff, an opened
snapshot, a completed run or any setting the customer has already changed.

**Signing out** hides private views at once. The app says *signed out* only after the server confirms the session is
gone. If `/auth/logout` fails or cannot be reached, the header shows *Sign-out not confirmed* with *Retry sign out*.
Private data stays hidden meanwhile.

## Sign-in model

* Trading Desk is a standalone product. It uses an external OIDC provider with **its own client registration**
  (client ID, secret and exact redirect URI), its own server-side sessions, its own **host-only session cookie** and
  its own database.
* Authorization code flow with PKCE (S256), using [Authlib](https://docs.authlib.org/). The state is random, single
  use and expires after 10 minutes. The nonce is random. The redirect URI is exact: `SAAS_PUBLIC_ORIGIN` +
  `/auth/callback`.
* Each sign-in attempt is **bound to the browser that started it** by a temporary `__Host-td_auth_flow` cookie
  (`Secure; HttpOnly; SameSite=Lax; Path=/`, 10 minutes, random value stored only as a hash). The callback is refused
  if the cookie is missing or different (login CSRF), the presented state is spent either way, and the flow cookie is
  cleared on success and on every error.
* ID tokens are verified with [joserfc](https://jose.authlib.org/) against the issuer's JWKS: signature, `iss`, `aud`,
  `azp` (required with several audiences and, whenever present, must equal this client ID), `exp`/`iat` with 60 s
  leeway, and `nonce`. The issuer is compared **byte for byte as configured, including any trailing slash**; discovery
  is fetched from the issuer with one trailing slash removed and must name exactly that issuer. An unknown signing
  key triggers one forced JWKS refresh, to handle key rotation.
* Sessions are stored on the server. Each is a random 256-bit token kept only as a SHA-256 hash, expires after 12
  hours by default and is revoked on logout. Signing in again in the same browser revokes the session it replaces.
  The cookie is `__Host-td_session`: `Secure; HttpOnly; SameSite=Lax; Path=/` with no `Domain`.
* The bundled server runs without access logs. If another ASGI server is used, a filter on the `uvicorn.access`
  logger strips query strings (authorization codes, state) from `/auth/*` lines.
* Every write needs an `Origin` exactly equal to `SAAS_PUBLIC_ORIGIN` (and `Sec-Fetch-Site: same-origin` when the
  browser sends it), a session, the per-session `X-CSRF-Token`, JSON, and a body of at most 16 KB.
* Data is keyed by the verified **issuer + subject + product** (`trading-desk`). Every query is scoped to the
  signed-in account on the server. No passwords, no homegrown crypto, no trusted identity headers. Tokens, codes and
  claims are never logged.

## Configuration

| Variable | Required | Meaning |
|---|---|---|
| `SAAS_ENABLED` | yes | Exactly `1` to opt in. Anything else keeps accounts off. |
| `SAAS_OIDC_ISSUER` | yes | Issuer URL exactly as the provider's discovery document states it, including any trailing slash (https; `http` only for loopback development). |
| `SAAS_OIDC_CLIENT_ID` / `SAAS_OIDC_CLIENT_SECRET` | yes | This app's own registration. Keep the secret in the deployment's secret store, never in git. |
| `SAAS_PUBLIC_ORIGIN` | yes | Exact public origin, e.g. `https://desk.example.com`. Register `<origin>/auth/callback` as the redirect URI. |
| `SAAS_DATABASE_URL` | yes | `postgresql://...` (psycopg 3 from the `postgres` extra; options such as `?sslmode=require` pass through) for hosted use, in a separate database for this product, or a `sqlite:///path/file.sqlite` file for single-node or local use. In-memory databases are rejected. |
| `SAAS_SESSION_HOURS` | no | Session lifetime, 1–168 (default 12). |
| `SAAS_REFRESH_WORKER` | no | `0` disables the in-process refresh loop. Then run `refresh-due` from a scheduler instead. |
| `SAAS_SUPPORT_EMAIL` | no | Support contact shown on `/pricing`, `/privacy` and `/terms` (default `harshkedia600@gmail.com`). |
| `SAAS_EXPECTED_OIDC_ISSUER` / `SAAS_EXPECTED_OIDC_CLIENT_ID` | no | Deployment guard for moving an existing account deployment (see below). Unset by default. |

**Moving accounts to a new host.** Accounts are keyed by the verified issuer + subject, and some providers (for
example Microsoft Entra) issue a different subject for each app registration. A new host keeps existing customers'
data only if it uses the same issuer, byte for byte, and the same client ID (add the new `<origin>/auth/callback` to
the existing registration). To enforce this, set both `SAAS_EXPECTED_OIDC_ISSUER` and `SAAS_EXPECTED_OIDC_CLIENT_ID`
to the values the existing deployment uses. When either is present (even blank), the app, `migrate`, `refresh-due`
and `metrics` refuse to start unless both are non-blank, accounts are enabled and completely valid, and
`SAAS_OIDC_ISSUER` and `SAAS_OIDC_CLIENT_ID` match them exactly. A failure names the settings only (never values), and
nothing is migrated, signed in or served as a guest. Accounts are never linked by email.

Install the optional extras, then create or upgrade the schema (versioned migrations; the app also migrates at
startup):

```bash
python -m pip install -c requirements.lock -e ".[ui,saas]"        # add ",postgres" for a hosted Postgres driver
python -m trading_system.saas migrate                              # on Postgres, concurrent startups are serialized
python -m trading_system.saas refresh-due --limit 20               # cron/scheduler alternative to the worker
python -m trading_system.saas metrics --days 28                    # aggregate counts only (no IDs or research content)
```

Container hosting: `deploy/demo/Dockerfile` installs the `ui,saas,postgres` extras, so the existing hosted image can
opt in purely through `SAAS_*` settings. Without them it behaves exactly as before: the guest demo runs and
`/api/account` reports `enabled: false`. Build with `--build-arg EXTRAS=ui` for a guest-only image. The `postgres`
extra uses a supported version range rather than a lock pin, because the lock is generated on a platform without
psycopg binary wheels.

Scheduled refreshes are leased with a one-time token. The run, its inbox item and the next schedule are written in
one transaction, and only while that lease is current. If the plan is deleted, paused, switched off or rescheduled
during the run, or a stale worker finishes after its lease was taken again, the result is discarded and nothing is
written. Saving a plan writes the record and its first verified result in one transaction.

## HTTP surface

| Method and path | Purpose |
|---|---|
| `GET /api/account` | Public JSON `{enabled, authenticated, ...}`, `Cache-Control: no-store`. When disabled: `{"enabled": false, "authenticated": false}`. No configuration is revealed. |
| `GET /auth/login?next=` | Starts sign-in. `next` must be one of the app's own pages; anything else falls back to `/workspace`. |
| `GET /auth/callback` | Verifies the browser-bound state, code, PKCE and ID token, then creates a session (revoking any session it replaces). |
| `POST /auth/logout` | Revokes the session and clears the cookie. |
| `GET /workspace` | Signed-in workspace (charcoal/amber, desktop and mobile). |
| `GET /api/research`, `GET /api/research/{id}`, `GET /api/research/{id}/runs/{run_id}`, `GET /api/research/compare?runs=` | Owner-scoped reads. |
| `POST /api/research`, `POST /api/research/{id}/rerun`, `.../schedule`, `.../rename`, `.../delete` (`{"confirm": true}`) | Save (verified rerun first; nothing is stored if it fails), rerun, refresh schedule or pause, rename, delete. |
| `GET /api/lab/plan-link?id=` | Lab URL that reopens a saved plan's public settings. |
| `GET /api/inbox`, `POST /api/inbox/read` | Results inbox. |
| `POST /api/account/preferences`, `GET /api/account/export`, `POST /api/account/delete` (`{"confirm": "DELETE"}`) | Preferences, export, confirmed deletion of all Trading Desk data for this account. |
| `POST /api/feedback` | Category plus message (at most 1,000 characters). |
| `GET /pricing`, `GET /privacy`, `GET /terms` | Public pricing, privacy policy and terms of service (charcoal/amber, dark & light, listed in `/sitemap.xml`). |
| `POST /api/billing/checkout`, `POST /api/billing/portal`, `POST /api/billing/cancel` | Authenticated + Origin + CSRF billing checkout, self-serve portal and cancel-at-period-end actions (when `BILLING_ENABLED=1`). |
| `POST /api/billing/webhook/{provider}` | Provider-to-server webhook (`stripe`, `razorpay` or `paddle`). Exempt from Origin/CSRF; verifies HMAC-SHA256 over raw bytes before JSON parsing and deduplicates by `(provider, event_id)` transactionally. |
| `POST /api/email/test` | Authenticated + Origin + CSRF rate-limited (3/hr) test email to the account's saved notification email. |

Limits:

* When `BILLING_ENABLED=0` (default): 50 saved plans, the latest 20 runs per plan, 200 inbox items and 30 server-side
  simulations per account per hour.
* When `BILLING_ENABLED=1`:
  * **Free:** 5 saved plans, 1 active scheduled refresh, 30 simulations/hr, in-app inbox.
  * **Pro:** 50 saved plans, 25 active scheduled refreshes, 120 simulations/hr, opt-in scheduled refresh email digests.

## Pluggable commercial billing (`BILLING_ENABLED=1`)

Billing is off by default and fails closed unless `BILLING_ENABLED=1` *and* every required variable for
`BILLING_PROVIDER` (`stripe`, `razorpay` or `paddle`) is present. Partial config logs variable names only (never
secrets), keeps billing off and shows *"Pro billing coming soon — Free tier is active"* on `/pricing`. No extra pip
packages are required (uses stdlib `hmac`/`hashlib` + `httpx`).

| Provider | Required variables | Webhook endpoint & signature |
|---|---|---|
| `stripe` | `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID` | `POST /api/billing/webhook/stripe` · `Stripe-Signature` HMAC-SHA256 (±300 s window). Supports Checkout, Billing Portal and cancel-at-period-end. |
| `razorpay` | `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_PLAN_ID` | `POST /api/billing/webhook/razorpay` · `X-Razorpay-Signature` HMAC-SHA256. Supports Subscription creation and cancel-at-cycle-end. |
| `paddle` | `PADDLE_API_KEY`, `PADDLE_WEBHOOK_SECRET`, `PADDLE_PRICE_ID` (optional `PADDLE_ENV=live\|sandbox`) | `POST /api/billing/webhook/paddle` · `Paddle-Signature` (`ts=...;h1=...`) HMAC-SHA256 (±300 s window). Supports Checkout, Customer Portal and cancel-at-period-end. |

Schema migration v3 creates `saas_subscriptions` and `saas_billing_events` (`PRIMARY KEY (provider, event_id)`) and
adds `notification_email` and `email_digest_enabled` to `td_preferences`. Subscription summaries are included in
`GET /api/account/export` and removed on `POST /api/account/delete`.

## Outbound transactional email (`EMAIL_PROVIDER`)

Email delivery is off unless `EMAIL_PROVIDER` (`acs`, `resend` or `smtp`), a valid `EMAIL_FROM` and provider
credentials are set (partial config fails closed and logs variable names only):

| Provider | Required variables | Notes |
|---|---|---|
| `acs` | `EMAIL_FROM`, `ACS_EMAIL_CONNECTION_STRING` (`endpoint=https://...;accesskey=...`) | Signed with Azure Communication Services HMAC-SHA256 (`x-ms-date`, `host`, `x-ms-content-sha256`, `POST /emails:send?api-version=2023-03-31`). |
| `resend` | `EMAIL_FROM`, `RESEND_API_KEY` | `POST https://api.resend.com/emails`. |
| `smtp` | `EMAIL_FROM`, `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD` (optional `SMTP_PORT=587`, `SMTP_TLS=1`) | Standard `smtplib` STARTTLS / SSL (`465`). |

Customers opt in from Workspace (*Preferences & privacy*) by saving a notification email and checking *Email me a
digest*. When a scheduled refresh completes or pauses after repeated failures, one digest email is sent **outside**
the database transaction on a best-effort basis so delivery failures never disrupt refresh recording. When
`BILLING_ENABLED=1`, refresh email digests and `POST /api/email/test` require Pro.

## Custom domain & branded Entra External ID setup

For a standalone production deployment on your own HTTPS domain (e.g. `https://desk.example.com`):

1. **Custom domain & TLS:** Point your DNS record (`CNAME`/`A` + `asuid` TXT verification on Azure Container Apps)
   to the container ingress with a managed TLS certificate. Set `PUBLIC_BASE_URL=https://desk.example.com` and
   `SAAS_PUBLIC_ORIGIN=https://desk.example.com`. Trading Desk automatically sends
   `Strict-Transport-Security: max-age=31536000; includeSubDomains` whenever the request or configured origin is HTTPS.
2. **Branded Entra External ID (CIAM):**
   * Create a dedicated Entra External ID tenant and register one Web application for Trading Desk only.
   * Set the exact redirect URI to `https://desk.example.com/auth/callback` (no wildcards).
   * Configure Company Branding (charcoal/amber Trading Desk logo, colours and links to `/privacy` and `/terms`) and a
     sign-up/sign-in user flow collecting email + display name.
   * Set `SAAS_OIDC_ISSUER` to the exact `issuer` from your tenant's `/.well-known/openid-configuration` (preserving
     any trailing slash), and store `SAAS_OIDC_CLIENT_ID` and `SAAS_OIDC_CLIENT_SECRET` in your platform's secret
     store (never in git).
3. **Dedicated database:** Provision a standalone PostgreSQL 16 database solely for Trading Desk, pass
   `SAAS_DATABASE_URL=postgresql+psycopg://.../?sslmode=require`, and run `python -m trading_system.saas migrate`.

## Usage metrics (opt-in)

Metrics are off until the customer turns on *Count my use of Trading Desk*. These records are **not anonymous**:
each row holds the customer's internal account ID, the UTC day and one allowlisted action (`sign_in`,
`save_research`, `rerun`, `compare`, `schedule`, `export` or `feedback`). The ID is needed to count distinct and
returning accounts. Tickers, holdings, goals, results, names and emails are never stored. The rows are included in
the customer's export and removed by deletion.

Turning the setting off deletes the customer's rows in the same transaction. Recording a row checks the opt-in and
inserts in one statement, serialized with that change through the preferences row. A write racing with an opt-out
therefore never leaves a row behind. The `metrics` command reports only aggregates: distinct active accounts,
returning accounts and per-action totals.

## Local end-to-end run (development provider, generated users only)

`scripts/dev_oidc_provider.py` is an in-memory OIDC provider **for local testing only**. It has two generated users
(Alice Example and Bob Example), one RSA key and no persistence. It binds `127.0.0.1` only and needs only the `ui`
and `saas` extras (forms are parsed with the standard library, so `python-multipart` is not required).
`--client` registers the Trading Desk client ID, secret and exact redirect URI. `--trailing-slash` advertises the
issuer as `http://127.0.0.1:PORT/` to check exact issuer matching (set `SAAS_OIDC_ISSUER` to match).

```powershell
# Terminal 1: the dev provider with the Trading Desk client registration.
python scripts/dev_oidc_provider.py --port 9400 `
  --client trading-desk:dev-secret:http://desk.localhost:8787/auth/callback

# Terminal 2: Trading Desk (synthetic demo data) with accounts on
$env:SAAS_ENABLED = "1"
$env:SAAS_OIDC_ISSUER = "http://127.0.0.1:9400"
$env:SAAS_OIDC_CLIENT_ID = "trading-desk"
$env:SAAS_OIDC_CLIENT_SECRET = "dev-secret"
$env:SAAS_PUBLIC_ORIGIN = "http://desk.localhost:8787"
$env:SAAS_DATABASE_URL = "sqlite:///$($PWD -replace '\\','/')/var/accounts-dev.sqlite"
python -m trading_system demo --no-browser
```

Open <http://desk.localhost:8787/workspace> in Chromium, Edge or Firefox. `desk.localhost` is an optional local
loopback host name: these browsers resolve `*.localhost` to loopback and treat it as a secure context, so the
`Secure` `__Host-` cookies work over plain loopback http. Choose **Sign in**, then *Continue as Alice Example*. To
check customer isolation, sign in as *Bob Example* in a private window and confirm each customer sees only their own
research.

## Tests

```bash
python -m pytest tests/saas -q
# PostgreSQL contract run: any disposable server; each test gets its own schema, dropped afterwards.
SAAS_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/scratch python -m pytest tests/saas/test_accounts.py -q
```

The tests use the in-process dev provider and a disposable database for each test: a SQLite file, or a fresh
PostgreSQL schema when `SAAS_TEST_DATABASE_URL` (or `SAAS_TEST_POSTGRES_URL`) is set. CI's `saas-postgres` job runs
them against a throwaway `postgres:16` service container. They cover:

* disabled and partial configuration;
* PKCE, state, nonce and cookie attributes; browser-bound flow cookie and login CSRF; replaced-session revocation;
* exact issuer matching including a trailing slash; access-log redaction;
* invalid tokens (`aud`, `iss`, `nonce`, `exp`, `azp`), key rotation and forged state;
* an unreachable provider;
* Origin/CSRF and allowlist enforcement, and the plan allowlist and plan round trips;
* two isolated customers;
* persistence across restart and devices;
* reruns and comparability: risk settings, rejected buys, provisional and incomplete data, and ties;
* honest failures;
* scheduled refresh, pause and recovery; lease guards against pause, off, reschedule and delete during a run;
  atomic, idempotent completion; atomic first save;
* v1/v2 to v3 schema upgrade (subscriptions, webhook idempotency log, email digest preferences), and (PostgreSQL only)
  concurrent startup migrations;
* HSTS header, `/pricing`, `/privacy`, `/terms` pages and `/sitemap.xml`;
* Stripe, Razorpay and Paddle HMAC webhook verification (valid, tampered, expired replay, duplicate idempotency),
  checkout/portal/cancel flows, and Free vs Pro server-enforced caps;
* ACS HMAC-SHA256, Resend and SMTP email delivery, scheduled refresh digests and failure resilience;
* session expiry, logout and confirmed deletion;
* opt-in metrics.

`tests/saas/test_workspace_browser.py` drives real Chromium against real loopback servers (`desk.localhost` and
`idp.localhost`). It covers sign-in, onboarding, saving from the Lab, rerun, comparison, refresh controls, feedback,
CSRF headers, logout clearing private views (including after Back), a 390 px mobile layout for a second customer,
and deletion.

## Limitations

* The PostgreSQL path is covered by the contract tests above (run locally against a disposable PostgreSQL 16 with
  psycopg 3, and in CI). It has not been run against a managed cloud PostgreSQL service; check TLS settings
  (`sslmode`) for the chosen host.
* The in-process refresh worker suits a long-running container. On scale-to-zero or serverless hosting, set
  `SAAS_REFRESH_WORKER=0` and schedule `python -m trading_system.saas refresh-due`. Leases make concurrent workers
  safe.
* Refreshes of live-data plans call the same free public market-data sources as the Lab. If a source is unavailable,
  the run is recorded as failed and nothing is invented.
* The display name comes from the ID token and is kept only on the session row. It is not stored on the account.
* `scripts/dev_oidc_provider.py` is not an identity provider for production. Use a real OIDC provider with a
  dedicated Trading Desk client registration.
* Simulations are hypothetical research only. They are not investment advice and never place orders.
