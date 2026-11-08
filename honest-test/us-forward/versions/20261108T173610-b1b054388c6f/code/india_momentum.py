"""Three pre-specified Indian paper portfolios; never changes forward ledgers."""

import argparse
import gzip
import hashlib
import json
import math
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from india_market_scan import (
    CACHE, IST, ROOT, decode_history, fetch_history, fetch_many,
    load_official, official_text, write_csv, NSE,
)
from momentum_improvements import buffered_holdings, matrices
from momentum_portfolio import _portfolio_metrics, monthly_signal_dates


OUTPUT = ROOT / "india-momentum"
END = pd.Timestamp("2026-11-05")
START = pd.Timestamp("2022-12-01")
CAPITAL = 1_000_000.
ETF_RISK = ["NIFTYBEES", "BANKBEES", "JUNIORBEES", "ITBEES", "PSUBNKBEES",
            "PHARMABEES", "MON100", "GOLDBEES"]
ETFS = [*ETF_RISK, "LIQUIDBEES"]
PRIOR_TRIALS = [
    ("Earlier Nifty rules", 31, "summary.json: rules_tested"),
    ("Single-index logistic settings plus confidence rule", 5, "ml_test.py; ml_summary.json"),
    ("Official-index logistic validation candidates", 4, "all-index-ml\\summary.json"),
    ("Pro-style", 1, "pro-style\\summary.json"),
    ("Pro-style-v2 active designs", 3, "pro-style-v2\\summary.json"),
    ("Foundation model", 1, "foundation-model\\summary.json"),
    ("Indian walk-forward active rules", 5, "walkforward-experiment\\summary.json"),
    ("Earlier official trend comparison", 2, "trend-model-comparison\\summary.json"),
    ("Archived US ETF active rules", 5, "us-market-experiment\\summary.json"),
    ("Recent US momentum designs/bases", 11, "momentum-improvements\\summary.json"),
]
TRIALS = sum(count for _, count, _ in PRIOR_TRIALS) + 6


def trade_cost(notional, side, kind, adv20, symbol=""):
    """Current Indian delivery tariffs + disclosed spread/slippage estimate."""
    if not np.isfinite(notional) or notional < 0 or side not in ("BUY", "SELL"):
        raise ValueError("Invalid trade notional or side.")
    if kind not in ("stock", "equity_etf", "non_equity_etf"):
        raise ValueError("Unknown security tax classification.")
    if notional == 0:
        return {key: 0. for key in ("stt", "stamp", "exchange", "sebi", "ipft",
                                    "brokerage", "dp", "gst", "slippage", "total")}
    stt_rate = .001 if kind == "stock" else .00001 if kind == "equity_etf" and side == "SELL" else 0.
    dp = (9.50 if symbol == "LIQUIDBEES" else 13.) if side == "SELL" else 0.
    exchange, sebi, ipft = notional * .0000307, notional * .000001, notional * 1e-10
    if kind == "stock":
        if not np.isfinite(adv20) or adv20 < 0:
            raise ValueError("Stock cost model requires a known prior traded-value proxy.")
        slip_rate = .0005 if adv20 >= 1e9 else .001 if adv20 >= 2.5e8 else .0025 if adv20 >= 5e7 else .005
    else:
        slip_rate = .001
    costs = {"stt": notional * stt_rate, "stamp": notional * .00015 if side == "BUY" else 0.,
             "exchange": exchange, "sebi": sebi, "ipft": ipft, "brokerage": 0., "dp": dp,
             "gst": .18 * (exchange + sebi + ipft + dp), "slippage": notional * slip_rate}
    costs["total"] = sum(costs.values())
    return costs


def security_kind(symbol):
    if symbol not in ETFS:
        return "stock"
    return "non_equity_etf" if symbol in ("MON100", "GOLDBEES", "LIQUIDBEES") else "equity_etf"


