# ◆ Trading Desk

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Guest demo](https://img.shields.io/badge/guest%20demo-Vercel-000000.svg)](https://paper-trading-demo-pink.vercel.app/)
[![Watch the launch demo](https://img.shields.io/badge/YouTube-Launch%20Demo-ff0000.svg)](https://youtu.be/iwLtKjIcMr8)

**Trading Desk** is a private, in-browser holdings CSV analyzer, a Backtest Lab for Indian and U.S. equities, and a self-hosted paper-trading desk. **No live broker is wired.** The web UI cannot place orders, modify the paper ledger or operate the kill switch.

[Review holdings](https://paper-trading-demo-pink.vercel.app/) · [Try Backtest Lab](https://paper-trading-demo-pink.vercel.app/lab) · [View the simulated paper desk](https://paper-trading-demo-pink.vercel.app/paper) · [Watch the walkthrough](https://youtu.be/iwLtKjIcMr8)

These guest links need no account and use the Vercel demo, which follows `main`; check its `/healthz` `release` field or page footer for the engine and commit it is running. It has no sign-in or Research Workspace.

**Version note:** The latest published [GitHub release is `v3.2.0`](https://github.com/hkedia08/trading-desk/releases/latest). These docs follow `main`, which uses Lab engine `lab-v3.5`. A separate, older [Azure deployment](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/) hosts the signed-in workspace pages below; on 2026-12-27 its Lab still reported `lab-v3.2`, so its Lab results can differ from `main` and the Vercel demo. Check a host's `/healthz` `release` field or page footer for its engine and commit ([details](docs/LAUNCH.md#identify-the-deployed-release)). The Python distribution has separate metadata (`trading-system`, version `0.1.0`).

## Run the demo locally

Clone the repo and create a virtual environment with Python 3.12+:

```bash
git clone https://github.com/hkedia08/trading-desk.git
cd trading-desk
python -m venv .venv
```

Activate it with `.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS/Linux, then run:

```bash
python -m pip install -c requirements.lock -e ".[ui]"
python -m trading_system demo
```

Open <http://127.0.0.1:8787/> if the browser doesn't launch. Use `--no-browser` to skip auto-launch or `--port 8790` to pick another port. Demo startup seeds only `<TS_HOME>/var/demo` (the checkout by default), not `var/paper`, and does not contact market-data providers. On `/lab`, explicitly select **Offline** before running to use synthetic prices; a market-data run requests public Yahoo data.

Alternatively, run `docker compose -f docker-compose.demo.yml up --build` from the clone and open <http://127.0.0.1:8787/>. For a hosted ASGI demo or a static export (no dynamic simulations), see the [deployment guide](docs/LAUNCH.md#demo-deployment).

## Review your holdings privately

Home (`/`) starts empty. Choose a UTF-8 CSV, select **INR or USD** and the broker snapshot date, review the four mappings and confirm it contains settled, long-only cash equities. Zerodha Kite-style `Instrument,Qty.,Avg. cost,LTP` headers can be suggested; ambiguous columns must be mapped explicitly. The summary uses file prices only and shows invested cost, snapshot value, unrealized P&L and concentration. Invalid or duplicate rows block all totals and export.

**The CSV and results stay in tab memory:** no upload, account linkage, browser storage or live quotes. Clearing, reloading or leaving discards them. The optional [TradeGate](https://github.com/hkedia08/tradegate) CSV download is local and contains exactly `symbol,quantity,average_price,last_price`; use the same currency in TradeGate and carry the snapshot date separately. See the [supported CSV format and privacy limits](docs/ui.md#your-actual-holdings-private-csv-workflow). Zerodha users can instead run the opt-in local [read-only Kite holdings sync](docs/holdings-sync.md) to write the same CSV; its access token is not itself read-only.

![Trading Desk holdings CSV review](docs/assets/holdings-overview.png)

## Backtest Lab

- **Simulate, measure and compare.** Try five editable strategies with next-open fills, hypothetical gross and net returns, a same-market benchmark, drawdowns and bootstrap ranges. Select India delivery, India intraday or U.S. equity costs as appropriate for the ticker. See the [fee registry](docs/reference-rates.md) for sources and limitations.
- **Know which data you used.** Market mode uses Yahoo historical bars. Invalid ticker data stops the run; missing benchmark sessions suppress benchmark returns and block ranking in research comparisons. The Lab never silently substitutes synthetic prices. Save completed snapshots in this browser, compare them, or download a research comparison as JSON. The [Lab guide](docs/ui.md#backtest-lab-saved-runs-and-cost-reconciliation) explains comparability, cost reconciliation and `lab-v3.5` rules.
- **Export a policy, not an order.** The Lab downloads or copies TradeGate `policy.yaml` for backtest, paper and sandbox modes only. It is not applied automatically and does not authorize live trading. Treat it as a draft: review the limits yourself in the TradeGate version you run. The Lab's TradeGate links open the [hosted TradeGate app](https://hkedia08-tradegate.hf.space/), a paper preflight that places no orders; the final risk decision stays yours.

[![Backtest Lab comparison](docs/assets/backtest-comparison.png)](docs/assets/backtest-comparison.png)

### MCP clients

Use a local stdio server named `trading-desk-mcp`, with the installed environment's Python as the command and `["-m", "trading_system", "mcp"]` as arguments (or use `trading-system mcp`). It supports MCP `2024-11-05` and exposes `list_strategies_and_costs`, `run_backtest`, `compare_strategies` and `export_tradegate_policy`. For example, call `compare_strategies` with:

```json
{"symbol":"AAPL","strategy":"dual_ema","second_strategy":"rsi_reversion","range":"2y","offline":true}
```

`offline: true` selects synthetic data; leave it off for market data. Compare data fingerprints when reproducing a run: dates can roll and providers can revise prices. The policy tool returns YAML text; it never writes a file or applies a policy.

### Guest access and optional extras

Holdings review, manual backtests, browser-local saves and MCP do not require a Trading Desk account. On-device drafting requires browser support; the separate server-configured AI planner is off by default. Neither is required to run the Lab. See the [Lab guide](docs/ui.md#backtest-lab-saved-runs-and-cost-reconciliation).

Deployments can configure an [OIDC Research Workspace](docs/accounts.md) for server-verified saved plans, reruns and comparisons across devices, optional scheduled refreshes and an inbox. **Save to workspace** sends plan inputs for a server rerun, not a holdings CSV or browser-saved Lab snapshot. Configure a separate PostgreSQL database for hosted accounts; email digests and billing have separate configuration. The separate Azure deployment's [workspace](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/workspace) (sign-in), [pricing](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/pricing), [privacy](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/privacy) and [terms](https://trading-desk.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/terms) pages describe that deployment, not the Vercel guest demo.

## Run your own paper desk

The optional `/paper` view reads the server's simulated ledger, **not your imported holdings**. The local scheduler uses exchange calendars and historical market data for next-open paper fills, with statutory costs, data-quality checks, crash recovery and a latching kill switch. The demo ships synthetic state; a local paper installation uses `var/paper` instead.

Choose one installer; it creates `.venv`, installs pinned dependencies and registers the 15-minute tick. Unlike `demo`, its initial tick can fetch market data and update paper state.

```powershell
# Windows (Task Scheduler)
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
.\.venv\Scripts\python -m trading_system status
```

```bash
# Linux (systemd user timer)
./scripts/install.sh
.venv/bin/python -m trading_system status
```

With the virtual environment active, `python -m trading_system ui` (requires `.[ui]`) opens the dashboard, `python -m trading_system report` writes a static report, and `python -m trading_system run-daily --market IN` or `--market US` manually runs the latest completed session. Use the [operations runbook](docs/ops.md) for schedules, status and kill-switch or recovery commands.

| Market | Default paper account | Default strategy mix |
| --- | --- | --- |
| India (NSE) | INR 1,000,000, whole shares | 40% NIFTYBEES, 30% low volatility, 30% SMA200-guarded momentum |
| U.S. (NYSE/Nasdaq) | USD 100,000, fractional shares | 100% SPY |

See the [strategy-mix decision](docs/decisions/2026-11-strategy-mix.md) for the dated changeover and research rationale. The separate [Trading Research repository](https://github.com/hkedia08/trading-research) contains studies, backtests and selected historical forward-ledger snapshots, not the running paper desk or its current ledgers. Trading Desk can display local research ledgers read-only when `[paths] research_dir` points to them.

| Paper desk | Positions | Risk and data | Research |
| --- | --- | --- | --- |
| [![Paper desk](docs/assets/desk-overview.png)](docs/assets/desk-overview.png) | [![Positions](docs/assets/positions.png)](docs/assets/positions.png) | [![Risk and data](docs/assets/risk-data.png)](docs/assets/risk-data.png) | [![Research](docs/assets/research.png)](docs/assets/research.png) |

## Documentation and development

[UI guide](docs/ui.md) · [Accounts](docs/accounts.md) · [Architecture](docs/ARCHITECTURE.md) · [Design](docs/DESIGN.md) · [Operations](docs/ops.md) · [Deployment](deploy/README.md) · [Data and calendars](docs/data.md) · [Strategies](docs/strategies.md) · [Paper broker](docs/broker.md) · [Risk](docs/risk.md) · [Fee registry](docs/reference-rates.md) · [Launch kit](docs/LAUNCH.md)

```bash
python -m pip install -c requirements.lock -e ".[dev,ui,saas]"
python scripts/ci.py
# Faster offline loop:
python -m pytest -m "not slow and not integration and not network" -q
```

## Disclaimer

Holdings are user-supplied snapshots, not verified broker balances or live quotes. Synthetic demos and historical simulations do not predict future returns. Trading Desk does not provide investment, tax, regulatory or legal advice and cannot execute real trades.

## License

[MIT License](LICENSE) · Copyright (c) 2026 Harsh Kedia.
