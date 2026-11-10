"""Survivorship-bias quantification for the frozen momentum designs (new research trials only).

Re-runs, unchanged, the two stock-momentum rules whose historical results used current-listing universes:

* India: buffered top-30 12-1 momentum among the 200 most liquid >= INR 50 stocks (``india_momentum``),
  on official NSE bhavcopy archives (legacy + UDiFF) for **every security that traded on each date**,
  including companies that later delisted, renamed (NSE ``symbolchange.csv`` merged) or were suspended.
  Splits/bonuses/dividends come from BSE corporate actions and are applied only when the ex-date price
  confirms them. Control: the same data restricted to names still trading at the end (what a
  current-listings universe sees).
* U.S.: buffered top-50 12-1 momentum among the most liquid >= USD 10 stocks (``momentum_improvements``)
  restricted to point-in-time S&P 500 members (fja05680/sp500; ticker renames inferred from "Date added"),
  versus today's S&P 500 members back-tested over the same window (the classic survivorship-biased setup).
  Yahoo has no history for most acquired/delisted members, so the PIT run can only hold members with
  data; the missing share is reported as residual bias. With an optional Tiingo key (``python -m
  trading_system secrets set tiingo``) those members are filled from Tiingo's delisted-ticker EOD history
  (cached, capped at ``TIINGO_CAP`` new requests per run; rerun to continue) and the fill is reported.

Both universes of a market use the same prices, costs, calendar and rule; the difference isolates the
universe-selection (survivorship/look-ahead) effect. Four new designs are counted as research trials in
the deflated Sharpe ratio on top of the 74 documented earlier. Frozen forward ledgers and production
strategies are not touched. Paper research only; nothing here is investment advice.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))  # the trading_system package of this checkout

from india_momentum import CAPITAL as IN_CAPITAL  # noqa: E402
from india_momentum import START, features, stock_rank  # noqa: E402
from india_momentum import TRIALS as PRIOR_TRIALS  # noqa: E402
from india_momentum import simulate as simulate_in  # noqa: E402
from momentum_improvements import (  # noqa: E402
    buffered_holdings,
    cost_matrix,
    fetch_many,
    liquid_rank,
    matrices,
    stock_features,
)
from momentum_improvements import simulate as simulate_us  # noqa: E402
from momentum_portfolio import _portfolio_metrics, monthly_signal_dates  # noqa: E402

from trading_system.data.bse import BseCorporateActionFeed, bse_http, map_to_nse  # noqa: E402
from trading_system.data.nse_archive import (  # noqa: E402
    NseBhavcopyArchive,
    NseDelistedFeed,
    PointInTimeNseUniverse,
    adjustment_factors,
    build_nse_panel,
    unexplained_jumps,
)
from trading_system.data.providers.nse import nse_http  # noqa: E402
from trading_system.data.sp500 import Sp500Membership, github_http, refresh_sp500, yahoo_symbol  # noqa: E402
from trading_system.data.store import BarStore  # noqa: E402
from trading_system.data.symbol_changes import SymbolChangeFeed  # noqa: E402

OUTPUT = ROOT / "survivorship-bias"
CACHE = ROOT / ".survivorship-data-cache"           # gitignored (*-data-cache/)
END = pd.Timestamp("2026-11-05")                    # same frozen cutoff as the earlier research
DATA_START = date(2021, 11, 1)                      # 253-session lookback before the first 2022-11/12 signal
US_CAPITAL = 100_000.
NEW_TRIALS = [
    ("IN liquid stock momentum, point-in-time NSE universe incl. delisted (bhavcopy archive)", 1),
    ("IN liquid stock momentum, same data restricted to end-of-sample survivors (control)", 1),
    ("US liquid stock momentum, point-in-time S&P 500 members", 1),
    ("US liquid stock momentum, today's S&P 500 members back-tested (control)", 1),
]
TRIALS = PRIOR_TRIALS + sum(count for _, count in NEW_TRIALS)
TIINGO_CAP = 45  # new Tiingo requests per run (free tier: 50/hour); cached, so a rerun continues the fill


def tiingo_research_frame(bars):
    """Tiingo bars (split-adjusted OHLCV + ``adj_close``) -> the research columns of ``decode_history``."""
    frame = bars.loc[str(DATA_START):END]
    factor = frame["adj_close"] / frame["close"]
    return pd.DataFrame({"Open": frame["open"], "Close": frame["close"], "Volume": frame["volume"],
                         "AdjustedClose": frame["adj_close"], "AdjustedOpen": frame["open"] * factor},
                        index=frame.index)


def tiingo_fill(symbols, cache_dir, *, cap=TIINGO_CAP, provider=None, environ=None):
    """Histories for PIT members Yahoo lacks (mostly acquired/delisted), from Tiingo when a key is configured.

    Optional: without ``TS_TIINGO_API_KEY`` / keyring ``tiingo`` nothing is requested and the research is
    unchanged. Responses (and "no data" answers) are cached per symbol with url/fetched_at/sha256; at most
    ``cap`` new requests per run. A reused ticker can map to a different company on Tiingo; a series is kept
    only when it has prices inside the research window, and the count of such fills is reported.
    """
    import gzip
    import hashlib

    from trading_system.data.errors import AccessDeniedError, DataError, TransientSourceError
    from trading_system.data.providers.tiingo import TiingoProvider, decode_prices, tiingo_ticker
    from trading_system.secrets import lookup

    status = {"status": "not configured", "candidates": len(symbols), "requested": 0, "from_cache": 0,
              "filled": 0, "no_data": 0, "deferred_by_cap": 0, "stopped": None}
    if provider is None:
        key = lookup("tiingo", environ=environ, use_keyring=environ is None)
        if not key:
            return {}, status
        provider = TiingoProvider(key, max_requests=cap)
    status["status"] = "configured"
    out = {}
    for symbol in symbols:
        path = Path(cache_dir) / f"{symbol.replace('.', '-')}.json.gz"
        envelope = None
        if path.exists():
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                envelope = json.load(fh)
            status["from_cache"] += 1
        elif status["stopped"] or status["requested"] >= cap:
            status["deferred_by_cap"] += 1
            continue
        else:
            status["requested"] += 1
            try:
                payload, url, fetched_at = provider.raw_history(tiingo_ticker(symbol), DATA_START, END.date())
                envelope = {"symbol": symbol, "url": url, "fetched_at": fetched_at.isoformat(), "payload": payload,
                            "sha256": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()}
            except TransientSourceError as exc:  # budget/rate limit: stop politely, keep what we have
                status["stopped"] = str(exc)[:200]
                status["deferred_by_cap"] += 1
                continue
            except AccessDeniedError as exc:  # 401/403/429: bad key, plan or rate limit; never cache a refusal
                status["stopped"] = str(exc)[:200]
                status["deferred_by_cap"] += 1
                continue
            except DataError as exc:  # genuine "no data" (404 / empty): cached so reruns don't re-ask
                envelope = {"symbol": symbol, "fetched_at": datetime.now(UTC).isoformat(), "error": str(exc)[:300]}
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                json.dump(envelope, fh)
            tmp.replace(path)
        if envelope.get("error"):
            status["no_data"] += 1
            continue
        try:
            bars, _ = decode_prices(envelope["payload"], symbol)
            frame = tiingo_research_frame(bars).dropna(subset=["Open", "Close", "AdjustedClose"])
        except (DataError, KeyError, ValueError):
            status["no_data"] += 1
            continue
        if frame.empty or (frame[["Open", "Close", "AdjustedClose"]] <= 0).any().any():
            status["no_data"] += 1
            continue
        out[symbol] = frame
        status["filled"] += 1
    return out, status


def write_csv(path, rows, fields=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(rows)
    fields = fields or (sorted(set().union(*(r.keys() for r in rows))) if rows else ["empty"])
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def members_targets(feature_set, calendar, members_fn, rank_fn, *, count, buffer_rank, weight, start,
                    skip_empty):
    """Monthly buffered targets where the ranking only sees ``members_fn(signal date)``."""
    first_key = next(iter(feature_set))
    columns = feature_set[first_key].columns
    targets, stages, previous = {}, [], []
    for position in monthly_signal_dates(calendar):
        if position + 1 >= len(calendar) or calendar[position + 1] < pd.Timestamp(start):
            continue
        day = calendar[position]
        allowed = members_fn(day)
        cols = columns if allowed is None else columns[columns.isin(list(allowed))]
        row = {key: frame.loc[[day], cols] for key, frame in feature_set.items()}
        ranking, stage = rank_fn(row, day)
        previous = buffered_holdings(ranking, previous, count=count, buffer_rank=buffer_rank)
        stage.update(universe_size=len(cols), holdings=len(previous))
        stages.append(stage)
        if skip_empty and not previous:
            continue
        targets[position + 1] = {"signal_date": day, "weights": {s: weight for s in previous}}
    return targets, stages


def held_symbols(trades):
    return sorted({row["symbol"] for row in trades if row.get("action") == "BUY"})


# --------------------------------------------------------------------------- India


def india(progress_every=100):
    started = time.monotonic()
    CACHE.mkdir(parents=True, exist_ok=True)
    store = BarStore(CACHE / "nse_archive.sqlite")
    archive = NseBhavcopyArchive(nse_http(), documents=store)

    def progress(i, n, day):
        if i % progress_every == 0 or i == n:
            print(f"  NSE archive {i}/{n} ({day}); unavailable so far {len(archive.unavailable)}", flush=True)

    tables = archive.sessions(DATA_START, END.date(), progress=progress)
    changes_feed = SymbolChangeFeed(CACHE / "IN", nse_http)
    changes = changes_feed.changes()
    delisted_feed = NseDelistedFeed(CACHE / "IN", nse_http)
    delisted_feed.refresh()
    delisted = delisted_feed.securities()
    panel = build_nse_panel(tables, symbol_changes=changes)
    universe = PointInTimeNseUniverse(panel, delisted)
    bse = BseCorporateActionFeed(CACHE / "IN" / "bse", bse_http)
    years = range(DATA_START.year, END.year + 1)
    bse_status = bse.refresh(years)
    missing_years = bse.missing_years(years)
    if missing_years:
        raise RuntimeError(f"BSE corporate actions unavailable for {missing_years} ({bse_status}); "
                           "refusing an unadjusted comparison. Re-run later (cached years are kept).")
    mapped = map_to_nse(bse.actions(years), bse.scrips(), panel.isins)
    adjusted = adjustment_factors(panel.close, panel.fields["open"], mapped.actions, include_dividends=True)
    split_only = adjustment_factors(panel.close, panel.fields["open"], mapped.actions, include_dividends=False)
    closes = panel.close * adjusted.factor             # total-return proxy (splits, bonuses, dividends)
    opens = panel.fields["open"] * adjusted.factor
    # Split-adjusted price-only basis and share volume, matching Yahoo "Close"/"Volume" in the frozen rule.
    raw = panel.close * split_only.factor
    volume = panel.fields["volume"] / split_only.factor
    f = features(closes, raw, volume)
    calendar = panel.calendar
    survivors = set(universe.survivors())
    runs, stages = {}, []
    for name, members in (("pit_including_delisted", None), ("survivors_only_control", survivors)):
        targets, rows = members_targets(f, calendar, (lambda _d, m=members: m), stock_rank, count=30,
                                        buffer_rank=60, weight=1 / 30, start=START, skip_empty=False)
        daily, trades = simulate_in(closes, opens, targets, f["adv20"], START)
        runs[name] = (daily, trades)
        stages.extend({"universe": name, **row} for row in rows)
        print(f"  IN {name}: {daily[0]['date']} -> {daily[-1]['date']}, equity {daily[-1]['equity']:,.0f}", flush=True)
    pit_trades = runs["pit_including_delisted"][1]
    departures = [universe.departure(s) for s in held_symbols(pit_trades)]
    departures = [d for d in departures if not d["still_trading"]]
    units: dict[str, float] = {}
    for row in pit_trades:
        if row.get("action") in ("BUY", "SELL"):
            units[row["symbol"]] = units.get(row["symbol"], 0.) + (1 if row["action"] == "BUY" else -1) * row["quantity"]
    end_marks = closes.ffill().iloc[-1]
    last_equity = runs["pit_including_delisted"][0][-1]["equity"]
    stuck = {s: q * float(end_marks[s]) for s, q in units.items()
             if q > 1e-9 and s in {d["symbol"] for d in departures}}
    coverage = []
    for row in stages:
        if row["universe"] != "pit_including_delisted":
            continue
        day = pd.Timestamp(row["date"])
        members = universe.members(day)
        gone = universe.later_gone(day)
        coverage.append({"date": row["date"], "pit_members": len(members), "later_gone": len(gone),
                         "later_gone_percent": round(100 * len(gone) / max(len(members), 1), 2),
                         "quality_pass": row["quality_pass"]})
    diagnostics = {
        "archive": {"sessions": len(tables), "unavailable_sessions": len(archive.unavailable),
                    "unavailable": {str(k): v[:200] for k, v in sorted(archive.unavailable.items())},
                    "formats": pd.Series([s["format"] for s in archive.sources.values()]).value_counts().to_dict()},
        "universe": universe.summary(),
        "symbol_changes": {"rows": len(changes), "series_merged": len(panel.renamed), "status": changes_feed.status},
        "delisted_list": {"rows": len(delisted), "status": delisted_feed.status},
        "corporate_actions": {"bse_status": bse_status, "mapped": len(mapped.actions),
                              "applied": len(adjusted.applied), "rejected": len(adjusted.rejected),
                              "unmapped": len(mapped.unmapped), "informational": len(mapped.informational)},
        "residual_unexplained_jumps": len(unexplained_jumps(closes)),
        "held_then_stopped_trading": departures,
        "end_value_in_names_no_longer_trading": {"inr": round(sum(stuck.values()), 2),
                                                 "percent_of_equity": round(100 * sum(stuck.values()) / last_equity, 3),
                                                 "symbols": sorted(stuck)},
        "runtime_seconds": round(time.monotonic() - started, 1),
    }
    write_csv(OUTPUT / "india_adjustments_applied.csv", adjusted.applied)
    write_csv(OUTPUT / "india_adjustments_rejected.csv", adjusted.rejected)
    write_csv(OUTPUT / "india_corporate_actions_informational.csv", mapped.informational)
    write_csv(OUTPUT / "india_monthly_stages.csv", stages)
    write_csv(OUTPUT / "india_universe_coverage.csv", coverage)
    write_csv(OUTPUT / "india_held_names_that_stopped_trading.csv",
              [{**d, "official_delisting": json.dumps(d["official_delisting"])} for d in departures])
    store.close()
    return runs, diagnostics


# --------------------------------------------------------------------------- U.S.


def united_states():
    started = time.monotonic()
    directory = CACHE / "US" / "sp500"
    refresh_status = refresh_sp500(github_http(), directory)
    membership = Sp500Membership.load(directory)
    renames = membership.infer_renames()
    window_tickers = membership.tickers_between(DATA_START, END.date())
    final = {}
    for rename in sorted(renames, key=lambda r: r.effective):
        final[rename.old] = rename.new
    for old in list(final):
        seen, new = {old}, final[old]
        while new in final and new not in seen:
            seen.add(new)
            new = final[new]
        final[old] = new
    weak_olds = sorted(r.old for r in renames if not r.strong and r.old in window_tickers)
    weak_histories, _, _ = fetch_many([yahoo_symbol(t) for t in weak_olds if yahoo_symbol(t)], "5y")
    applied_renames, skipped_renames = [], []
    for rename in renames:
        if rename.old not in window_tickers:
            continue
        if not rename.strong and yahoo_symbol(rename.old) in weak_histories:
            skipped_renames.append({**rename.to_dict(), "reason": "old ticker still has Yahoo history"})
            final.pop(rename.old, None)
        else:
            applied_renames.append(rename.to_dict())

    def resolve(ticker):
        return yahoo_symbol(final.get(ticker, ticker))

    current = {yahoo_symbol(m["symbol"]) for m in membership.current}
    symbols = sorted({s for s in (resolve(t) for t in window_tickers) if s} | current | {"SPY"})
    histories, failures, _ = fetch_many(symbols, "5y")
    # Optional: Tiingo (key configured) for PIT members Yahoo has no history for (acquired/delisted).
    pit_needed = sorted({s for s in (resolve(t) for t in window_tickers) if s} - set(histories))
    tiingo_histories, tiingo_status = tiingo_fill(pit_needed, CACHE / "US" / "tiingo")
    histories.update(tiingo_histories)
    tiingo_status["filled_symbols"] = sorted(tiingo_histories)
    if "SPY" not in histories:
        raise RuntimeError("SPY history unavailable; no U.S. comparison claimed.")
    calendar = histories.pop("SPY").dropna(subset=["Open", "Close"]).loc[str(DATA_START):END].index
    closes, opens = matrices(histories, calendar, "total_return_proxy")
    raw, _ = matrices(histories, calendar, "price_only")
    volumes = pd.DataFrame({s: frame["Volume"].reindex(calendar) for s, frame in histories.items()}, index=calendar)
    flags = pd.DataFrame(False, index=calendar, columns=closes.columns)
    f = stock_features(closes, raw, volumes, flags)
    costs = cost_matrix(f["adv20"])
    available = set(closes.columns)

    def pit(day):
        return {s for s in (resolve(t) for t in membership.members_on(day.date())) if s}

    runs, stages, coverage = {}, [], []
    for name, members_fn in (("pit_sp500_members", pit), ("todays_members_control", lambda _d: current)):
        targets, rows = members_targets(f, calendar, members_fn, liquid_rank, count=50, buffer_rank=100,
                                        weight=.02, start=START, skip_empty=True)
        daily, trades = simulate_us(closes, opens, targets, costs, START, starting_cash=US_CAPITAL)
        runs[name] = (daily, trades)
        stages.extend({"universe": name, **row} for row in rows)
        print(f"  US {name}: {daily[0]['date']} -> {daily[-1]['date']}, equity {daily[-1]['equity']:,.0f}", flush=True)
    for row in stages:
        if row["universe"] != "pit_sp500_members":
            continue
        day = pd.Timestamp(row["date"])
        members = pit(day)
        with_data = {s for s in members if s in available and pd.notna(closes.at[day, s])}
        missing = sorted(members - with_data)
        coverage.append({"date": row["date"], "pit_members": len(members), "with_price_data": len(with_data),
                         "missing": len(missing), "missing_percent": round(100 * len(missing) / len(members), 2),
                         "missing_sample": " ".join(missing[:15])})
    write_csv(OUTPUT / "us_monthly_stages.csv", stages)
    write_csv(OUTPUT / "us_pit_coverage.csv", coverage)
    write_csv(OUTPUT / "us_ticker_renames_applied.csv", applied_renames)
    write_csv(OUTPUT / "us_ticker_renames_skipped.csv", skipped_renames)
    write_csv(OUTPUT / "us_fetch_failures.csv", failures, ["symbol", "error"])
    diagnostics = {
        "membership": {"origin": membership.provenance.get("origin"), "first_date": str(membership.first_date),
                       "last_date": str(membership.last_date), "refresh": refresh_status,
                       "note": "dates after last_date carry the last known membership"},
        "window_tickers": len(window_tickers), "renames_applied": len(applied_renames),
        "renames_skipped": len(skipped_renames), "yahoo_symbols_requested": len(symbols),
        "yahoo_failures": len(failures),
        "tiingo_fill": tiingo_status,
        "pit_member_coverage_mean_percent": round(float(np.mean([100 - r["missing_percent"] for r in coverage])), 2),
        "runtime_seconds": round(time.monotonic() - started, 1),
    }
    return runs, diagnostics


# --------------------------------------------------------------------------- reporting


def prior_daily_sharpes():
    out = []
    for path, keep in ((ROOT / "india-momentum" / "summary.json", lambda k: k.endswith("_common")),
                       (ROOT / "momentum-improvements" / "summary.json", lambda k: k.endswith("_stock_period"))):
        data = json.loads(path.read_text(encoding="utf-8"))
        for key, metric in data["performance"].items():
            if keep(key) and "buy_hold" not in key and "official" not in key:
                out.append(metric["sharpe_ratio"] / math.sqrt(252))
    return out


def finite_or_none(value, path="", found=None):
    """JSON-safe copy: NaN/inf -> None, with the paths recorded so nothing is silently dropped."""
    if isinstance(value, dict):
        return {k: finite_or_none(v, f"{path}.{k}", found) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite_or_none(v, f"{path}[{i}]", found) for i, v in enumerate(value)]
    if isinstance(value, float) and not math.isfinite(value):
        if found is not None:
            found.append(path)
        return None
    return value


def report(results, diagnostics, started):
    capitals = {"IN": IN_CAPITAL, "US": US_CAPITAL}
    plain = {key: _portfolio_metrics(daily, trades, capitals[key[0]]) for key, (daily, trades) in results.items()}
    sharpes = prior_daily_sharpes() + [m["sharpe_ratio"] / math.sqrt(252) for m in plain.values()]
    dispersion = float(np.std(sharpes, ddof=1))
    comparison, performance = [], {}
    for (market, name), (daily, trades) in results.items():
        metric = _portfolio_metrics(daily, trades, capitals[market], TRIALS, dispersion)
        dsr = metric.pop("dsr")
        metric["dsr_probability"] = dsr["deflated_sharpe_probability"]
        metric["trials_tested"] = TRIALS
        metric["average_gross_exposure_percent"] = float(np.mean([r["gross_exposure_percent"] for r in daily]))
        metric["missing_held_close_count"] = int(sum(r["missing_held_closes"] for r in daily))
        performance[f"{market}_{name}"] = metric
        comparison.append({"market": market, "universe": name, **metric})
        write_csv(OUTPUT / f"{market.lower()}_{name}_daily.csv", daily, list(daily[0]))
        write_csv(OUTPUT / f"{market.lower()}_{name}_trades.csv", trades)
    bias = {}
    for market, pit, control in (("IN", "pit_including_delisted", "survivors_only_control"),
                                 ("US", "pit_sp500_members", "todays_members_control")):
        a, b = performance.get(f"{market}_{pit}"), performance.get(f"{market}_{control}")
        if a and b:
            bias[market] = {f"{k}_control_minus_pit": b[k] - a[k] for k in
                            ("cumulative_return_percent", "cagr_percent", "sharpe_ratio", "max_drawdown_percent")}
    write_csv(OUTPUT / "comparison.csv", comparison)
    summary = {
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"), "frozen_cutoff": str(END.date()),
        "first_execution_not_before": str(START.date()),
        "trials_tested": TRIALS, "prior_documented_trials": PRIOR_TRIALS,
        "new_trials": [{"name": n, "count": c} for n, c in NEW_TRIALS],
        "dsr_dispersion": dispersion,
        "dsr_note": "Empirical daily-Sharpe dispersion of earlier comparable stock runs plus these four; "
                    "correlated runs and mixed samples make DSR approximate.",
        "survivorship_bias": bias, "performance": performance, "diagnostics": diagnostics,
        "limitations": [
            "India: last traded price is used for names that stopped trading (delisting payouts, open offers and "
            "suspension losses are not modelled); see india_held_names_that_stopped_trading.csv.",
            "India: corporate actions from BSE mapped by ISIN/symbol and applied only when the ex-date price "
            "confirms them; rejected or unmapped events leave raw jumps that the frozen jump filter excludes.",
            "India: traded value proxy is adjusted close x volume as in the frozen rule; SME/other series excluded.",
            "U.S.: Yahoo has no history for most acquired/delisted S&P 500 members, so the PIT run cannot hold "
            "them; us_pit_coverage.csv reports the residual (unmeasured) bias.",
            "U.S.: membership is community-maintained (fja05680/sp500), ends at its last row; renames inferred.",
            "Both: already-inspected period, estimated costs, fractional units, no taxes; research only.",
        ],
        "runtime_seconds": round(time.monotonic() - started, 1),
    }
    non_finite: list[str] = []
    summary = finite_or_none(summary, "", non_finite)
    summary["non_finite_values_reported_as_null"] = non_finite
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False, default=str) + "\n",
                                         encoding="utf-8")
    for row in comparison:
        print(f"{row['market']} {row['universe']}: return {row['cumulative_return_percent']:.2f}%, "
              f"CAGR {row['cagr_percent']:.2f}%, Sharpe {row['sharpe_ratio']:.3f}, "
              f"DD {row['max_drawdown_percent']:.2f}%, DSR {row['dsr_probability']}", flush=True)
    print(json.dumps(summary["survivorship_bias"], indent=2))
    if non_finite:
        print(f"Non-finite values reported as null: {non_finite}", flush=True)
    return summary


def run(markets=("IN", "US")):
    started = time.monotonic()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    results, diagnostics = {}, {}
    if "IN" in markets:
        print("India: NSE archive point-in-time universe", flush=True)
        runs, diagnostics["IN"] = india()
        results.update({("IN", k): v for k, v in runs.items()})
    if "US" in markets:
        print("U.S.: point-in-time S&P 500", flush=True)
        runs, diagnostics["US"] = united_states()
        results.update({("US", k): v for k, v in runs.items()})
    return report(results, diagnostics, started)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--markets", nargs="+", default=["IN", "US"], choices=["IN", "US"])
    run(tuple(parser.parse_args().markets))