def execute(cash, units, targets, opens, prior_marks, adv):
    if any(not np.isfinite(weight) or weight < 0 for weight in targets.values()) or sum(targets.values()) > 1 + 1e-9:
        raise ValueError("Weights must be finite, cash-funded, long-only.")
    involved = set(units) | set(targets)
    frozen = {symbol for symbol in involved if not np.isfinite(opens.get(symbol, np.nan))
              or opens[symbol] <= 0}
    prices = {symbol: prior_marks.get(symbol, np.nan) if symbol in frozen else opens[symbol]
              for symbol in units}
    if any(not np.isfinite(value) or value <= 0 for value in prices.values()):
        raise ValueError("Unvalued frozen holding; cannot invent a fill.")
    equity = cash + sum(units[symbol] * prices[symbol] for symbol in units)
    frozen_value = sum(units.get(symbol, 0.) * prices.get(symbol, 0.) for symbol in frozen)
    active = involved - frozen

    def proposal(net):
        active_total = sum(targets.get(symbol, 0.) for symbol in active) * net
        scale = min(1., max(0., net - frozen_value) / active_total) if active_total else 1.
        desired, trades = {symbol: units[symbol] for symbol in frozen if symbol in units}, []
        for symbol in sorted(active):
            quantity = targets.get(symbol, 0.) * net * scale / opens[symbol]
            old = units.get(symbol, 0.)
            if quantity > 1e-12:
                desired[symbol] = quantity
            difference = quantity - old
            notional = abs(difference) * opens[symbol]
            if notional <= 1e-7:
                continue
            side = "BUY" if difference > 0 else "SELL"
            kind, liquidity = security_kind(symbol), adv.get(symbol, np.nan)
            missing_liquidity = kind == "stock" and not np.isfinite(liquidity)
            costs = trade_cost(notional, side, kind, 0. if missing_liquidity else liquidity, symbol)
            trades.append({"symbol": symbol, "action": side, "fill_price": opens[symbol],
                           "quantity": abs(difference), "notional": notional,
                           "estimated_fee": costs["total"],
                           "liquidity_note": "Missing prior ADV20; disclosed conservative 50bp slippage."
                           if missing_liquidity else "",
                           **{f"cost_{key}": value for key, value in costs.items()}})
        return desired, trades, sum(row["estimated_fee"] for row in trades)

    low, high = 0., equity
    for _ in range(80):
        mid = (low + high) / 2
        _, _, fee = proposal(mid)
        if mid + fee <= equity:
            low = mid
        else:
            high = mid
    desired, trades, fee = proposal(low)
    actual_value = sum(quantity * (prices[symbol] if symbol in frozen else opens[symbol])
                       for symbol, quantity in desired.items())
    cash_after = equity - actual_value - fee
    if cash_after < -1e-6 or fee > equity:
        raise ValueError("Execution funding failed; no success-shaped negative cash.")
    turnover = sum(row["notional"] for row in trades) / equity
    missing = [{"symbol": symbol, "action": "MISSING_OPEN_NO_FILL"} for symbol in sorted(frozen)]
    return max(0., cash_after), desired, fee, turnover, [*trades, *missing]


def simulate(closes, opens, targets, adv20, start):
    calendar = closes.index
    first = next((position for position in sorted(targets) if calendar[position] >= pd.Timestamp(start)), None)
    if first is None:
        raise ValueError(f"No executable monthly target at/after {start}.")
    cash, units, marks, previous, high = CAPITAL, {}, {}, CAPITAL, CAPITAL
    daily, trades = [], []
    for position in range(first, len(calendar)):
        date = calendar[position]
        fee, turnover = 0., 0.
        if position in targets:
            target = targets[position]
            if target["signal_date"] != calendar[position - 1]:
                raise ValueError("Target must use the previous completed session close.")
            cash, units, fee, turnover, fills = execute(
                cash, units, target["weights"], opens.loc[date].to_dict(), marks,
                adv20.iloc[position - 1].to_dict(),
            )
            trades.extend({"date": str(date.date()), "signal_date": str(target["signal_date"].date()), **row}
                          for row in fills)
            trades.append({"date": str(date.date()), "signal_date": str(target["signal_date"].date()),
                           "symbol": "", "action": "REBALANCE", "fee": fee, "turnover": turnover})
        value, stale = 0., 0
        for symbol, quantity in units.items():
            close = closes.at[date, symbol]
            if not np.isfinite(close):
                close, stale = marks.get(symbol, np.nan), stale + 1
            if not np.isfinite(close):
                raise ValueError(f"Missing holding mark: {symbol} at {date.date()}")
            marks[symbol] = float(close)
            value += quantity * close
        equity = cash + value
        if cash < -1e-6 or equity <= 0:
            raise ValueError("Cash/equity invariant failed.")
        high = max(high, equity)
        daily.append({"date": str(date.date()), "equity": equity, "cash": cash, "market_value": value,
                      "gross_exposure_percent": value / equity * 100, "daily_return": equity / previous - 1,
                      "drawdown_percent": (equity / high - 1) * 100, "fee": fee, "turnover": turnover,
                      "holding_count": len(units), "missing_held_closes": stale})
        previous = equity
    return daily, trades


