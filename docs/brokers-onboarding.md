# Broker onboarding (sandbox / paper only)

Everything in this guide is about **testing without real money**. Nothing here needs funding, a bank link or
a live account, and this build cannot place a real-money order: LIVE is not wired (`LiveNotWiredError`), the
Dhan adapter refuses Dhan's production host, and the IBKR adapter refuses the live ports and non-paper
accounts. Real accounts are a later, optional step (sections 4-6).

Check any setup at any time without placing orders:

```powershell
python -m trading_system broker check --market US --env sandbox
python -m trading_system broker check --market IN --env sandbox
```

Each broker is reported as `OK`, `FAILED` (built, but a read failed), `UNAVAILABLE` (e.g. IB Gateway not
running) or `NOT CONFIGURED` (no credentials / optional package). Exit code 0 only when the broker the next
sandbox run would use is `OK`.

## 1. What works today with no money and no bank link

| Market | Environment | Broker | What you need | Status |
|---|---|---|---|---|
| IN + US | `paper` (production, every 15 min) | built-in `PaperBroker` | nothing | running; unchanged by the sandbox work |
| US | `sandbox` (default) | Alpaca **paper** | Alpaca paper keys (email signup) | keys already in the keyring (`alpaca_key_id`, `alpaca_secret_key`); `broker check --market US` is `OK` |
| US | `sandbox` (optional) | IBKR **paper** | IBKR free-trial paper account + IB Gateway | see section 2 |
| IN | `sandbox` | Dhan sandbox, fallback Kite dry-run | a KYC'd Dhan account (Dhan) or Kite Connect (Zerodha) | **not configured**: India stays on the built-in paper broker; see section 3 |

## 2. IBKR free-trial paper account via IB Gateway (no funding, no bank)

You have a free-trial **paper** account (id starting with `D`, e.g. `DU…`, opened on the IBKR India portal
interactivebrokers.co.in, base currency INR, simulated ₹10,00,000). There is no API key: the API talks to IB
Gateway (or TWS) on your machine, and you log into the Gateway yourself. This system never asks for, sees or
stores your IBKR password.

### 2.1 Install and log in

1. Download **IB Gateway** (stable) from Interactive Brokers' website ("IB Gateway" download page; the same
   installer serves IBKR India users) and install it.
2. Start it, choose **IB API** and **Paper Trading**, and log in with your username and password (plus 2FA if
   prompted).
3. In the Gateway: *Configure → Settings → API → Settings*:
   * Socket port **4002** (paper; this system refuses the live ports 4001 and 7496).
   * Tick **Allow connections from localhost only**; trusted IPs: `127.0.0.1` only.
   * Untick **Read-Only API** if you want sandbox runs to place *paper* orders (`broker check` works either way).
   * *Lock and Exit*: keep the daily **auto-restart** enabled.
4. Install the optional package into the interpreter that runs the system:
   `python -m pip install -c requirements.lock -e ".[ibkr]"` (pins `ib_async` 2.0.1, the maintained successor
   of `ib_insync`; 2.1.0 is excluded because it requires `tzdata<2026`, which conflicts with the locked
   tzdata). Then `python -m pip check` should report no broken requirements.

**Weekly re-login.** IB Gateway can auto-restart daily but IBKR requires a full manual login at least once a
week (typically after the Sunday reset), and after any 2FA prompt. When the Gateway is logged out the IBKR
sandbox run is skipped ("IB Gateway/TWS is not listening …") or fails transiently; nothing is sent elsewhere.

**Headless options (optional, not required).** *IBC* (IbcAlpha/IBC) can start and log in TWS/Gateway
unattended, but it keeps your IBKR username and password in its own configuration file - only use it if you
accept that; this repository does not configure or store it. *IBeam* (Voyz/ibeam) automates the **Client
Portal Web API** gateway, which this adapter does not use. Manual weekly login is the recommended setup.

### 2.2 Point the US sandbox at IBKR

The packaged sandbox default for the US is Alpaca paper. To use IBKR instead, add to your user app config
(the file named by `pipeline.app_config` / `TS__PIPELINE__APP_CONFIG`):

```toml
[US]
broker = "ibkr_paper"

[US.broker_options]
port = 4002                         # IB Gateway paper (TWS paper: 7497)
account = "DU…"                     # your paper account id
allow_margin_paper_account = true   # only if `broker check` reports a margin-type paper account
fx_mode = "convert_base"            # INR-based paper account: see 2.3
```

Order and execution reads are bounded (`read_timeout`, default 8 s). On an empty account a slow read just
falls back to the session cache: the check reports `order_reads: session cache used …` and still passes.
Placing an order is stricter: if the duplicate-order lookup times out, the order is not sent.

