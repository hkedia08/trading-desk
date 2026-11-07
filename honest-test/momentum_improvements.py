"""Fixed, paper-only improvement experiments; no live account changes."""

import argparse
import csv
import gzip
import hashlib
import json
import math
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from audit_momentum_data import adjust_verified_splits
from momentum_portfolio import (
    OUTPUT as PRIOR_OUTPUT,
    _execute_weights,
    _portfolio_metrics,
    _write_csv,
    load_market_data,
    monthly_signal_dates,
)
from paper_signals import completed_session_prices
from us_market_scan import CACHE_ROOT, EXCHANGE_TZ, US_CLOSE


OUTPUT = Path(__file__).resolve().parent / "momentum-improvements"
DATA_CACHE = CACHE_ROOT / "improvement-adjusted"
END_DATE = pd.Timestamp("2026-11-05")
STOCK_START = pd.Timestamp("2022-12-01")
TRIALS = 11
ETF_SYMBOLS = [
    "SPY", "RSP", "QQQ", "IWM", "XLB", "XLC", "XLE", "XLF", "XLI",
    "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY", "IEF", "TLT", "BIL",
]
ETF_RISK = [symbol for symbol in ETF_SYMBOLS if symbol not in ("RSP", "BIL")]
ETF_LATE_INCEPTION = {
    "BIL": pd.Timestamp("2007-05-30"),
    "XLRE": pd.Timestamp("2015-10-07"),
    "XLC": pd.Timestamp("2018-06-18"),
}


def fetch_history(symbol, range_name):
    """Resumable, bounded four-worker free downloads with explicit failures."""
    path = DATA_CACHE / f"{symbol.replace('.', '-')}_{range_name}.json.gz"
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file), None
    if range_name == "daily_long":
        return fetch_long_daily(symbol, path)
    error = None
    for attempt in range(4):
        try:
            query = f"range={range_name}"
            if range_name.startswith("segment_"):
                _, start, end = range_name.split("_")
                query = (
                    f"period1={int(pd.Timestamp(start, tz='UTC').timestamp())}"
                    f"&period2={int(pd.Timestamp(end, tz='UTC').timestamp())}"
                )
            url = (
                "https://query1.finance.yahoo.com/v8/finance/chart/"
                f"{urllib.parse.quote(symbol.replace('.', '-'), safe='')}"
                f"?{query}&interval=1d&events=div%2Csplits"
            )
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=25) as response:
                response_payload = json.load(response)
            result = response_payload["chart"]["result"][0]
            envelope = {"symbol": symbol, "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
                        "source_url": url, "result": result}
            # Validate before caching success.
            decode_history(envelope)
            DATA_CACHE.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            with gzip.open(temporary, "wt", encoding="utf-8") as file:
                json.dump(envelope, file)
            temporary.replace(path)
            return envelope, None
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            time.sleep(2 ** attempt)
    return None, error


def fetch_long_daily(symbol, path):
    """Yahoo range=max silently downsampled; use validated <=5-year daily segments."""
    first = max(pd.Timestamp("2006-01-01"), ETF_LATE_INCEPTION.get(symbol, pd.Timestamp("2006-01-01")))
    boundaries = sorted(set([
        first, *[pd.Timestamp(f"{year}-01-01") for year in (2011, 2016, 2021, 2026)
                 if pd.Timestamp(f"{year}-01-01") > first],
        END_DATE + pd.Timedelta(days=1),
    ]))
    envelopes = []
    for start, end in zip(boundaries, boundaries[1:]):
        envelope, error = fetch_history(symbol, f"segment_{start.date()}_{end.date()}")
        if error:
            return None, f"Daily segment {start.date()}–{end.date()}: {error}"
        envelopes.append(envelope)
    timestamps, quotes, adjusted, events = [], {"open": [], "close": [], "volume": []}, [], {}
    for envelope in envelopes:
        result = envelope["result"]
        timestamps.extend(result["timestamp"])
        for key in quotes:
            quotes[key].extend(result["indicators"]["quote"][0][key])
        adjusted.extend(result["indicators"]["adjclose"][0]["adjclose"])
        for event_type, items in result.get("events", {}).items():
            events.setdefault(event_type, {}).update(items)
    envelope = {
        "symbol": symbol,
        "fetched_at_utc": max(item["fetched_at_utc"] for item in envelopes),
        "source_url": [item["source_url"] for item in envelopes],
        "result": {
            "meta": {"dataGranularity": "1d"}, "timestamp": timestamps,
            "indicators": {"quote": [quotes], "adjclose": [{"adjclose": adjusted}]},
            "events": events,
        },
    }
    decode_history(envelope)
    DATA_CACHE.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as file:
        json.dump(envelope, file)
    temporary.replace(path)
    return envelope, None