def features(closes, raw, volume):
    jumps = raw.pct_change(fill_method=None).gt(.5) | raw.pct_change(fill_method=None).lt(-.6)
    adjusted_jumps = closes.pct_change(fill_method=None).gt(.5) | closes.pct_change(fill_method=None).lt(-.6)
    value = raw * volume
    return {
        "price": raw, "momentum": closes.shift(21) / closes.shift(252) - 1,
        "vol63": closes.pct_change(fill_method=None).rolling(63, min_periods=63).std() * math.sqrt(252),
        "adv63": value.rolling(63, min_periods=63).mean(),
        "adv20": value.rolling(20, min_periods=20).mean(),
        "median20": value.rolling(20, min_periods=20).median(),
        "complete": closes.notna().rolling(253, min_periods=253).sum().eq(253),
        "jump": (jumps | adjusted_jumps).astype(float).rolling(253, min_periods=253).sum().gt(0),
        "events": jumps | adjusted_jumps,
    }


def stock_rank(f, date, official_liquidity=None):
    price = f["price"].loc[date]
    adv = f["adv63"].loc[date] if official_liquidity is None else official_liquidity
    candidates = adv.loc[price.ge(50) & adv.notna()].sort_values(ascending=False, kind="stable").head(200)
    complete, vol = f["complete"].loc[date], f["vol63"].loc[date]
    quality = complete & vol.le(.8) & ~f["jump"].loc[date] & f["momentum"].loc[date].notna()
    ranking = f["momentum"].loc[date, candidates.index].loc[quality.reindex(candidates.index)].sort_values(
        ascending=False, kind="stable"
    )
    return ranking, {"date": str(date.date()), "price50_adv63": int((price.ge(50) & adv.notna()).sum()),
                     "top200": len(candidates), "complete253": int(complete.reindex(candidates.index).sum()),
                     "volatility_pass": int((complete & vol.le(.8)).reindex(candidates.index).sum()),
                     "quality_pass": len(ranking)}


def stock_targets(f, start=START, core=False):
    calendar = f["price"].index
    targets, counts, previous = {}, [], []
    for position in monthly_signal_dates(calendar):
        if position + 1 >= len(calendar) or calendar[position + 1] < start:
            continue
        rank, stage = stock_rank(f, calendar[position])
        previous = buffered_holdings(rank, previous, count=30, buffer_rank=60)
        weights = {symbol: 1 / 30 for symbol in previous}
        if core:
            weights = {symbol: weight * .2 for symbol, weight in weights.items()}
            weights["NIFTYBEES"] = .8
        stage["holdings"] = len(previous)
        counts.append(stage)
        targets[position + 1] = {"signal_date": calendar[position], "weights": weights}
    return targets, counts


def dual_weights(momentum):
    hurdle = momentum.get("LIQUIDBEES", np.nan)
    if not np.isfinite(hurdle):
        raise ValueError("Missing eligible defensive ETF momentum.")
    ranked = momentum.drop("LIQUIDBEES").dropna().sort_values(ascending=False, kind="stable")
    selected = ranked.loc[ranked > hurdle].head(3).index
    weights = {symbol: 1 / 3 for symbol in selected}
    if len(selected) < 3:
        weights["LIQUIDBEES"] = (3 - len(selected)) / 3
    return weights


def etf_targets(f):
    targets, stages = {}, []
    calendar = f["price"].index
    for position in monthly_signal_dates(calendar):
        if position + 1 >= len(calendar):
            continue
        date = calendar[position]
        eligible = f["complete"].loc[date] & f["median20"].loc[date].ge(10_000_000) & ~f["jump"].loc[date]
        values = f["momentum"].loc[date].where(eligible)
        usable = np.isfinite(values["LIQUIDBEES"])
        stages.append({"date": str(date.date()), "eligible_etfs": int(eligible.sum()),
                       "cash_eligible": bool(usable)})
        if usable:
            targets[position + 1] = {"signal_date": date, "weights": dual_weights(values)}
    return targets, stages


def clean_etf_start(calendar, targets, stages):
    """Longest contiguous eligible monthly tail through the frozen data cutoff."""
    start = None
    for row in reversed(stages):
        if not row["cash_eligible"]:
            break
        date = pd.Timestamp(row["date"])
        position = calendar.get_loc(date) + 1
        if position in targets:
            start = calendar[position]
    if start is None:
        raise ValueError("No clean ETF monthly tail through the cutoff; no long-history result claimed.")
    return start


