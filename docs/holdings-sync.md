# Opt-in Kite holdings sync (local, read-only)

`python -m trading_system holdings-sync kite` writes the same canonical holdings CSV the Home page
exports (`holdings-INR-YYYY-MM-DD.csv`, exactly `symbol,quantity,average_price,last_price`) from your
own Zerodha account, for use in the Home page analyzer or TradeGate. It runs only when you run it, on
your machine; there is no server endpoint, background job or shared credential.

> **Read-only is enforced by Trading Desk, not by Kite.** A Kite Connect personal access token is
> **not** scoped to read permissions: it can also place orders through other API endpoints. Longer-lived
> read-only access is only available to platforms approved by Zerodha, which this is not. This command
> issues exactly one `GET https://api.kite.trade/portfolio/holdings`
> ([official contract](https://kite.trade/docs/connect/v3/portfolio/#holdings)), has no code path to any
> other endpoint or HTTP method, follows no redirects, ignores proxy environment variables and never
> places, modifies or cancels orders. Use it only for your own account.

## Run it

1. Create your own Kite Connect app and complete Zerodha's
   [login flow](https://kite.trade/docs/connect/v3/user/#login-flow) yourself to get today's
   `access_token` (it expires at 6 AM IST the next day). Trading Desk does not perform the login,
   exchange tokens, or see your API secret.
2. Supply the API key and access token for this one process only, never as command arguments:

   ```powershell
   # Windows PowerShell: hidden prompts when the variables are not set
   python -m trading_system holdings-sync kite --out-dir .
   ```

   or set `TS_KITE_API_KEY` and `TS_KITE_ACCESS_TOKEN` in the environment of that shell and clear them
   afterwards. Nothing is written to disk, the keyring, logs or a cache; the token is registered with
   the log redactor for the life of the process.
3. Review the summary and every `note:`/`excluded:` line, then load the CSV on the Home page or in
   TradeGate with currency **INR** (the currency and date are in the filename, not the columns).

**Offline alternative (no credential, no network):** `--from-json saved.json --asof YYYY-MM-DD` maps a
holdings response you already saved (the full `{"status": "success", "data": [...]}` envelope or just the
list). `--asof` is required here and must be the date you saved the file: a saved file carries no
trustworthy snapshot date, so an old file is never silently stamped as today. The date is checked before
the file is read.

Options: `--asof YYYY-MM-DD` (live GET: defaults to today in India; `--from-json`: required; never
future), `--out-dir`, `--overwrite` (an existing file is otherwise refused; the replacement is written to
a unique temporary file in the same folder, then renamed), `--exclude-unsupported` (see below).

## What is exported, and what fails closed

Only **settled** delivery quantity (`quantity`) of NSE/BSE `CNC` holdings whose ISIN is a listed equity
share (`INE…01…`) or fund unit/ETF (`INF…`), with Kite's `average_price` and `last_price`. The CSV is
validated by the same rules as the browser workflow (positive decimals with at most 8 places, ASCII
tickers, no duplicates, 5,000 rows, 1 trillion INR aggregate) and is byte-identical to the Home page
re-export of the same rows.

| Kite data | Result |
|---|---|
| `t1_quantity` (bought, not yet settled) | not exported; listed as a note, or as an exclusion when nothing is settled |
| `mtf.quantity` (margin-funded) | not exported; listed as a note |
| `collateral_quantity` (pledged) | exported (still owned); listed as a note |
| `average_price` with more than 8 decimals | rounded half-even to 8 decimals; listed as a note |
| bond, gold bond, rights entitlement or other non-equity ISIN | **whole sync refused**, unless `--exclude-unsupported`, which leaves it out and lists it |
| product other than `CNC`, exchange other than NSE/BSE, `short_quantity`, `used_quantity` (sale awaiting settlement), `discrepancy: true`, zero/missing price, missing or ill-typed field, duplicate symbol | **whole sync refused**; no file is written |
| HTTP error, `TokenException` (log in again), non-JSON, redirect, >4 MiB, error envelope | **whole sync refused** |

Error output names the ticker and reason only; it never prints the token, API key, ISIN, user id or
the raw response.

## Limitations

* One broker (Zerodha Kite Connect v3) and INR only. No cash balance, mutual funds held outside the
  exchange, positions, history, realized P&L, dividends or taxes.
* `last_price` is Kite's last traded price at the time of the request, not a verified close.
* Tickers are Kite trading symbols (for example `M&M`, `BAJAJ-AUTO`); review TradeGate's ticker
  conventions. The currency is not a column, so select INR yourself in TradeGate.
* The shared canonical ticker rule requires a leading letter, so holding a symbol that starts with a
  digit (for example `3MINDIA` or `5PAISA`) refuses the whole sync, exactly as the Home page would.
* Behind a corporate proxy the request fails (proxies are deliberately ignored); use `--from-json`.