def decode_history(envelope):
    result = envelope["result"]
    granularity = result.get("meta", {}).get("dataGranularity")
    if granularity is not None and granularity != "1d":
        raise ValueError(f"Provider returned {granularity}, not daily prices for {envelope['symbol']}.")
    quote = result["indicators"]["quote"][0]
    adjusted = result["indicators"].get("adjclose", [{}])[0].get("adjclose")
    if not adjusted:
        raise ValueError(f"No adjusted close for {envelope['symbol']}; cannot fabricate total returns.")
    dates = (
        pd.to_datetime(result["timestamp"], unit="s", utc=True)
        .tz_convert(EXCHANGE_TZ).normalize().tz_localize(None)
    )
    if len(dates) > 2 and pd.Series(dates).diff().dt.days.median() > 4:
        raise ValueError(f"Non-daily calendar for {envelope['symbol']}.")
    frame = pd.DataFrame(
        {"Open": quote["open"], "Close": quote["close"], "Volume": quote["volume"],
         "AdjustedClose": adjusted}, index=dates
    ).sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    frame = completed_session_prices(
        frame, EXCHANGE_TZ, US_CLOSE, datetime.fromisoformat(envelope["fetched_at_utc"])
    ).loc[:END_DATE]
    if frame.empty:
        raise ValueError(f"No completed history for {envelope['symbol']}.")
    if (frame[["Open", "Close", "AdjustedClose"]].dropna() <= 0).any().any():
        raise ValueError(f"Nonpositive price for {envelope['symbol']}.")
    corrected, corrections = adjust_verified_splits(
        frame[["Open", "Close", "Volume"]],
        result.get("events", {}).get("splits", {}),
    )
    # Correct only the same proven split discontinuities in adjclose, if present.
    adjusted_close = frame["AdjustedClose"].copy()
    for correction in corrections:
        date = pd.Timestamp(correction["date"])
        position = frame.index.get_loc(date)
        expected = correction["price_factor"]
        ratio = adjusted_close.iloc[position] / adjusted_close.iloc[position - 1]
        if 0.7 <= ratio / expected <= 1.3:
            adjusted_close.loc[adjusted_close.index < date] *= expected
    factor = adjusted_close / corrected["Close"]
    frame = corrected.assign(
        AdjustedClose=adjusted_close, AdjustedOpen=corrected["Open"] * factor
    )
    return frame, corrections