def long_etf(symbol, listing):
    metadata = fetch_history(symbol + ".NS")
    first_trade = pd.Timestamp(metadata["result"]["meta"]["firstTradeDate"], unit="s", tz="UTC").tz_localize(None).normalize()
    first = max(pd.Timestamp(listing), first_trade)
    boundaries = [first]
    while boundaries[-1] + pd.DateOffset(years=5) < END + pd.Timedelta(days=1):
        boundaries.append(boundaries[-1] + pd.DateOffset(years=5))
    boundaries.append(END + pd.Timedelta(days=1))
    frames, provenance, corrections = [], [], []
    for begin, end in zip(boundaries, boundaries[1:]):
        envelope = fetch_history(symbol + ".NS", f"segment_{begin.date()}_{end.date()}")
        frame, fixed = decode_history(envelope, END)
        frames.append(frame)
        provenance.append({"url": envelope["source_url"], "fetched_at_utc": envelope["fetched_at_utc"],
                           "sha256": hashlib.sha256(frame.to_csv().encode()).hexdigest(),
                           "invalid_source_prices": frame.attrs["invalid_source_prices"],
                           "rejected_non_session_dates": frame.attrs["rejected_non_session_dates"]})
        corrections.extend(fixed)
    combined = pd.concat(frames).sort_index()
    combined = combined.loc[~combined.index.duplicated(keep="last")]
    return combined, {"official_listing": str(pd.Timestamp(listing).date()),
                      "provider_first_trade": str(first_trade.date()), "first_date": str(combined.index[0].date()),
                      "last_date": str(combined.index[-1].date()), "bars": len(combined),
                      "sources": provenance, "split_corrections": corrections,
                      "sha256": hashlib.sha256(combined.to_csv().encode()).hexdigest()}