**Read-Only API.** With **Read-Only API** ticked, the Gateway rejects completed-order requests (warning 321).
`broker check` still passes and shows `api_mode: READ-ONLY …` plus a NOTE: reads work, but sandbox orders
are refused (not sent; retried on the next run) until you untick it. The adapter connects with ib_async's
`readonly=True` flag either way. That flag only skips ib_async's own startup order sync, which never
completes in Read-Only mode and used to make the connect fail with an empty `TimeoutError`. Connection errors
now always name the exception type.

**Data farms.** Gateway warnings 2103/2105/2157 ("market data / HMDS / sec-def data farm connection is
broken") mean that the network blocks the Gateway's outbound connections to IBKR's data servers. Account,
cash, position and order reads do not use those farms, so `broker check` passes and reports `data_farms:
DEGRADED - broken: …`. Quotes and contract lookups may be slow or fail; a timed-out lookup shows
`us_stock_contract_ok: unknown`, and an order whose contract lookup times out is not sent. Try another
network or VPN and watch the Gateway's status bar.

**Client id.** The adapter uses API client id 17 (`client_id` in `[US.broker_options]`). Each API session
needs its own id: a second program using 17 at the same time is refused.

If IBKR is reachable but a read fails, `broker check` says so and the sandbox run fails: it deliberately does
**not** fall back to Alpaca, because silently switching accounts would mix two accounts in one ledger. To use
Alpaca instead, stop the Gateway or remove `ibkr_paper` from the config (and archive the US sandbox state if it
was already bound to IBKR).

Then run `python -m trading_system broker check --market US --env sandbox`. It connects read-only and
reports the account id, whether it is a paper account, its type (`cash`/`margin`), base currency, cash per
currency, the USD cash the planner would see, and whether a U.S. stock contract (SPY) qualifies (i.e. your
paper account has U.S. stock permission).

Sandbox state binding: the first sandbox broker that works for a market binds `var/sandbox/state/markets/US`
to it (`broker_binding.json`) because the OMS ledger belongs to one account. If US sandbox runs already used
Alpaca, archive (move away) that directory before switching to IBKR.

**Cash vs margin.** The adapter trades cash accounts only. Free-trial paper accounts may be created as
margin-type; then the check refuses with an explanation and you can opt in with
`allow_margin_paper_account = true` (paper only). The planner still sizes buys from cash and the risk limits
still forbid leverage, but IBKR itself would not stop a margin debit.

**Fractional shares.** Whole-share market-on-open orders use `tif=OPG`. IBKR does not accept fractional
quantities with OPG/MOC, so fractional MOO orders are sent as `DAY` market orders that execute just after
the next open (same handling as Alpaca). Fractional trading must be permitted on the (paper) account
(*Settings → Trading Permissions / fractional shares*); if IBKR rejects fractional orders, the OMS records
the rejection, and you can set `[US.planner] fractional_shares = false` in the user app config to plan
whole shares only.

### 2.3 INR base currency and U.S. (USD) trades

An IBKR India paper account holds INR. U.S. stocks settle in USD, so there are two ways to test:

* **Automatic / negative-USD handling (`fx_mode = "convert_base"`).** The adapter reports the account's total
  cash converted from INR to USD, so the planner can size U.S. buys. Rate sources, in order: IBKR's own
  `ExchangeRate` account value (free-trial sessions often send none), the **ECB daily reference rate**
  (INR/EUR ÷ USD/EUR), then Yahoo `INR=X`. A rate dated more than 5 days ago is rejected
  (`[US.broker_options] fx_max_age_days`); the rate is cached in `var/sandbox/state/brokers/fx/USD_INR.json`
  with its source and date, every rate used is written to the audit log (`ibkr_fx_rate`), and `broker check`
  prints it (`fx_rate: 93.93 INR/USD from ecb dated …`). With no usable rate the check/run fails with the list
  of sources tried. When an order
  fills, IBKR either converts automatically (where it offers auto-conversion) or books a **negative USD cash
  balance offset by your INR** (in a margin-type paper account that is effectively a USD loan and may accrue
  simulated interest). Your USD "cash" then moves with USD/INR, so OMS cash reconciliation can show small
  drift - acceptable for a paper test.
* **Manual FX conversion first (`fx_mode = "usd_cash_only"`, the default).** Convert part of the paper INR to
  USD yourself in TWS / Client Portal (a currency conversion / forex order, if your paper account offers the
  INR->USD pair - INR is a restricted currency at IBKR, so this may not be available). The adapter then sees
  only real USD cash and never relies on conversion; with no USD it simply plans no U.S. buys.

`broker check` shows `base_currency`, `cash_by_currency` and `usd_cash_reported`, so you can confirm which
case applies before any sandbox run.

**What you must provide for IBKR:** IB Gateway installed and logged into the paper account (weekly), API port
4002 enabled for localhost, `pip install -e ".[ibkr]"`, and the `[US]` user config above (account id; the two
options only if the check asks for them). No password or key is ever stored here.

## 3. Dhan (India) - sandbox now needs a Dhan account

*Status as observed on 2026-11-10:* `developer.dhanhq.co` is now **Dhan Cloud**; "Start Building" redirects to
`partner-login.dhan.co` ("Login via Dhan"), which requires an existing, KYC'd **Dhan trading account**. The
earlier email + mobile OTP sandbox signup (no account needed) is no longer offered. Opening a Dhan account
needs KYC and a linked bank account, so it is **out of scope for the no-money setup**:

* `broker check --market IN --env sandbox` reports `dhan_sandbox NOT CONFIGURED` and `kite_dry_run NOT
  CONFIGURED`, and IN sandbox runs are skipped with that reason.
* India keeps running on the built-in `PaperBroker` in the production `paper` environment (unchanged).
* `DhanBroker` is implemented from Dhan's official v2 docs and tested with mocked HTTP and the documented
  sample responses; its `DRY_RUN` endpoint (`broker = "dhan_dry_run"`) validates orders, maps the official
  security ids and audits the exact payload without sending anything (reads still need credentials).

## 4. Later, optional: Dhan account + API (requires KYC and a bank link)

Only when you decide to open a real Dhan account:

1. Open a Dhan account (KYC, bank link). Enable the equity cash segment.
2. Sandbox credentials: log into Dhan Cloud with the Dhan account and create sandbox credentials (client id and
   a 24-hour access token). Store them (values are never echoed):
   `python -m trading_system secrets set dhan_client_id` and `python -m trading_system secrets set dhan_access_token`.
   Tokens expire after 24 h: renew and re-run `secrets set dhan_access_token`.
3. Verify: `python -m trading_system broker check --market IN --env sandbox` (reads funds, holdings,
   positions, order book and the official instrument list).
4. Production API (not wired in this build): web.dhan.co → *My Profile → Access DhanHQ APIs* (24 h token, or
   API key/secret valid 12 months with a daily browser login), **TOTP 2FA**, daily logout/token expiry.
5. **Static IP** (SEBI retail-algo framework; required by Dhan for order placement/modification/cancellation
   APIs, not for reads). Register a primary (and optional secondary) IPv4/IPv6 on web.dhan.co or via the
   `/v2/ip/setIP` API; it cannot be changed for 7 days, and each person needs a unique IP. Options:
   * **Oracle Cloud Always Free** VM in the **Mumbai (ap-mumbai-1)** region with a reserved public IP: run the
     system (or just the order-sending process) there. Note: Oracle's signup asks for a card for identity
     verification even for Always Free resources.
   * **ISP static IP**: most Indian ISPs sell a static IP add-on for home broadband (monthly fee); register
     that IP and run from home.
6. SEBI framework (circular of 4 February 2025, effective 1 August 2025): retail algorithms below
   **10 orders/second** need no exchange registration but the broker tags the orders with a generic algo id;
   API access needs a static IP and 2FA and sessions are logged out daily. This system sends at most 8 orders/s
   (Dhan orders also capped at 200/min, 900/h, 6500/day).

## 5. Later, optional: IBKR real account checklist (U.S. investing under LRS)

Only when you decide to invest real money; none of this is needed for the paper setup above.

* [ ] **IBKR Pro** pricing (the plan offered to non-U.S. residents; API access and fractional shares included).
* [ ] **Cash** account type (no margin: LRS does not allow leveraged overseas positions; this system is cash-only).
* [ ] **W-8BEN** filed (non-US person; claims the India-US treaty rate on U.S. dividends, 25% instead of 30%).
* [ ] **LRS remittance** through your bank with **Form A2** (and the bank's LRS declaration); USD 250,000 per
      financial year limit across all LRS purposes.
* [ ] **TCS**: 20% TCS on LRS remittances for investment above **₹10 lakh per financial year** (collected by
      the bank, credited against your income tax; track it, claim it in the ITR).
* [ ] **Fractional shares** permission enabled (needed for the fractional U.S. plan; otherwise plan whole
      shares).
* [ ] **Paper account** linked to the real account for continued testing (IBKR creates one; enable it in
      *Settings → Paper Trading Account*).
* [ ] U.S. stock trading permission and (optional) market-data subscriptions.
* [ ] Report foreign assets (Schedule FA) and claim foreign tax credit (Form 67) - ask your CA.

## 6. U.S. estate tax note (informational - consult a CA)

Non-resident aliens (an Indian resident investing via LRS) are exposed to **U.S. federal estate tax on
U.S.-situs assets above USD 60,000** (U.S. stocks and U.S.-domiciled ETFs count; rates up to 40%), and there is
no India-U.S. estate tax treaty to raise that exemption. A common alternative is **Ireland-domiciled UCITS
ETFs** listed in London, e.g. **CSPX** (iShares Core S&P 500 UCITS, USD, accumulating), which are generally
not U.S.-situs and have 15% U.S. dividend withholding at fund level. This system's U.S. strategies trade U.S.
listings (SPY etc.); switching to UCITS would be a strategy change and is not done here. This note is
informational only - confirm the current rules and your situation with a chartered accountant.
