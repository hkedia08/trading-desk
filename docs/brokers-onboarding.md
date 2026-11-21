# Broker onboarding (sandbox / paper only)

Everything in this guide is about **testing without real money**. Nothing here needs funding, a bank link or
a live account, and this build cannot place a real-money order: LIVE is not wired (`LiveNotWiredError`) and
the Dhan adapter refuses Dhan's production host. Real accounts are a later, optional step (sections 3-5).

Check any setup at any time without placing orders:

```powershell
python -m trading_system broker check --market US --env sandbox
python -m trading_system broker check --market IN --env sandbox
```

Each broker is reported as `OK`, `FAILED` (built, but a read failed), `UNAVAILABLE` (e.g. the broker
cannot be reached) or `NOT CONFIGURED` (no credentials / optional package). Exit code 0 only when the broker the next
sandbox run would use is `OK`.

## 1. What works today with no money and no bank link

| Market | Environment | Broker | What you need | Status |
|---|---|---|---|---|
| IN + US | `paper` (production, every 15 min) | built-in `PaperBroker` | nothing | running; unchanged by the sandbox work |
| US | `sandbox` (default) | Alpaca **paper** | Alpaca paper keys (email signup) | keys already in the keyring (`alpaca_key_id`, `alpaca_secret_key`); `broker check --market US` is `OK` |
| IN | `sandbox` | Dhan sandbox, fallback Kite dry-run | a KYC'd Dhan account (Dhan) or Kite Connect (Zerodha) | **not configured**: India stays on the built-in paper broker; see section 2 |

## 2. Dhan (India) - sandbox now needs a Dhan account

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

## 3. Later, optional: Dhan account + API (requires KYC and a bank link)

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

## 4. Later, optional: U.S. real account checklist (investing under LRS)

Only when you decide to invest real money with a U.S. broker; none of this is needed for the paper setup
above, and no U.S. live broker is wired in this build.

* [ ] **Cash** account type (no margin: LRS does not allow leveraged overseas positions; this system is cash-only).
* [ ] **W-8BEN** filed (non-US person; claims the India-US treaty rate on U.S. dividends, 25% instead of 30%).
* [ ] **LRS remittance** through your bank with **Form A2** (and the bank's LRS declaration); USD 250,000 per
      financial year limit across all LRS purposes.
* [ ] **TCS**: 20% TCS on LRS remittances for investment above **₹10 lakh per financial year** (collected by
      the bank, credited against your income tax; track it, claim it in the ITR).
* [ ] **Fractional shares** permission enabled (needed for the fractional U.S. plan; otherwise plan whole
      shares).
* [ ] U.S. stock trading permission and (optional) market-data subscriptions.
* [ ] Report foreign assets (Schedule FA) and claim foreign tax credit (Form 67) - ask your CA.

## 5. U.S. estate tax note (informational - consult a CA)

Non-resident aliens (an Indian resident investing via LRS) are exposed to **U.S. federal estate tax on
U.S.-situs assets above USD 60,000** (U.S. stocks and U.S.-domiciled ETFs count; rates up to 40%), and there is
no India-U.S. estate tax treaty to raise that exemption. A common alternative is **Ireland-domiciled UCITS
ETFs** listed in London, e.g. **CSPX** (iShares Core S&P 500 UCITS, USD, accumulating), which are generally
not U.S.-situs and have 15% U.S. dividend withholding at fund level. This system's U.S. strategies trade U.S.
listings (SPY etc.); switching to UCITS would be a strategy change and is not done here. This note is
informational only - confirm the current rules and your situation with a chartered accountant.