def official_references():
    """Reuse official price-index archives; never fabricate TRI or index fills."""
    paths = list((ROOT / "all-index-ml" / "source").glob("nse_indices_*.csv"))
    paths += list((ROOT.parent / "all-index-month").glob("**/nse_indices_*.csv"))
    paths += list(ROOT.parent.glob("nse_indices_*.csv"))
    references = {"Nifty200": {}, "Nifty200Momentum30": {}}
    sources = []
    existing_dates = {pd.Timestamp(path.stem.removeprefix("nse_indices_")) for path in paths}
    # Historical NSE reports already cover 2019 onward; fill only the small recent gap.
    for date in pd.bdate_range("2026-09-01", END):
        if date in existing_dates:
            continue
        url = f"{NSE}/content/indices/ind_close_all_{date:%d%m%Y}.csv"
        try:
            official_text(url, f"nse_indices_{date.date()}.csv", "indices")
            paths.append(CACHE / "official" / "indices" / f"nse_indices_{date.date()}.csv")
        except OSError as exc:
            if getattr(exc, "code", None) == 404:
                continue
            raise
    for path in sorted(paths):
        frame = pd.read_csv(path)
        if not {"Index Name", "Index Date", "Closing Index Value"} <= set(frame.columns):
            raise ValueError(f"Invalid existing official index archive: {path}")
        selected = frame.loc[frame["Index Name"].str.lower().isin(["nifty 200", "nifty200 momentum 30"])]
        for _, row in selected.iterrows():
            expected = pd.Timestamp(path.stem.removeprefix("nse_indices_"))
            candidates = []
            for pattern in ("%d-%m-%Y", "%m-%d-%Y"):
                try:
                    candidates.append(pd.Timestamp(datetime.strptime(row["Index Date"], pattern)))
                except ValueError:
                    continue
            if expected not in candidates:
                # Holiday URLs can return the previous report; never score it as a new session.
                continue
            date = expected
            if date > END:
                continue
            name = "Nifty200" if row["Index Name"].lower() == "nifty 200" else "Nifty200Momentum30"
            value = float(row["Closing Index Value"])
            if date in references[name] and not np.isclose(references[name][date], value):
                raise ValueError(f"Conflicting official index closes for {name} at {date.date()}")
            references[name][date] = value
        if not selected.empty:
            sources.append({"path": str(path.relative_to(ROOT.parent)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    return {name: pd.Series(values).sort_index() for name, values in references.items()}, sources


def price_reference(series, daily_template):
    dates = pd.to_datetime([row["date"] for row in daily_template])
    missing = dates.difference(series.index)
    if len(missing):
        raise ValueError(f"Official reference missing {len(missing)} scored sessions; first {missing[0].date()}.")
    earlier = series.loc[series.index < dates[0]]
    if earlier.empty:
        raise ValueError("Reference has no prior close baseline.")
    values = series.reindex(dates) / earlier.iloc[-1] * CAPITAL
    return [{"date": str(date.date()), "equity": float(value), "cash": 0.,
             "market_value": float(value), "gross_exposure_percent": 100.}
            for date, value in values.items()]


def annual_metrics(daily, trades, trials, dispersion):
    previous, rows = CAPITAL, []
    for year in sorted({row["date"][:4] for row in daily}):
        window = [row for row in daily if row["date"].startswith(year)]
        fills = [row for row in trades if row["date"].startswith(year)]
        metrics = _portfolio_metrics(window, fills, previous, trials, dispersion)
        dsr = metrics.pop("dsr")
        rows.append({"year": int(year), **metrics,
                     "average_gross_exposure_percent": float(np.mean([row["gross_exposure_percent"] for row in window])),
                     "dsr_probability": dsr["deflated_sharpe_probability"] if trials > 1 else None,
                     "trials_tested": trials if trials > 1 else None})
        previous = window[-1]["equity"]
    return rows


def tax_sensitivity(trades, basis):
    fills = [row for row in trades if row["action"] in ("BUY", "SELL")]
    if basis != "price_only" or any(security_kind(row["symbol"]) == "non_equity_etf" for row in fills):
        return {"status": "Unavailable: adjusted-unit accounting or non-equity fund/dividend taxation requires actual acquisition/dividend records."}
    lots, gains = {}, {}
    for row in fills:
        symbol, date, quantity = row["symbol"], pd.Timestamp(row["date"]), row["quantity"]
        inventory = lots.setdefault(symbol, [])
        if row["action"] == "BUY":
            inventory.append([date, quantity, row["fill_price"]])
            continue
        fy = date.year if date.month >= 4 else date.year - 1
        bucket = gains.setdefault(fy, {"short": 0., "long": 0.})
        while quantity > 1e-8:
            if not inventory:
                raise ValueError("FIFO tax sensitivity attempted to sell unowned units.")
            bought, held, cost = inventory[0]
            sold = min(quantity, held)
            kind = "long" if date > bought + pd.DateOffset(years=1) else "short"
            bucket[kind] += sold * (row["fill_price"] - cost)
            quantity -= sold
            inventory[0][1] -= sold
            if inventory[0][1] <= 1e-8:
                inventory.pop(0)
    rows = []
    for fy, values in sorted(gains.items()):
        # Same-year loss netting simplified; no carry-forward, fee deductions or surcharge.
        short, long = values["short"], values["long"]
        if short < 0:
            long += short
        # Long-term capital losses cannot offset short-term gains.
        estimate = (max(short, 0.) * .20 + max(long - 125_000., 0.) * .125) * 1.04
        rows.append({"financial_year_start": fy, **values, "illustrative_tax_inr": estimate})
    return {"status": "Current-law illustrative realized-price-gain sensitivity only; not an after-tax NAV simulation.",
            "years": rows, "estimated_tax_inr": sum(row["illustrative_tax_inr"] for row in rows),
            "limitations": "No unrealized terminal tax, fees/tax deduction rules, surcharge, dividend income, loss carry-forward, basic exemption, historic rates or independent household gains."}


def benchmark_target(calendar, start):
    position = calendar.searchsorted(pd.Timestamp(start))
    if position == 0 or position >= len(calendar):
        raise ValueError("Benchmark requires a preceding completed close.")
    return {position: {"signal_date": calendar[position - 1], "weights": {"NIFTYBEES": 1.}}}


def refresh_reports(output=OUTPUT):
    """Derive annual/tax files from saved accounts without rerunning any strategy."""
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    rows, taxes = [], {}
    for identifier in summary["performance"]:
        basis = next(prefix for prefix in ("total_return_proxy", "price_only", "official_price_reference")
                     if identifier.startswith(prefix + "_"))
        period = identifier.rsplit("_", 1)[-1]
        name = identifier[len(basis) + 1:-(len(period) + 1)]
        daily = pd.read_csv(output / f"{identifier}_daily.csv").to_dict("records")
        trade_path = output / f"{identifier}_trades.csv"
        trades = []
        if trade_path.exists():
            frame = pd.read_csv(trade_path)
            for field in ("turnover", "estimated_fee"):
                if field in frame:
                    frame[field] = frame[field].fillna(0)
            trades = frame.to_dict("records")
        benchmark = name.endswith("buy_hold") or basis == "official_price_reference"
        if basis != "official_price_reference":
            taxes[identifier] = tax_sensitivity(trades, basis)
        rows.extend({"basis": basis, "portfolio": name, "period": period, **row}
                    for row in annual_metrics(daily, trades, 1 if benchmark else summary["trials_tested"],
                                              None if benchmark else summary["dsr_dispersion"]))
    write_csv(output / "annual_walk_forward.csv", rows, list(rows[0]))
    summary["capital_gains_sensitivity"] = taxes
    (output / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (output / "capital_gains_sensitivity.json").write_text(
        json.dumps(taxes, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def run():
    started = time.monotonic()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    universe, counts, etf_list, _, official = load_official()
    histories, failures, stock_sources = fetch_many(universe)
    write_csv(OUTPUT / "fetch_failures.csv", failures, ["symbol", "name", "series", "isin", "industry", "error"])
    listings = {row["Symbol"]: pd.to_datetime(row["DateofListing"], format="%d-%b-%y") for row in etf_list}
    etfs, etf_sources = {}, {}
    for symbol in ETFS:
        if symbol not in listings:
            raise ValueError(f"Required ETF absent from official list: {symbol}")
        try:
            etfs[symbol], etf_sources[symbol] = long_etf(symbol, listings[symbol])
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            failures.append({"symbol": symbol, "name": "ETF", "series": "EQ", "isin": "",
                             "industry": "", "error": str(exc)})
            write_csv(OUTPUT / "fetch_failures.csv", failures, ["symbol", "name", "series", "isin", "industry", "error"])
            raise ValueError(f"Required ETF data unavailable: {symbol}; no incomplete comparison claimed.") from exc
        print(f"ETF {symbol}: {len(etfs[symbol])} daily bars from {etfs[symbol].index[0].date()}", flush=True)
    calendar = etfs["NIFTYBEES"].dropna(subset=["Open", "Close"]).index
    stock_calendar = calendar[calendar >= min(frame.index[0] for frame in histories.values())]
    references, reference_sources = official_references()
    etf_panels, clean_starts = {}, {}
    for basis in ("total_return_proxy", "price_only"):
        closes, opens = matrices(etfs, calendar, basis)
        raw, _ = matrices(etfs, calendar, "price_only")
        volume = pd.DataFrame({symbol: frame["Volume"].reindex(calendar)
                               for symbol, frame in etfs.items()}, index=calendar)
        ef = features(closes, raw, volume)
        targets, rows = etf_targets(ef)
        clean_starts[basis] = clean_etf_start(calendar, targets, rows)
        etf_panels[basis] = closes, opens, ef, targets, rows
    common_start = max(START, *clean_starts.values())
    print(f"Data/liquidity-aligned common start: {common_start.date()}; "
          "earlier intermittent/zero-volume cash-ETF history is not a clean dual-momentum test.", flush=True)
    results, stages, etf_stages, audit, latest, raw_results = {}, [], [], [], [], {}
    for basis in ("total_return_proxy", "price_only"):
        stock_closes, stock_opens = matrices(histories, stock_calendar, basis)
        stock_raw, _ = matrices(histories, stock_calendar, "price_only")
        stock_volume = pd.DataFrame({symbol: frame["Volume"].reindex(stock_calendar)
                                     for symbol, frame in histories.items()}, index=stock_calendar)
        f = features(stock_closes, stock_raw, stock_volume)
        for name, core in (("liquid_stock_momentum", False), ("core80_satellite20", True)):
            targets, rows = stock_targets(f, start=common_start, core=core)
            closes, opens = stock_closes.copy(), stock_opens.copy()
            closes["NIFTYBEES"] = etfs["NIFTYBEES"]["AdjustedClose" if basis == "total_return_proxy" else "Close"].reindex(stock_calendar)
            opens["NIFTYBEES"] = etfs["NIFTYBEES"]["AdjustedOpen" if basis == "total_return_proxy" else "Open"].reindex(stock_calendar)
            adv = f["adv20"].copy()
            adv["NIFTYBEES"] = (etfs["NIFTYBEES"]["Close"] * etfs["NIFTYBEES"]["Volume"]).rolling(20).mean().reindex(stock_calendar)
            daily, trades = simulate(closes, opens, targets, adv, common_start)
            raw_results[(basis, name, "common")] = (daily, trades)
            if not core:
                stages.extend({"basis": basis, **row} for row in rows)
                final = max(targets)
                latest.extend({"basis": basis, "signal_date": str(targets[final]["signal_date"].date()),
                               "symbol": symbol, "weight": weight} for symbol, weight in targets[final]["weights"].items())
        for date, symbol in zip(*np.where(f["events"].to_numpy())):
            audit.append({"basis": basis, "date": str(stock_calendar[date].date()),
                          "symbol": f["events"].columns[symbol],
                          "raw_return": float(stock_raw.iloc[date, symbol] / stock_raw.iloc[date - 1, symbol] - 1)})
        etf_closes, etf_opens, ef, targets, rows = etf_panels[basis]
        etf_stages.extend({"basis": basis, **row} for row in rows)
        for period, begin in (("common", common_start), ("long", clean_starts[basis])):
            daily, trades = simulate(etf_closes, etf_opens, targets, ef["adv20"], begin)
            raw_results[(basis, "etf_dual_momentum", period)] = (daily, trades)
            matched = daily[0]["date"]
            bdaily, btrades = simulate(
                etf_closes[["NIFTYBEES"]], etf_opens[["NIFTYBEES"]],
                benchmark_target(calendar, matched), ef["adv20"][["NIFTYBEES"]], matched,
            )
            raw_results[(basis, "NIFTYBEES_buy_hold", period)] = (bdaily, btrades)
    for basis in ("total_return_proxy", "price_only"):
        common_dates = {daily[0]["date"] for (b, _, period), (daily, _) in raw_results.items()
                        if b == basis and period == "common"}
        if len(common_dates) != 1:
            raise ValueError(f"Different common entry dates: {common_dates}; refusing a misleading comparison.")
    sharpes = [_portfolio_metrics(daily, trades, CAPITAL)["sharpe_ratio"] / math.sqrt(252)
               for (basis, name, period), (daily, trades) in raw_results.items()
               if period == "common" and not name.endswith("buy_hold")]
    prior = json.loads((ROOT / "momentum-improvements" / "summary.json").read_text())
    for identifier, metric in prior["performance"].items():
        if identifier.endswith("stock_period") and "buy_hold" not in identifier:
            sharpes.append(metric["sharpe_ratio"] / math.sqrt(252))
    dispersion = float(np.std(sharpes, ddof=1))
    comparison, annual, taxes, reference_failures = [], [], {}, []
    for (basis, name, period), (daily, trades) in raw_results.items():
        benchmark = name.endswith("buy_hold")
        metric = _portfolio_metrics(daily, trades, CAPITAL, 1 if benchmark else TRIALS,
                                    None if benchmark else dispersion)
        metric["average_gross_exposure_percent"] = float(np.mean([row["gross_exposure_percent"] for row in daily]))
        metric["missing_held_close_count"] = sum(row["missing_held_closes"] for row in daily)
        identifier = f"{basis}_{name}_{period}"
        results[identifier] = metric
        write_csv(OUTPUT / f"{identifier}_daily.csv", daily, list(daily[0]))
        write_csv(OUTPUT / f"{identifier}_trades.csv", trades, sorted(set().union(*(row.keys() for row in trades))))
        comparison.append({"basis": basis, "portfolio": name, "period": period,
                           **{key: value for key, value in metric.items() if key != "dsr"},
                           "dsr_probability": metric["dsr"]["deflated_sharpe_probability"] if not benchmark else None,
                           "trials_tested": TRIALS if not benchmark else None})
        annual.extend({"basis": basis, "portfolio": name, "period": period, **row}
                      for row in annual_metrics(daily, trades, 1 if benchmark else TRIALS,
                                                None if benchmark else dispersion))
        taxes[identifier] = tax_sensitivity(trades, basis)
        if name == "NIFTYBEES_buy_hold" and basis == "price_only":
            for reference, series in references.items():
                try:
                    rdaily = price_reference(series, daily)
                except ValueError as exc:
                    reference_failures.append({"reference": reference, "period": period, "error": str(exc)})
                    continue
                rmetric = _portfolio_metrics(rdaily, [], CAPITAL)
                rmetric["average_gross_exposure_percent"] = 100.
                rid = f"official_price_reference_{reference}_{period}"
                results[rid] = rmetric
                comparison.append({"basis": "official_price_reference", "portfolio": reference, "period": period,
                                   **{key: value for key, value in rmetric.items() if key != "dsr"},
                                   "dsr_probability": None, "trials_tested": None})
                write_csv(OUTPUT / f"{rid}_daily.csv", rdaily, list(rdaily[0]))
                annual.extend({"basis": "official_price_reference", "portfolio": reference, "period": period, **row}
                              for row in annual_metrics(rdaily, [], 1, None))
    write_csv(OUTPUT / "comparison.csv", comparison, sorted(set().union(*(row.keys() for row in comparison))))
    write_csv(OUTPUT / "annual_walk_forward.csv", annual, list(annual[0]))
    write_csv(OUTPUT / "monthly_filter_counts.csv", stages, list(stages[0]))
    write_csv(OUTPUT / "etf_monthly_eligibility.csv", etf_stages, list(etf_stages[0]))
    write_csv(OUTPUT / "latest_monthly_targets.csv", latest, ["basis", "signal_date", "symbol", "weight"])
    write_csv(OUTPUT / "unresolved_jumps.csv", audit, ["basis", "date", "symbol", "raw_return"])
    write_csv(OUTPUT / "reference_failures.csv", reference_failures, ["reference", "period", "error"])
    summary = {
        "generated_at_ist": datetime.now(IST).isoformat(), "frozen_cutoff": str(END.date()),
        "trials_tested": TRIALS,
        "trial_ledger": [{"name": name, "count": count, "evidence": evidence} for name, count, evidence in PRIOR_TRIALS]
                       + [{"name": "New Indian designs on two bases", "count": 6}],
        "trial_count_limit": "Documented specification lower bound; correlated instrument/window repetitions not separate designs; unrecorded searches unknowable.",
        "dsr_dispersion": dispersion,
        "dsr_limit": "Empirical dispersion of available 6 Indian + 8 US comparable daily Sharpes; total search count74. Older trial daily returns unavailable; mixed samples, correlation and serial dependence make DSR approximate.",
        "universe_counts": counts, "stock_histories": len(histories), "stock_failures": len([row for row in failures if row["name"] != "ETF"]),
        "etf_histories": len(etfs), "stock_sources": stock_sources, "etf_sources": etf_sources,
        "common_start": str(common_start.date()),
        "etf_long_clean_start": {basis: str(date.date()) for basis, date in clean_starts.items()},
        "etf_cash_ineligible_months": {basis: sum(not row["cash_eligible"] for row in panel[4])
                                      for basis, panel in etf_panels.items()},
        "official_sources": official, "reference_sources": reference_sources, "reference_failures": reference_failures,
        "performance": results, "capital_gains_sensitivity": taxes,
        "limitations": [
            "Current NSE listings omit delisted stocks: survivorship bias; no verified historical top-market-cap universe.",
            "Historical traded value is split-adjusted close*volume proxy, not exact official turnover; current scan uses actual official turnover.",
            "Absolute historical price threshold uses present split-adjusted share basis; corporate actions/revisions not independently certified.",
            "Dividend-adjusted opens/closes are total-return proxies, not executable-price or LiquidBeES dividend-unit ledgers.",
            "Yahoo cash-ETF volume is zero/intermittent for many earlier months; longest contiguous eligible tail through cutoff, not the nominal 2009 price history, defines ETF test start.",
            "Current statutory/DP/broker rates throughout are cost sensitivity, not reconstructed historical tariffs.",
            "Fractional theoretical units, estimated slippage; no real orders, bid/ask depth, circuits or guaranteed next-open liquidity.",
            "No verified free official TRI downloaded; NIFTYBEES proxy and explicitly price-only official index references.",
            "Annual chronological windows are descriptive, already-inspected research, not untouched independent walk-forward holdouts.",
            "No reliable edge claimed; unchanged Nifty forward ledger; no broker, secrets, ML, commit or push.",
        ], "runtime_seconds": round(time.monotonic() - started, 2),
    }
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (OUTPUT / "capital_gains_sensitivity.json").write_text(
        json.dumps(taxes, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    for row in comparison:
        print(f"{row['basis']} {row['portfolio']} {row['period']}: return {row['cumulative_return_percent']:.2f}%, "
              f"CAGR {row['cagr_percent']:.2f}%, Sharpe {row['sharpe_ratio']:.3f}, DD {row['max_drawdown_percent']:.2f}%, "
              f"cost INR{row['estimated_transaction_costs']:.0f}", flush=True)
    print(f"Runtime {summary['runtime_seconds']} seconds; {TRIALS} documented trials.", flush=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-only", action="store_true",
                        help="Refresh annual and capital-gains files from saved accounts; no strategy/data run.")
    args = parser.parse_args()
    if args.reports_only:
        refresh_reports()
    else:
        run()