def fetch_many(symbols, range_name):
    histories, failures, metadata = {}, [], {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for count, (symbol, (envelope, error)) in enumerate(
            zip(symbols, pool.map(lambda symbol: fetch_history(symbol, range_name), symbols)), start=1
        ):
            if error:
                failures.append({"symbol": symbol, "error": error})
            else:
                frame, corrections = decode_history(envelope)
                histories[symbol] = frame
                metadata[symbol] = {
                    "first_date": str(frame.index[0].date()), "last_date": str(frame.index[-1].date()),
                    "bars": len(frame), "fetched_at_utc": envelope["fetched_at_utc"],
                    "source_url": envelope["source_url"], "split_corrections": corrections,
                    "frame_sha256": hashlib.sha256(frame.to_csv().encode()).hexdigest(),
                }
            if count % 100 == 0 or count == len(symbols):
                print(f"{range_name} adjusted histories {count:,}/{len(symbols):,}; failures {len(failures)}", flush=True)
    return histories, failures, metadata


def unresolved_flags(calendar, symbols, path=None):
    """Known unresolved audit events, dated; no permanent future-derived blacklist."""
    path = path or PRIOR_OUTPUT / "unresolved_price_jumps.csv"
    flags = pd.DataFrame(False, index=calendar, columns=symbols)
    if not path.exists():
        raise ValueError("Run audit_momentum_data.py first; missing unresolved-jump audit.")
    with path.open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            date = pd.Timestamp(row["date"])
            if row["symbol"] in flags.columns and date in flags.index:
                flags.at[date, row["symbol"]] = True
    return flags


def stock_features(closes, raw_closes, volumes, flags):
    if not (closes.index.equals(raw_closes.index) and closes.columns.equals(raw_closes.columns)
            and closes.index.equals(volumes.index) and closes.columns.equals(volumes.columns)
            and closes.index.equals(flags.index) and closes.columns.equals(flags.columns)):
        raise ValueError("Stock data axes must match.")
    returns = closes.pct_change(fill_method=None)
    # Include refreshed source jumps, never rely solely on an older audit.
    raw_returns = raw_closes.pct_change(fill_method=None)
    jumps = flags | raw_returns.gt(0.5) | raw_returns.lt(-0.6)
    return {
        "close": raw_closes,
        "momentum": closes.shift(21) / closes.shift(252) - 1,
        "vol63": returns.rolling(63, min_periods=63).std() * math.sqrt(252),
        "adv63": (raw_closes * volumes).rolling(63, min_periods=63).mean(),
        "adv20": (raw_closes * volumes).rolling(20, min_periods=20).mean(),
        "complete253": closes.notna().rolling(253, min_periods=253).sum().eq(253),
        "jump253": jumps.astype(float).rolling(253, min_periods=253).sum().gt(0),
        "flags": jumps,
    }


def liquid_rank(features, date):
    price = features["close"].loc[date]
    adv = features["adv63"].loc[date]
    candidates = adv.loc[price.ge(10) & adv.notna()].sort_values(ascending=False, kind="stable").head(500)
    complete = features["complete253"].loc[date]
    vol = features["vol63"].loc[date]
    jump = features["jump253"].loc[date]
    momentum = features["momentum"].loc[date]
    valid = complete & vol.le(0.8) & vol.gt(0) & ~jump & momentum.notna()
    eligible = [symbol for symbol in candidates.index if valid.get(symbol, False)]
    ranking = momentum.loc[eligible].sort_values(ascending=False, kind="stable")
    counts = {
        "date": str(pd.Timestamp(date).date()), "price_10_and_adv63": int((price.ge(10) & adv.notna()).sum()),
        "top_liquidity_universe": len(candidates), "complete_lookback": int(complete.reindex(candidates.index).sum()),
        "volatility_pass": int((complete & vol.le(.8) & vol.gt(0)).reindex(candidates.index).sum()),
        "data_quality_pass": len(eligible),
    }
    return ranking, counts


def buffered_holdings(ranking, previous, count=50, buffer_rank=100):
    """Retain eligible incumbents within top 100, fill vacancies from best ranks."""
    ranked = list(ranking.index)
    allowed = set(ranked[:buffer_rank])
    retained = [symbol for symbol in previous if symbol in allowed][:count]
    for symbol in ranked:
        if len(retained) >= count:
            break
        if symbol not in retained:
            retained.append(symbol)
        if len(retained) >= count:
            break
    return retained


def stock_targets(features, calendar, overlay=False, core=False, spy_close=None):
    positions = [position for position in monthly_signal_dates(calendar) if position + 1 < len(calendar)]
    previous, targets, stages = [], {}, []
    spy_sma = spy_close.rolling(200, min_periods=200).mean() if spy_close is not None else None
    for position in positions:
        date = calendar[position]
        if calendar[position + 1] < STOCK_START:
            continue
        ranking, counts = liquid_rank(features, date)
        previous = buffered_holdings(ranking, previous)
        counts["holdings"] = len(previous)
        stages.append(counts)
        if not previous:
            continue
        scale = .5 if overlay and not (spy_close.loc[date] > spy_sma.loc[date]) else 1.
        weights = {symbol: .02 * scale for symbol in previous}
        if core:
            weights = {symbol: weight * .2 for symbol, weight in weights.items()}
            weights["SPY"] = .8
        targets[position + 1] = {"signal_date": date, "weights": weights}
    return targets, stages


def dual_weights(momentum, defensive="BIL"):
    if defensive not in momentum or not np.isfinite(momentum[defensive]):
        raise ValueError("Defensive ETF must have valid prior momentum.")
    ranked = momentum.drop(labels=[defensive], errors="ignore").dropna().sort_values(ascending=False, kind="stable")
    winners = ranked.loc[ranked > momentum[defensive]].head(3).index
    weights = {symbol: 1 / 3 for symbol in winners}
    if len(winners) < 3:
        weights[defensive] = (3 - len(winners)) / 3
    return weights


def etf_targets(closes):
    momentum = closes.shift(21) / closes.shift(252) - 1
    complete = closes.notna().rolling(253, min_periods=253).sum().eq(253)
    targets = {}
    for position in monthly_signal_dates(closes.index):
        if position + 1 >= len(closes):
            continue
        date = closes.index[position]
        values = momentum.loc[date].where(complete.loc[date])
        if pd.isna(values["BIL"]):
            continue
        targets[position + 1] = {
            "signal_date": date,
            "weights": dual_weights(values.loc[[*ETF_RISK, "BIL"]]),
        }
    return targets


def simulate(closes, opens, targets, costs, start, starting_cash=100_000.):
    """All weights formed at close, shares filled next open, no leverage."""
    calendar = closes.index
    first = next((position for position in sorted(targets)
                  if calendar[position] >= pd.Timestamp(start)), None)
    if first is None:
        raise ValueError(f"No executable target at/after {start}.")
    cash, units, prior_marks = starting_cash, {}, {}
    high_watermark, previous_equity = starting_cash, starting_cash
    daily, trades = [], []
    for position in range(first, len(calendar)):
        date = calendar[position]
        fee, turnover = 0., 0.
        if position in targets:
            target = targets[position]
            cost_row = costs.iloc[position - 1].to_dict()
            for symbol in set(units) | set(target["weights"]):
                if pd.isna(opens.at[date, symbol]):
                    trades.append({
                        "date": str(date.date()), "signal_date": str(target["signal_date"].date()),
                        "symbol": symbol, "action": "MISSING_OPEN_NO_FILL",
                        "note": "Retain existing units or leave unavailable new allocation in cash.",
                    })
            cash, units, fee, turnover, fills = _execute_weights(
                cash, units, target["weights"], opens.loc[date].to_dict(), prior_marks, cost_row
            )
            trades.extend({
                "date": str(date.date()), "signal_date": str(target["signal_date"].date()), **fill
            } for fill in fills)
            trades.append({
                "date": str(date.date()), "signal_date": str(target["signal_date"].date()),
                "symbol": "", "action": "REBALANCE", "fee": fee, "turnover": turnover,
            })
        market_value, stale = 0., 0
        for symbol, quantity in units.items():
            price = closes.at[date, symbol]
            if pd.isna(price):
                price = prior_marks.get(symbol, np.nan)
                stale += 1
            if not np.isfinite(price):
                raise ValueError(f"Missing valuation for {symbol} at {date.date()}.")
            prior_marks[symbol] = float(price)
            market_value += quantity * price
        equity = cash + market_value
        if cash < -1e-6 or equity <= 0:
            raise ValueError(f"Cash/equity invariant failed at {date.date()}: cash={cash}, equity={equity}.")
        high_watermark = max(high_watermark, equity)
        daily.append({
            "date": str(date.date()), "equity": equity, "cash": cash,
            "market_value": market_value, "gross_exposure_percent": market_value / equity * 100,
            "daily_return": equity / previous_equity - 1, "drawdown_percent": (equity / high_watermark - 1) * 100,
            "fee": fee, "turnover": turnover, "holding_count": len(units),
            "missing_held_closes": stale,
        })
        previous_equity = equity
    return daily, trades


def matrices(histories, calendar, basis):
    close_key, open_key = ("AdjustedClose", "AdjustedOpen") if basis == "total_return_proxy" else ("Close", "Open")
    closes = pd.DataFrame({symbol: frame[close_key].reindex(calendar) for symbol, frame in histories.items()}, index=calendar)
    opens = pd.DataFrame({symbol: frame[open_key].reindex(calendar) for symbol, frame in histories.items()}, index=calendar)
    return closes, opens


def cost_matrix(adv):
    return pd.DataFrame(
        np.select([adv.ge(100_000_000), adv.ge(25_000_000), adv.ge(5_000_000)],
                  [.0005, .001, .0025], default=.005),
        index=adv.index, columns=adv.columns,
    )


def benchmark_targets(calendar, symbol, start):
    position = calendar.searchsorted(pd.Timestamp(start))
    if position == 0:
        raise ValueError("Benchmark requires a prior close before first execution.")
    return {position: {"signal_date": calendar[position - 1], "weights": {symbol: 1.}}}


def detailed_annual_rows(daily, trades, trials, sharpe_dispersion):
    prior_equity, rows = 100_000., []
    years = sorted({int(row["date"][:4]) for row in daily})
    for year in years:
        window = [row for row in daily if int(row["date"][:4]) == year]
        fills = [row for row in trades if int(row["date"][:4]) == year]
        metrics = _portfolio_metrics(window, fills, prior_equity, trials, sharpe_dispersion)
        dsr = metrics.pop("dsr")
        rows.append({
            "year": year, "return_percent": metrics["cumulative_return_percent"],
            "max_drawdown_percent": metrics["max_drawdown_percent"],
            "sharpe_ratio": metrics["sharpe_ratio"], "sessions": metrics["sessions"],
            "average_gross_exposure_percent": float(np.mean([row["gross_exposure_percent"] for row in window])),
            "estimated_transaction_costs": metrics["estimated_transaction_costs"],
            "average_annual_one_way_turnover": metrics["average_annual_one_way_turnover"],
            "dsr_probability": dsr["deflated_sharpe_probability"] if dsr and trials > 1 else None,
            "trials_tested": trials if trials > 1 else None,
        })
        prior_equity = window[-1]["equity"]
    return rows


def refresh_annual_report(output=OUTPUT):
    """Rebuild descriptive annual metrics from saved simulations, not new trials."""
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    annual = []
    for identifier in summary["performance"]:
        basis = "total_return_proxy" if identifier.startswith("total_return_proxy_") else "price_only"
        period = "stock_period" if identifier.endswith("_stock_period") else "etf_long"
        name = identifier[len(basis) + 1:-(len(period) + 1)]
        daily = pd.read_csv(output / f"{identifier}_daily.csv").to_dict("records")
        trade_frame = pd.read_csv(output / f"{identifier}_trades.csv")
        for field in ("turnover", "estimated_fee"):
            if field in trade_frame:
                trade_frame[field] = trade_frame[field].fillna(0)
        trades = trade_frame.to_dict("records")
        benchmark = name.endswith("buy_hold")
        annual.extend(
            {"basis": basis, "portfolio": name, "period": period, **row}
            for row in detailed_annual_rows(
                daily, trades, 1 if benchmark else summary["trials_tested"],
                None if benchmark else summary["daily_sharpe_dispersion"],
            )
        )
    _write_csv(output / "annual_walk_forward.csv", annual, list(annual[0]))


def run():
    started = time.monotonic()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    prior, _, _, missing, scan_path, symbols = load_market_data()
    raw_closes, volumes = prior["closes"], prior["volumes"]
    calendar = raw_closes.index
    flags = unresolved_flags(calendar, list(raw_closes.columns))
    preliminary = stock_features(raw_closes, raw_closes, volumes, flags)
    monthly = [position for position in monthly_signal_dates(calendar) if calendar[position] >= STOCK_START - pd.Timedelta(days=40)]
    universe_union = set()
    for position in monthly:
        date = calendar[position]
        adv = preliminary["adv63"].loc[date]
        universe_union.update(
            adv.loc[raw_closes.loc[date].ge(10) & adv.notna()].sort_values(ascending=False, kind="stable").head(500).index
        )
    print(f"Historical union of top-500 liquidity candidates: {len(universe_union):,}", flush=True)
    etfs, etf_failures, etf_metadata = fetch_many(ETF_SYMBOLS, "daily_long")
    _write_csv(OUTPUT / "fetch_failures.csv", etf_failures, ["symbol", "error"])
    if etf_failures:
        raise ValueError("Required ETF fetches failed; see fetch_failures.csv. No incomplete comparison produced.")
    etf_quality = {
        symbol: int((frame["AdjustedClose"].pct_change(fill_method=None).gt(.5)
                     | frame["AdjustedClose"].pct_change(fill_method=None).lt(-.6)).sum())
        for symbol, frame in etfs.items()
    }
    if any(etf_quality.values()):
        (OUTPUT / "etf_quality_failure.json").write_text(json.dumps(etf_quality, indent=2), encoding="utf-8")
        raise ValueError("Extreme ETF adjusted-return jumps need review; no clean-ETF result claimed.")
    stocks, stock_failures, stock_metadata = fetch_many(sorted(universe_union), "5y")
    failures = [*etf_failures, *stock_failures]
    _write_csv(OUTPUT / "fetch_failures.csv", failures, ["symbol", "error"])
    # A failed top-500 symbol is not replaced by candidate #501; report a smaller available universe.
    available = sorted(stocks)
    stock_raw = pd.DataFrame({symbol: stocks[symbol]["Close"].reindex(calendar) for symbol in available}, index=calendar)
    # Keep frozen liquidity-universe membership, but fetch verified adjclose and refreshed data for return calculations.
    refreshed_returns = stock_raw.pct_change(fill_method=None)
    frozen_flags = (
        flags.reindex(columns=available)
        | refreshed_returns.gt(.5) | refreshed_returns.lt(-.6)
    )
    etf_calendar = etfs["SPY"].index
    earliest = max(etfs[symbol].index[0] for symbol in ("SPY", "RSP", "BIL"))
    long_start = earliest + pd.Timedelta(days=365)
    results, raw_results, counts, latest_holdings = {}, {}, [], []
    diagnostics = {"stock_failures": len(stock_failures), "stock_universe_union": len(universe_union),
                   "loaded_original_symbols": len(symbols), "original_short_histories": len(missing),
                   "original_frozen_end": str(calendar[-1].date()), "scan_source": str(scan_path)}
    for basis in ("total_return_proxy", "price_only"):
        stock_close, stock_open = matrices(stocks, calendar, basis)
        sf = stock_features(stock_close, raw_closes.reindex(columns=available), volumes.reindex(columns=available), frozen_flags)
        # The top 500 were established from ALL frozen candidates before exclusion.
        # Reinsert excluded/failed names as missing returns, retaining original liquidity ranks.
        expanded = {
            "close": raw_closes,
            "adv63": preliminary["adv63"],
            "adv20": preliminary["adv20"],
            **{key: sf[key].reindex(columns=raw_closes.columns) for key in ("momentum", "vol63", "complete253", "jump253")},
        }
        expanded["complete253"] = expanded["complete253"].fillna(False).astype(bool)
        expanded["jump253"] = expanded["jump253"].fillna(True).astype(bool)
        etf_close, etf_open = matrices(etfs, etf_calendar, basis)
        stock_close["SPY"] = etf_close["SPY"].reindex(calendar)
        stock_open["SPY"] = etf_open["SPY"].reindex(calendar)
        stock_costs = cost_matrix(preliminary["adv20"].reindex(columns=available))
        stock_costs["SPY"] = .0005
        for name, overlay, core in (
            ("liquid_stock_momentum", False, False),
            ("liquid_stock_spy_regime", True, False),
            ("core80_satellite20", False, True),
        ):
            targets, stage_rows = stock_targets(
                expanded, calendar, overlay, core, etf_close["SPY"].reindex(calendar)
            )
            daily, trades = simulate(stock_close, stock_open, targets, stock_costs, STOCK_START)
            raw_results[(basis, name, "stock_period")] = (daily, trades)
            if name == "liquid_stock_momentum":
                counts.extend({"basis": basis, **row} for row in stage_rows)
                final = max(targets)
                latest_holdings.extend(
                    {"basis": basis, "signal_date": str(targets[final]["signal_date"].date()),
                     "symbol": symbol, "target_weight": weight}
                    for symbol, weight in targets[final]["weights"].items()
                )
        targets = etf_targets(etf_close)
        etf_costs = pd.DataFrame(.0005, index=etf_calendar, columns=etf_close.columns)
        # A common executable start for all ETFs/benchmarks; expanding ETF availability after inception.
        long_first = next((position for position in sorted(targets)
                           if etf_calendar[position] >= long_start), None)
        if long_first is None:
            raise ValueError("No ETF target after daily defensive-asset warmup; inspect ETF data coverage.")
        for period, start in (("stock_period", STOCK_START), ("etf_long", etf_calendar[long_first])):
            daily, trades = simulate(etf_close, etf_open, targets, etf_costs, start)
            raw_results[(basis, "etf_dual_momentum", period)] = (daily, trades)
            matched_start = daily[0]["date"]
            for symbol in ("SPY", "RSP"):
                daily_bench, trades_bench = simulate(
                    etf_close[[symbol]], etf_open[[symbol]],
                    benchmark_targets(etf_calendar, symbol, matched_start),
                    etf_costs[[symbol]], matched_start,
                )
                raw_results[(basis, f"{symbol}_buy_hold", period)] = (daily_bench, trades_bench)
        stock_start_actual = raw_results[(basis, "liquid_stock_momentum", "stock_period")][0][0]["date"]
        if stock_start_actual != raw_results[(basis, "SPY_buy_hold", "stock_period")][0][0]["date"]:
            raise ValueError("Stock and ETF comparison entry dates differ; no misleading combined report.")
    # Count price-basis sensitivity runs conservatively, but do not count repeated windows as new designs.
    trial_sharpes = []
    for (basis, name, period), (daily, trades) in raw_results.items():
        if not name.endswith("buy_hold") and period == "stock_period":
            trial_sharpes.append(_portfolio_metrics(daily, trades, 100_000)["sharpe_ratio"] / math.sqrt(252))
    for file, key in (
        (PRIOR_OUTPUT / "summary.json", "12-1 momentum top decile, inverse volatility"),
        (PRIOR_OUTPUT / "summary.json", "Same momentum, no drawdown breaker"),
        (PRIOR_OUTPUT / "legacy_permanent_lock_summary.json", "12-1 momentum top decile, inverse volatility"),
    ):
        if not file.exists():
            raise ValueError(f"Missing prior trial record: {file}")
        previous = json.loads(file.read_text(encoding="utf-8"))
        trial_sharpes.append(previous["performance"][key]["sharpe_ratio"] / math.sqrt(252))
    assert len(trial_sharpes) == TRIALS
    sharpe_dispersion = float(np.std(trial_sharpes, ddof=1))
    annual_rows, summary_rows = [], []
    for (basis, name, period), (daily, trades) in raw_results.items():
        benchmark = name.endswith("buy_hold")
        metrics = _portfolio_metrics(daily, trades, 100_000, 1 if benchmark else TRIALS,
                                     None if benchmark else sharpe_dispersion)
        metrics["average_gross_exposure_percent"] = float(np.mean([row["gross_exposure_percent"] for row in daily]))
        metrics["missing_held_close_count"] = int(sum(row["missing_held_closes"] for row in daily))
        identifier = f"{basis}_{name}_{period}"
        results[identifier] = metrics
        _write_csv(OUTPUT / f"{identifier}_daily.csv", daily, list(daily[0]))
        _write_csv(OUTPUT / f"{identifier}_trades.csv", trades,
                   sorted(set().union(*(row.keys() for row in trades))))
        annual_rows.extend(
            {"basis": basis, "portfolio": name, "period": period, **row}
            for row in detailed_annual_rows(
                daily, trades, 1 if benchmark else TRIALS,
                None if benchmark else sharpe_dispersion,
            )
        )
        summary_rows.append({
            "basis": basis, "portfolio": name, "period": period,
            **{key: value for key, value in metrics.items() if key != "dsr"},
            "dsr_probability": metrics["dsr"]["deflated_sharpe_probability"] if metrics["dsr"] and not benchmark else None,
            "trials_tested": TRIALS if not benchmark else None,
        })
    _write_csv(OUTPUT / "comparison.csv", summary_rows, list(summary_rows[0]))
    _write_csv(OUTPUT / "annual_walk_forward.csv", annual_rows, list(annual_rows[0]))
    _write_csv(OUTPUT / "monthly_filter_counts.csv", counts, list(counts[0]))
    _write_csv(OUTPUT / "latest_monthly_targets.csv", latest_holdings, list(latest_holdings[0]))
    diagnostics["etf_jumps"] = etf_quality
    diagnostics["new_stock_raw_jump_events"] = int(
        (stock_raw.pct_change(fill_method=None).gt(.5) | stock_raw.pct_change(fill_method=None).lt(-.6)).sum().sum()
    )
    diagnostics["frozen_vs_refreshed_price_revisions"] = int(
        (stock_raw / raw_closes.reindex(columns=available) - 1).abs().gt(.01).sum().sum()
    )
    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "specification": "README improvement specification fixed before evaluation; no tuning.",
        "trials_tested": TRIALS,
        "trial_count_note": "3 previous strategies + four new designs on two price bases = 11 conservative counted trials. Additional long/short windows are not new tuned specifications.",
        "dsr_note": "Empirical daily-Sharpe dispersion across 11 correlated inspected runs; legacy data/accounting flaws, different samples and serial correlation limit the approximation. Benchmarks not search trials.",
        "daily_sharpe_dispersion": sharpe_dispersion,
        "diagnosis_verified": {
            "prior_recoverable_average_exposure_percent": 61.189665659105785,
            "prior_no_stop_average_exposure_percent": 78.74714883028302,
            "prior_no_stop_turnover_annual": 8.598545272045953,
            "AMTD_prior_momentum": 36.009342554115726,
            "AMTD_prior_volatility": 1.5298973809040266,
        },
        "diagnostics": diagnostics, "performance": results,
        "etf_sources": etf_metadata, "stock_sources": stock_metadata,
        "limitations": [
            "The top-500 dollar-volume rule is a liquidity proxy, not a market-cap data set.",
            "Stocks are selected from current listings; delisted historical stocks are absent. Absolute price filters use present split-adjusted share basis.",
            "Adjusted open=quote open*(adjclose/quote close) is a dividend-reinvestment return proxy, not actual executable dollar prices or audited dividend-cash accounting.",
            "Data-quality flags remove dated known extreme jumps within lookback; they do not independently certify all retained data.",
            "ETF universe expands only after actual inception plus warmup; XLC/XLRE did not exist in early years. Long and short samples must not be ranked directly against each other.",
            "Historical windows already examined; multiple testing, survivor bias, source revisions and estimated costs prevent a claim of a reliable edge.",
            "No broker, real orders, secrets, ML, or live paper-strategy change.",
        ],
        "runtime_seconds": round(time.monotonic() - started, 2),
    }
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print("\nCOMPARISON (paper-only; adjusted proxy vs price-only separately)")
    for row in summary_rows:
        print(f"{row['basis']} {row['portfolio']} {row['period']}: "
              f"{row['cumulative_return_percent']:.2f}% return, CAGR {row['cagr_percent']:.2f}%, "
              f"Sharpe {row['sharpe_ratio']:.3f}, DD {row['max_drawdown_percent']:.2f}%, "
              f"exposure {row['average_gross_exposure_percent']:.1f}%, "
              f"turnover {row['average_annual_one_way_turnover']:.2f}x, "
              f"costs ${row['estimated_transaction_costs']:.2f}, DSR {row['dsr_probability']}")
    print(f"Runtime {summary['runtime_seconds']}s; outputs {OUTPUT}")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--annual-report-only", action="store_true",
                        help="Rebuild annual metrics from saved daily/trade CSVs without rerunning strategies.")
    args = parser.parse_args()
    if args.annual_report_only:
        refresh_annual_report()
    else:
        run()
