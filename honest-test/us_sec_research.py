"""SEC-fundamentals U.S. research addendum: quality, momentum+quality, PEAD, SPY-core combos, and
Tiingo-coverage sensitivity re-runs of the 9 November finalists.

Pre-registered in ``us-sec-research/PREREGISTRATION-ADDENDUM.md`` (committed before any run). Data come
from ``us_sec_data.py`` caches (Tiingo, SEC companyfacts subsets, 8-K Item 2.02 events) plus the Yahoo
caches of ``us_strategy_research.py``. Two one-shot stages::

    python -B us_sec_research.py --stage dev          # every input truncated at 2022-12-30; finalists
    python -B us_sec_research.py --stage second-look  # once; 2023-2026 is a SECOND look, not a holdout

Signals use completed closes and filings dated strictly before the signal day; fills at the next open.
Paper research only: no forward ledger, production strategy or configuration is read or changed.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

import us_sec_data as data  # noqa: E402
import us_strategy_research as base  # noqa: E402
from momentum_improvements import cost_matrix, fetch_many  # noqa: E402
from momentum_portfolio import monthly_signal_dates  # noqa: E402

from trading_system.data.sec_edgar import (  # noqa: E402
    ANNUAL_FORMS,
    COST_TAGS,
    EQUITY_TAGS,
    REVENUE_TAGS,
    Fact,
    facts_for,
    pit_annual,
)
from trading_system.data.sp500 import Sp500Membership  # noqa: E402

OUTPUT = ROOT / "us-sec-research"
PREREG = OUTPUT / "PREREGISTRATION-ADDENDUM.md"
FINALISTS = OUTPUT / "finalists.json"
DEV_EQUITY = OUTPUT / "dev_equity.csv.gz"
RESULTS = OUTPUT / "results.csv"
DEV_END = base.DEV_END
FIRST_SIGNAL = pd.Timestamp("2009-12-31")
STOCK_WINDOWS = {"train": ("2010-01-04", "2016-12-30"), "validation": ("2017-01-03", "2022-12-30"),
                 "second_look": ("2023-01-03", "2026-11-05"), "full": ("2010-01-04", "2026-11-05")}
NEW = {
    "F1": "Gross profitability (GP/A), top 20% PIT S&P 500",
    "F2": "Quality composite: GP/A + ROE + low leverage",
    "F3": "Momentum 12-1 + GP/A composite",
    "P1": "PEAD: highest 3-day earnings-announcement return (8-K 2.02)",
    "C3": "70% SPY + 30% best F/P satellite",
    "C4": "50% SPY + 50% best F/P satellite",
}
SENSITIVITY = {
    "S1t": "Low volatility top 100, Tiingo-filled universe",
    "S5t": "52-week high top 100, Tiingo-filled universe",
    "C1t": "70% SPY + 30% S5t",
}
VARIANTS = {**NEW, **SENSITIVITY}
BENCHMARKS = {"SPY": "SPY buy-and-hold (total-return proxy)",
              "EW_PITt": "Equal-weight eligible PIT members, Tiingo-filled (diagnostic)"}
PRIOR_TRIALS = 92
TRIALS = PRIOR_TRIALS + len(VARIANTS)
PRIOR_SHARPE_STD = 0.0144
TIINGO_ACCEPT = 0.90
MIN_VALID = 200
PEAD_MAX_AGE = 63
CIK_SPAN_LEAD_DAYS = 400
SUCCESS = {"cagr_tolerance_pp": 1.0, "drawdown_ratio": 0.75, "dsr": 0.9, "finalists": 3}


def round_half_up(x: float) -> int:
    return int(math.floor(x + 0.5))


# --------------------------------------------------------------------------- Tiingo fill


def tiingo_frame(envelope: dict, start: pd.Timestamp, cutoff: pd.Timestamp) -> pd.DataFrame | None:
    from trading_system.data.errors import DataUnavailableError
    from trading_system.data.providers.tiingo import decode_prices

    if envelope.get("error"):
        return None
    try:
        bars, _ = decode_prices(envelope["payload"], envelope["symbol"])
    except DataUnavailableError:  # Tiingo answered with an empty price list
        return None
    bars = bars.loc[start:cutoff]
    factor = bars["adj_close"] / bars["close"]
    frame = pd.DataFrame({"Open": bars["open"], "Close": bars["close"], "Volume": bars["volume"],
                          "AdjustedClose": bars["adj_close"], "AdjustedOpen": bars["open"] * factor},
                         index=bars.index).dropna(subset=["Open", "Close", "AdjustedClose"])
    if frame.empty or (frame[["Open", "Close", "AdjustedClose"]] <= 0).any().any():
        return None
    return frame


def accept_tiingo(frame: pd.DataFrame, member_month_ends: list[pd.Timestamp]) -> tuple[bool, float]:
    """Pre-registered: closes on >= 90% of the symbol's member month-ends (since 2009-12-31). Month-ends are
    the exchange's last trading sessions of each month (``trading_month_ends``); exact-date match."""
    if not member_month_ends:
        return False, 0.0
    share = float(pd.Index(member_month_ends).isin(frame["Close"].dropna().index).mean())
    return share >= TIINGO_ACCEPT, share


def trading_month_ends(sessions: pd.DatetimeIndex, month_ends: list[pd.Timestamp]) -> list[pd.Timestamp]:
    """Business-month-end -> last trading session of that month (e.g. Good Friday -> the Thursday)."""
    last = pd.Series(sessions, index=sessions).groupby(sessions.to_period("M")).max()
    return [last[d.to_period("M")] for d in month_ends if d.to_period("M") in last.index]


# --------------------------------------------------------------------------- CIK selection (identity rule)


def full_member_months() -> dict[str, list[pd.Timestamp]]:
    """Symbol -> member business-month-ends 2009-12..2026-10 from the static membership file (identity)."""
    membership = Sp500Membership.vendored()
    start = pd.Timestamp(base.STOCK_DATA_START).date()
    weak, _, _ = fetch_many(base.weak_rename_olds(membership, start, base.END.date()),
                            base.history_range(base.STOCK_DATA_START))
    weak_with_history = {s for s, f in weak.items() if not f.loc[:DEV_END].dropna(subset=["Close"]).empty}
    resolve, *_ = base.resolve_membership(membership, start, base.END.date(), weak_with_history)
    out: dict[str, list[pd.Timestamp]] = {}
    for day in pd.date_range(FIRST_SIGNAL, "2026-10-31", freq="BME"):
        for ticker in membership.members_on(day.date()):
            symbol = resolve(ticker)
            if symbol:
                out.setdefault(symbol, []).append(day)
    return out


def annual_assets_filings(facts_subset: dict) -> list:
    return sorted({f.filed for f in facts_for(facts_subset, ("Assets",)) if f.form in ANNUAL_FORMS
                   and f.start is None})


def select_cik(candidates: pd.DataFrame, member_months: list[pd.Timestamp], filings_by_cik: dict[int, list]
               ) -> tuple[int | None, str]:
    """Lowest tier with a valid candidate; within it, strictly most annual Assets filing dates in span."""
    if not member_months or candidates.empty:
        return None, "no candidates"
    lo = (min(member_months) - pd.Timedelta(days=CIK_SPAN_LEAD_DAYS)).date()
    hi = max(member_months).date()
    for tier in sorted(candidates["tier"].dropna().unique()):
        scored = []
        for cik in candidates.loc[candidates["tier"] == tier, "cik"].dropna().astype(int).unique():
            count = sum(1 for d in filings_by_cik.get(int(cik), []) if lo <= d <= hi)
            if count:
                scored.append((count, int(cik)))
        if not scored:
            continue
        scored.sort(reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None, f"tie in tier {int(tier)}"
        return scored[0][1], f"tier {int(tier)}"
    return None, "no valid candidate"


# --------------------------------------------------------------------------- PIT fundamentals


@dataclass
class FactLists:
    assets: list[Fact]
    gross_profit: list[Fact]
    revenue: list[Fact]
    cost: list[Fact]
    net_income: list[Fact]
    equity: list[Fact]


def fact_lists(facts_subset: dict) -> FactLists:
    """Annual-form facts only (pit_annual ignores the others), so per-date lookups stay fast."""
    def annual(tags):
        return [f for f in facts_for(facts_subset, tags) if f.form in ANNUAL_FORMS]

    return FactLists(annual(("Assets",)), annual(("GrossProfit",)), annual(REVENUE_TAGS), annual(COST_TAGS),
                     annual(("NetIncomeLoss", "ProfitLoss")), annual(EQUITY_TAGS))


def factors_at(lists: FactLists, as_of) -> dict[str, float | None]:
    """Same logic as ``sec_edgar.fundamental_factors`` (GP/A, ROE) plus book leverage; filing-date joins."""
    assets_fact = pit_annual(lists.assets, as_of, duration=False)
    assets = assets_fact.value if assets_fact else None
    gp_fact = pit_annual(lists.gross_profit, as_of, duration=True)
    gross_profit = None
    if gp_fact is not None and (assets_fact is None or abs((gp_fact.end - assets_fact.end).days) <= 7):
        gross_profit = gp_fact.value
    elif assets_fact is not None:
        revenue = pit_annual(lists.revenue, as_of, duration=True)
        cost = pit_annual(lists.cost, as_of, duration=True)
        if revenue is not None and cost is not None and revenue.end == cost.end \
                and abs((revenue.end - assets_fact.end).days) <= 7:
            gross_profit = revenue.value - cost.value
    ni_fact = pit_annual(lists.net_income, as_of, duration=True)
    equity_fact = pit_annual(lists.equity, as_of, duration=False)
    prior = None
    if equity_fact is not None:
        prior_fact = pit_annual(lists.equity, as_of, duration=False,
                                end_before=equity_fact.end - timedelta(days=300), max_age_days=950)
        if prior_fact is not None and 330 <= (equity_fact.end - prior_fact.end).days <= 400:
            prior = prior_fact.value
    roe = None
    if ni_fact is not None and equity_fact is not None and abs((ni_fact.end - equity_fact.end).days) <= 7:
        avg = (equity_fact.value + prior) / 2 if prior is not None else equity_fact.value
        roe = ni_fact.value / avg if avg > 0 else None
    leverage = None
    if assets_fact is not None and equity_fact is not None and assets_fact.value > 0 \
            and abs((assets_fact.end - equity_fact.end).days) <= 7:
        leverage = 1 - equity_fact.value / assets_fact.value
    return {"gpa": gross_profit / assets if gross_profit is not None and assets else None, "roe": roe,
            "leverage": leverage}


def factor_panel(calendar, positions, members, symbol_cik: dict[str, int], lists_by_cik: dict[int, FactLists]
                 ) -> dict[str, pd.DataFrame]:
    """GP/A, ROE, leverage per (signal position, member symbol), as of the day before the signal."""
    rows = {"gpa": {}, "roe": {}, "leverage": {}}
    for p in positions:
        day = calendar[p]
        as_of = (day - pd.Timedelta(days=1)).date()
        cache: dict[int, dict] = {}
        for symbol in members.get(day, set()):
            cik = symbol_cik.get(symbol)
            if cik is None or cik not in lists_by_cik:
                continue
            if cik not in cache:
                cache[cik] = factors_at(lists_by_cik[cik], as_of)
            for key in rows:
                value = cache[cik][key]
                if value is not None and math.isfinite(value):
                    rows[key][(p, symbol)] = value
    return {k: pd.Series(v, dtype=float) for k, v in rows.items()}


# --------------------------------------------------------------------------- PEAD


def earnings_dates(events_payload: dict, cutoff: pd.Timestamp) -> list[pd.Timestamp]:
    out = set()
    for row in events_payload.get("earnings_8k", []):
        d = pd.Timestamp(row["filingDate"])
        if d <= cutoff:
            out.add(d)
    return sorted(out)


def ear_events(closes: pd.DataFrame, spy: pd.Series, dates_by_symbol: dict[str, list[pd.Timestamp]]
               ) -> pd.DataFrame:
    """EAR per (symbol, event): close(d+1)/close(d-1) - SPY same; ``ready`` = session index of close(d+1)."""
    calendar = closes.index
    rows = []
    c, s = closes.to_numpy(dtype=float), spy.to_numpy(dtype=float)
    for symbol, dates in dates_by_symbol.items():
        if symbol not in closes.columns:
            continue
        j = closes.columns.get_loc(symbol)
        for d in dates:
            i = int(calendar.searchsorted(d))
            if i < 1 or i + 1 >= len(calendar):
                continue
            before, after = c[i - 1, j], c[i + 1, j]
            if not (np.isfinite(before) and np.isfinite(after) and before > 0):
                continue
            ear = after / before - s[i + 1] / s[i - 1]
            rows.append({"symbol": symbol, "filing_date": d, "event_session": i, "ready": i + 1, "ear": ear})
    return pd.DataFrame(rows, columns=["symbol", "filing_date", "event_session", "ready", "ear"])


def pead_scores(events: pd.DataFrame, p: int, symbols: list[str]) -> pd.Series:
    """Most recent usable EAR: ready on/before signal ``p`` and within the last PEAD_MAX_AGE sessions."""
    if events.empty:
        return pd.Series(dtype=float)
    usable = events[(events["ready"] <= p) & (p - events["ready"] < PEAD_MAX_AGE) & events["symbol"].isin(symbols)]
    latest = usable.sort_values(["symbol", "ready", "filing_date"]).groupby("symbol").tail(1)
    return latest.set_index("symbol")["ear"]


# --------------------------------------------------------------------------- scores and portfolios


def pct_rank(values: pd.Series) -> pd.Series:
    return values.rank(pct=True)


def variant_scores(name, p, symbols, features, factors, events) -> pd.Series:
    def at(key):
        series = factors[key]
        if series.empty:
            return pd.Series(dtype=float)
        part = series.loc[series.index.get_level_values(0) == p]
        part.index = part.index.get_level_values(1)
        return part.reindex(symbols).dropna()

    if name == "F1":
        return at("gpa")
    if name == "F2":
        parts = pd.concat([pct_rank(at("gpa")), pct_rank(at("roe")), pct_rank(-at("leverage"))], axis=1)
        return parts.mean(axis=1, skipna=True)[parts.notna().sum(axis=1) >= 2]
    if name == "F3":
        gpa = at("gpa")
        mom = features["mom12_1"].iloc[p].reindex(symbols).dropna()
        both = gpa.index.intersection(mom.index)
        return (pct_rank(gpa.loc[both]) + pct_rank(mom.loc[both])) / 2
    if name == "P1":
        return pead_scores(events, p, symbols)
    raise KeyError(name)


def sized_holdings(n_valid: int) -> tuple[int, int]:
    return min(100, round_half_up(0.2 * n_valid)), min(150, round_half_up(0.3 * n_valid))


def fp_weights(name, features, closes, members, positions, factors, events):
    """Top 20% (<=100) equal weight, buffer 30% (<=150); also the valid-name count per signal."""
    out, counts, previous = {}, {}, []
    for p in positions:
        symbols = base.eligible_at(features, closes, members.get(closes.index[p], set()), p)
        scores = variant_scores(name, p, symbols, features, factors, events)
        counts[p] = int(scores.notna().sum())
        k, b = sized_holdings(counts[p])
        if k < 1:
            previous = []
            continue
        previous = base.buffered_holdings(base.ranked(scores), previous, count=k, buffer_rank=b)
        out[p] = {s: 1 / k for s in previous}
    return out, counts


def first_start(counts_by_variant: dict[str, dict[int, int]], positions: list[int]) -> int | None:
    for p in positions:
        if all(counts_by_variant[v].get(p, 0) >= MIN_VALID for v in ("F1", "F2", "F3", "P1")):
            return p
    return None


# --------------------------------------------------------------------------- loading


@dataclass
class SecInputs:
    core: base.Inputs                     # Tiingo-merged stock matrices
    yahoo_only_columns: set[str]
    tiingo_report: list[dict]
    symbol_cik: dict[str, int]
    cik_report: list[dict]
    lists_by_cik: dict[int, FactLists]
    earnings: dict[str, list[pd.Timestamp]]
    meta: dict


MANIFEST = OUTPUT / "input_manifest.json"
STARTED = OUTPUT / "second_look_started.json"
CODE_FILES = [ROOT / "us_sec_research.py", ROOT / "us_sec_data.py", ROOT / "us_strategy_research.py",
              ROOT / "momentum_improvements.py", ROOT / "momentum_portfolio.py",
              ROOT.parent / "trading_system" / "data" / "sec_edgar.py",
              ROOT.parent / "trading_system" / "data" / "providers" / "tiingo.py",
              ROOT.parent / "trading_system" / "data" / "sp500.py"]


def file_sha(path: Path) -> str:
    return base.sha256_file(path)


def code_hashes() -> dict[str, str]:
    return {p.name: file_sha(p) for p in CODE_FILES}


def price_input_files() -> list[Path]:
    """Yahoo/ETF/^IRX caches and vendored membership files read by ``us_strategy_research.load_inputs``."""
    from momentum_improvements import DATA_CACHE

    files = sorted(DATA_CACHE.glob(f"*_{base.history_range(base.STOCK_DATA_START)}.json.gz"))
    files += sorted(DATA_CACHE.glob(f"*_{base.history_range(base.ETF_DATA_START)}.json.gz"))
    files.append(base.CACHE / "IRX.json.gz")
    files += sorted((ROOT.parent / "trading_system" / "data" / "resources").glob("sp500*"))
    return files


def _rel(path: Path) -> str:
    return str(path.resolve().relative_to(ROOT.parent.resolve())).replace("\\", "/")


def stage_prepare() -> None:
    """Freeze every identity decision and input file before any strategy is evaluated (no returns used)."""
    if MANIFEST.exists():
        raise SystemExit("input_manifest.json exists: inputs are already frozen.")
    months_full = full_member_months()
    spy, failures, _ = fetch_many(["SPY"], base.history_range(base.STOCK_DATA_START))
    if failures:
        raise SystemExit(f"SPY calendar unavailable: {failures}")
    sessions = spy["SPY"].dropna(subset=["Close"]).index
    tiingo, missing = {}, []
    for symbol in data.tiingo_candidates():
        path = data.TIINGO_DIR / f"{symbol}.json.gz"
        if not path.exists():
            missing.append(symbol)
            continue
        envelope = data.read_gz(path)
        if envelope.get("error") and "HTTP 404" not in envelope["error"]:
            raise SystemExit(f"Tiingo {symbol} has a non-404 error cached; delete it and refetch: {envelope['error']}")
        frame = tiingo_frame(envelope, pd.Timestamp(base.STOCK_DATA_START), base.END)
        months = trading_month_ends(sessions, months_full.get(symbol, []))
        ok, share = accept_tiingo(frame, months) if frame is not None else (False, 0.0)
        tiingo[symbol] = {"sha256": file_sha(path), "accepted": ok, "member_month_share": round(share, 4),
                          "member_months": len(months_full.get(symbol, [])),
                          "first": str(frame.index[0].date()) if frame is not None else "",
                          "last": str(frame.index[-1].date()) if frame is not None else "",
                          "error": envelope.get("error", "")[:80]}
    if missing:
        raise SystemExit(f"Tiingo acquisition incomplete ({len(missing)} missing, e.g. {missing[:5]}); "
                         "run 'python -B us_sec_data.py tiingo' until complete.")
    candidates_path = data.CACHE / "cik_candidates.csv"
    candidates = pd.read_csv(candidates_path)
    facts, filings_by_cik = {}, {}
    for cik in candidates["cik"].dropna().astype(int).unique():
        path = data.SEC_DIR / "facts" / f"{cik}.json.gz"
        if not path.exists():
            raise SystemExit(f"SEC companyfacts for CIK {cik} not acquired; run 'python -B us_sec_data.py sec'.")
        subset = data.read_gz(path)
        if subset.get("error") and "HTTP 404" not in subset["error"]:
            raise SystemExit(f"CIK {cik} has a non-404 error cached: {subset['error']}")
        facts[str(cik)] = file_sha(path)
        if not subset.get("error"):
            filings_by_cik[int(cik)] = annual_assets_filings(subset)
    symbol_cik, cik_report = {}, []
    for symbol, group in candidates.groupby("symbol"):
        cik, reason = select_cik(group, months_full.get(symbol, []), filings_by_cik)
        cik_report.append({"symbol": symbol, "cik": cik, "reason": reason,
                           "member_months_since_2009_12": len(months_full.get(symbol, []))})
        if cik is not None:
            symbol_cik[symbol] = int(cik)
    selected = sorted(set(symbol_cik.values()))
    print(data.fetch_earnings_events(selected), flush=True)
    events = {}
    for cik in selected:
        path = data.SEC_DIR / "events" / f"{cik}.json.gz"
        payload = data.read_gz(path)
        if payload.get("error") and "HTTP 404" not in payload["error"]:
            raise SystemExit(f"Events for CIK {cik} have a non-404 error cached: {payload['error']}")
        events[str(cik)] = file_sha(path)
    revision = json.loads((data.CACHE / "wikipedia_sp500_revision.json").read_text(encoding="utf-8"))
    base.write_json(MANIFEST, {
        "created_utc": datetime.now(UTC).isoformat(), "preregistration_sha256": file_sha(PREREG),
        "wikipedia_revision": revision, "cik_candidates_sha256": file_sha(candidates_path),
        "tiingo": tiingo, "facts": facts, "events": events, "symbol_cik": symbol_cik, "cik_report": cik_report,
        "price_inputs": {_rel(p): file_sha(p) for p in price_input_files()}})
    print(f"Inputs frozen: Tiingo accepted {sum(v['accepted'] for v in tiingo.values())}/{len(tiingo)}, "
          f"CIKs mapped {len(symbol_cik)}/{len(cik_report)}, event files {len(events)}")


def verified_manifest() -> dict:
    if not MANIFEST.exists():
        raise SystemExit("Run --stage prepare first: inputs must be frozen before any strategy run.")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    checks = [(data.TIINGO_DIR / f"{s}.json.gz", v["sha256"]) for s, v in manifest["tiingo"].items()]
    checks += [(data.SEC_DIR / "facts" / f"{c}.json.gz", h) for c, h in manifest["facts"].items()]
    checks += [(data.SEC_DIR / "events" / f"{c}.json.gz", h) for c, h in manifest["events"].items()]
    checks.append((data.CACHE / "cik_candidates.csv", manifest["cik_candidates_sha256"]))
    checks += [(ROOT.parent / rel, h) for rel, h in manifest.get("price_inputs", {}).items()]
    bad = [str(p.name) for p, h in checks if not p.exists() or file_sha(p) != h]
    if bad:
        raise SystemExit(f"Frozen inputs changed or missing ({len(bad)}), e.g. {bad[:5]}; refusing.")
    current = {_rel(p) for p in price_input_files()}
    if "price_inputs" in manifest and current != set(manifest["price_inputs"]):
        raise SystemExit("Price cache file set differs from the frozen manifest; refusing.")
    return manifest


def load_sec_inputs(stage: str) -> SecInputs:
    cutoff = DEV_END if stage == "dev" else base.END
    started = time.monotonic()
    manifest = verified_manifest()
    core = base.load_inputs("dev" if stage == "dev" else "holdout")
    sc = core.stock_closes
    yahoo_cols = set(sc.columns)
    report, frames = [], {}
    for symbol, info in sorted(manifest["tiingo"].items()):
        report.append({"symbol": symbol, **{k: v for k, v in info.items() if k != "sha256"},
                       "used": bool(info["accepted"] and symbol not in yahoo_cols)})
        if not report[-1]["used"]:
            continue
        frame = tiingo_frame(data.read_gz(data.TIINGO_DIR / f"{symbol}.json.gz"),
                             pd.Timestamp(base.STOCK_DATA_START), cutoff)
        if frame is not None:
            frames[symbol] = frame.reindex(sc.index)
    if frames:
        add = {k: pd.DataFrame({s: f[col] for s, f in frames.items()}, index=sc.index)
               for k, col in (("close", "AdjustedClose"), ("open", "AdjustedOpen"), ("raw", "Close"),
                              ("volume", "Volume"))}
        core.stock_closes = pd.concat([sc, add["close"]], axis=1)
        core.stock_opens = pd.concat([core.stock_opens, add["open"]], axis=1)
        core.stock_raw = pd.concat([core.stock_raw, add["raw"]], axis=1)
        core.stock_volumes = pd.concat([core.stock_volumes, add["volume"]], axis=1)
    symbol_cik = {s: int(c) for s, c in manifest["symbol_cik"].items()}
    lists_by_cik = {cik: fact_lists(data.read_gz(data.SEC_DIR / "facts" / f"{cik}.json.gz"))
                    for cik in set(symbol_cik.values())}
    earnings = {}
    for symbol, cik in symbol_cik.items():
        payload = data.read_gz(data.SEC_DIR / "events" / f"{cik}.json.gz")
        if not payload.get("error"):
            earnings[symbol] = earnings_dates(payload, cutoff)
    meta = {**core.meta, "tiingo_used": len(frames), "tiingo_candidates": len(report),
            "ciks_mapped": len(symbol_cik), "manifest_sha256": file_sha(MANIFEST),
            "load_seconds_total": round(time.monotonic() - started, 1)}
    return SecInputs(core, yahoo_cols, report, symbol_cik, manifest["cik_report"], lists_by_cik, earnings, meta)


# --------------------------------------------------------------------------- run


@dataclass
class SecRun:
    accounts: dict[str, tuple[pd.DataFrame, list[dict]]]
    choices: dict
    start_signal: str | None
    valid_counts: dict[str, dict[int, int]]
    coverage: list[dict]
    exits: list[dict]
    pead_events: int


def run_all(inputs: SecInputs, choices: dict | None = None, *, validation=None) -> SecRun:
    validation = validation or STOCK_WINDOWS["validation"]
    core = inputs.core
    ec, eo = core.etf_closes, core.etf_opens
    etf_costs = pd.DataFrame(base.ETF_COST, index=ec.index, columns=ec.columns)
    etf_start = pd.Timestamp(base.WINDOWS["etf"]["train"][0])
    s0 = ec.index.searchsorted(etf_start)
    accounts = {"SPY": base.run_account(ec, eo, {s0: {"signal_date": ec.index[s0 - 1], "weights": {"SPY": 1.0}}},
                                        etf_costs, etf_start)}
    sc, raw, vol = core.stock_closes, core.stock_raw, core.stock_volumes
    features = base.stock_features(sc, raw, vol)
    month_ends = monthly_signal_dates(sc.index)
    stock_start = pd.Timestamp(STOCK_WINDOWS["train"][0])
    positions = base.signal_positions(sc.index, stock_start)
    so = core.stock_opens.where(sc.notna())
    so, exits = base.delisting_exits(sc, so, [p + 1 for p in month_ends if p + 1 < len(sc)])
    costs = cost_matrix(features["adv20"]).fillna(0.005)
    costs["SPY"] = base.ETF_COST
    members = {d: set(m) for d, m in core.members.items()}
    factors = factor_panel(sc.index, positions, members, inputs.symbol_cik, inputs.lists_by_cik)
    events = ear_events(sc, sc["SPY"], inputs.earnings)

    weights, counts = {}, {}
    for name in ("F1", "F2", "F3", "P1"):
        weights[name], counts[name] = fp_weights(name, features, sc, members, positions, factors, events)
    start_p = first_start(counts, positions)
    if start_p is None:
        raise RuntimeError(f"No month with >= {MIN_VALID} valid names for every F/P variant.")
    fp_start = sc.index[start_p + 1]
    for name in ("F1", "F2", "F3", "P1"):
        weights[name] = {p: w for p, w in weights[name].items() if p >= start_p}
    weights["S1t"] = base.stock_rule_weights("S1", features, sc, sc["SPY"], members, positions)
    weights["S5t"] = base.stock_rule_weights("S5", features, sc, sc["SPY"], members, positions)
    weights["EW_PITt"] = base.equal_weight_universe(features, sc, members, positions)
    for name, w in weights.items():
        accounts[name] = base.run_account(sc, so, base.to_targets(sc.index, w), costs,
                                          fp_start if name in ("F1", "F2", "F3", "P1") else stock_start)
        print(f"  {name}: equity {accounts[name][0]['equity'].iloc[-1]:,.0f}", flush=True)
    if choices is None:
        spy_r = accounts["SPY"][0]["daily_return"]
        sharpe = {n: base.window_metrics(accounts[n][0], spy_r, core.rf, *validation)["sharpe"]
                  for n in ("F1", "F2", "F3", "P1")}
        choices = {"satellite": max(sharpe, key=lambda n: sharpe[n]), "validation_sharpe": sharpe}
    sat = weights[choices["satellite"]]
    accounts["C3"] = base.run_account(sc, so, base.to_targets(sc.index, base.blend("SPY", 0.7, sat)), costs, fp_start)
    accounts["C4"] = base.run_account(sc, so, base.to_targets(sc.index, base.blend("SPY", 0.5, sat)), costs, fp_start)
    accounts["C1t"] = base.run_account(sc, so, base.to_targets(sc.index, base.blend("SPY", 0.7, weights["S5t"])),
                                       costs, stock_start)

    coverage = []
    yahoo = inputs.yahoo_only_columns
    for p in positions:
        day = sc.index[p]
        resolved = members.get(day, set())
        with_price = {s for s in resolved if s in sc.columns and pd.notna(sc.at[day, s])}
        coverage.append({
            "signal_date": str(day.date()), "pit_members": core.member_counts.get(day, 0),
            "with_price_yahoo": len({s for s in with_price if s in yahoo}), "with_price_tiingo_filled": len(with_price),
            "with_cik": len({s for s in resolved if s in inputs.symbol_cik}),
            "eligible": len(base.eligible_at(features, sc, resolved, p)),
            **{f"valid_{n}": counts[n].get(p, 0) for n in ("F1", "F2", "F3", "P1")}})
    exit_keys = {(e["execution_date"], e["symbol"]): e for e in exits}
    held_exits = [{"account": n, **exit_keys[(t.get("date"), t.get("symbol"))], "notional": t["notional"]}
                  for n, (_, trades) in accounts.items() for t in trades
                  if t.get("action") == "SELL" and (t.get("date"), t.get("symbol")) in exit_keys]
    return SecRun(accounts, choices, str(sc.index[start_p].date()), counts, coverage, held_exits, len(events))


# --------------------------------------------------------------------------- metrics and stages


def windows_for(name: str, fp_train_start: str) -> dict[str, tuple[str, str]]:
    out = dict(STOCK_WINDOWS)
    if name in ("F1", "F2", "F3", "P1", "C3", "C4", "SPY_fp"):
        out["train"] = (fp_train_start, STOCK_WINDOWS["train"][1])
        out["full"] = (fp_train_start, STOCK_WINDOWS["full"][1])
    return out


def all_metrics(run: SecRun, rf: pd.Series, windows: tuple[str, ...]) -> pd.DataFrame:
    spy = run.accounts["SPY"][0]
    spy_r = spy["daily_return"]
    fp_start = str(run.accounts["F1"][0].index[0].date())
    rows = []
    for window in windows:
        names = [*VARIANTS, *BENCHMARKS, "SPY_fp"]
        prelim = {n: base.window_metrics(run.accounts[n if n != "SPY_fp" else "SPY"][0], spy_r, rf,
                                         *windows_for(n, fp_start)[window]) for n in names}
        empirical = float(np.nanstd([prelim[n]["daily_sharpe"] for n in VARIANTS], ddof=1))
        dispersion = max(empirical, PRIOR_SHARPE_STD)
        for n in names:
            m = base.window_metrics(run.accounts[n if n != "SPY_fp" else "SPY"][0], spy_r, rf,
                                    *windows_for(n, fp_start)[window], trials=TRIALS, sharpe_std=dispersion)
            if n not in VARIANTS:
                m["dsr"] = None
            label = VARIANTS.get(n) or BENCHMARKS.get(n) or "SPY buy-and-hold over the F/P train window"
            kind = "trial" if n in NEW else "sensitivity_trial" if n in SENSITIVITY else "benchmark"
            rows.append({"window": window, "variant": n, "description": label, "kind": kind,
                         "trial_sharpe_std_daily": dispersion, "empirical_sharpe_std_daily": empirical, **m})
    return pd.DataFrame(rows)


def evaluate_success(results: pd.DataFrame, finalists: list[str]) -> list[dict]:
    look = results[results["window"] == "second_look"].set_index("variant")
    spy = look.loc["SPY"]
    out = []
    for name in VARIANTS:
        row = look.loc[name]
        beat = row["total_return"] > spy["total_return"]
        match = (row["cagr"] >= spy["cagr"] - SUCCESS["cagr_tolerance_pp"] / 100
                 and row["max_drawdown"] >= SUCCESS["drawdown_ratio"] * spy["max_drawdown"])
        dsr_ok = pd.notna(row["dsr"]) and row["dsr"] > SUCCESS["dsr"]
        out.append({"variant": name, "finalist": name in finalists, "sensitivity": name in SENSITIVITY,
                    "beats_spy_total_return": bool(beat), "matches_spy_with_lower_drawdown": bool(match),
                    "dsr_above_0_9": bool(dsr_ok), "meets_criterion": bool((beat or match) and dsr_ok),
                    "passes": bool(name in finalists and (beat or match) and dsr_ok)})
    return out


def equity_table(run: SecRun) -> pd.DataFrame:
    return pd.DataFrame({n: f["equity"] for n, (f, _) in run.accounts.items()})


def write_common(inputs: SecInputs, run: SecRun, prefix: str) -> None:
    pd.DataFrame(inputs.tiingo_report).to_csv(OUTPUT / f"{prefix}tiingo_fill.csv", index=False)
    pd.DataFrame(inputs.cik_report).to_csv(OUTPUT / f"{prefix}cik_map.csv", index=False)
    pd.DataFrame(run.coverage).to_csv(OUTPUT / f"{prefix}coverage.csv", index=False)


def stage_dev() -> None:
    if FINALISTS.exists():
        raise SystemExit("finalists.json exists: the dev stage was run once; not re-running it.")
    started = time.monotonic()
    inputs = load_sec_inputs("dev")
    if inputs.core.stock_closes.index[-1] > DEV_END:
        raise RuntimeError("Dev inputs extend past 2022-12-30.")
    run = run_all(inputs)
    results = all_metrics(run, inputs.core.rf, ("train", "validation"))
    val = results[(results["window"] == "validation") & (results["kind"] == "trial")]
    finalists = list(val.sort_values("sharpe", ascending=False, kind="stable")["variant"].head(SUCCESS["finalists"]))
    results.to_csv(OUTPUT / "dev_results.csv", index=False, float_format="%.6g")
    write_common(inputs, run, "dev_")
    with gzip.open(DEV_EQUITY, "wt", encoding="utf-8", newline="") as fh:
        equity_table(run).to_csv(fh, float_format="%.17g")
    base.write_json(FINALISTS, {
        "created_utc": datetime.now(UTC).isoformat(), "preregistration_sha256": base.sha256_file(PREREG),
        "rule": "top 3 of F1,F2,F3,P1,C3,C4 by validation (2017-2022) excess Sharpe", "finalists": finalists,
        "choices": run.choices, "fp_start_signal": run.start_signal, "dev_equity_sha256": base.sha256_file(DEV_EQUITY),
        "validation_sharpe": dict(zip(val["variant"], val["sharpe"], strict=True)), "inputs": inputs.meta,
        "code_sha256": code_hashes(), "manifest_sha256": file_sha(MANIFEST),
        "runtime_seconds": round(time.monotonic() - started, 1)})
    print(f"Dev stage done: finalists {finalists}, satellite {run.choices['satellite']}, F/P start {run.start_signal}")


def stage_second_look() -> None:
    if not FINALISTS.exists():
        raise SystemExit("Run the dev stage first; finalists must be fixed before the second look.")
    if RESULTS.exists():
        raise SystemExit("results.csv exists: the second look is evaluated only once.")
    fixed = json.loads(FINALISTS.read_text(encoding="utf-8"))
    if fixed["preregistration_sha256"] != base.sha256_file(PREREG):
        raise SystemExit("PREREGISTRATION-ADDENDUM.md changed after the dev stage; refusing.")
    if fixed["dev_equity_sha256"] != base.sha256_file(DEV_EQUITY):
        raise SystemExit("dev_equity.csv.gz changed after the dev stage; refusing.")
    if fixed["code_sha256"] != code_hashes():
        changed = [k for k, v in code_hashes().items() if fixed["code_sha256"].get(k) != v]
        raise SystemExit(f"Code changed after the dev stage ({changed}); refusing.")
    if fixed["manifest_sha256"] != file_sha(MANIFEST):
        raise SystemExit("input_manifest.json changed after the dev stage; refusing.")
    if STARTED.exists():
        raise SystemExit("A second look was already started (second_look_started.json); it runs only once.")
    with STARTED.open("x", encoding="utf-8") as fh:
        json.dump({"started_utc": datetime.now(UTC).isoformat()}, fh)
    started = time.monotonic()
    inputs = load_sec_inputs("second-look")
    run = run_all(inputs, choices=fixed["choices"])
    dev = pd.read_csv(DEV_EQUITY, index_col=0, parse_dates=True)
    full = equity_table(run)
    present = dev.index.isin(full.index).all() and set(dev.columns) <= set(full.columns)
    if present:
        a, b = dev.to_numpy(dtype=float), full.loc[dev.index, dev.columns].to_numpy(dtype=float)
        same_nan = bool((np.isnan(a) == np.isnan(b)).all())
        finite = np.isfinite(a) & np.isfinite(b)
        max_diff = float(np.max(np.abs(b[finite] / a[finite] - 1))) if finite.any() else float("inf")
    else:
        same_nan, max_diff = False, float("inf")
    check = {"dev_dates": len(dev.index), "accounts_compared": len(dev.columns), "all_dev_dates_present": bool(present),
             "same_missing_pattern": same_nan, "max_relative_equity_difference": max_diff,
             "identical_within_1e-9": bool(present and same_nan and max_diff <= 1e-9)}
    if not check["identical_within_1e-9"]:
        base.write_json(OUTPUT / "second_look_lookahead_failure.json", check)
        raise SystemExit(f"Look-ahead check FAILED before any result was written: {check}")
    results = all_metrics(run, inputs.core.rf, ("train", "validation", "second_look", "full"))
    success = evaluate_success(results, fixed["finalists"])
    write_common(inputs, run, "")
    pd.DataFrame(run.exits or [{"account": ""}]).to_csv(OUTPUT / "delisting_exits.csv", index=False)
    with gzip.open(OUTPUT / "daily_equity.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        full.to_csv(fh, float_format="%.10g")
    cov = pd.DataFrame(run.coverage)
    cov["date"] = pd.to_datetime(cov["signal_date"])
    coverage = {}
    for window, (a, b) in STOCK_WINDOWS.items():
        part = cov[(cov["date"] >= a) & (cov["date"] <= b)]
        coverage[window] = {
            "member_months": int(part["pit_members"].sum()),
            "price_coverage_yahoo_percent": round(100 * part["with_price_yahoo"].sum() / part["pit_members"].sum(), 2),
            "price_coverage_tiingo_filled_percent": round(
                100 * part["with_price_tiingo_filled"].sum() / part["pit_members"].sum(), 2),
            "cik_coverage_percent": round(100 * part["with_cik"].sum() / part["pit_members"].sum(), 2),
            **{f"mean_valid_{n}": round(float(part[f"valid_{n}"].mean()), 1) for n in ("F1", "F2", "F3", "P1")}}
    base.write_json(OUTPUT / "summary.json", {
        "created_utc": datetime.now(UTC).isoformat(), "preregistration_sha256": fixed["preregistration_sha256"],
        "trials": {"prior": PRIOR_TRIALS, "new": len(VARIANTS), "total_for_dsr": TRIALS},
        "finalists": fixed["finalists"], "choices": fixed["choices"], "fp_start_signal": fixed["fp_start_signal"],
        "success": success, "any_finalist_pass": any(s["passes"] for s in success), "lookahead_check": check,
        "coverage": coverage, "delisting_exits_while_held": len(run.exits), "pead_events": run.pead_events,
        "inputs": inputs.meta, "runtime_seconds": round(time.monotonic() - started, 1),
        "window_note": "2023-01-03..2026-11-05 is a second look (already used once on 2026-11-09), not a holdout"})
    write_charts(full, results, fixed["finalists"])
    tmp = RESULTS.with_suffix(".tmp")
    results.to_csv(tmp, index=False, float_format="%.6g")
    tmp.replace(RESULTS)
    print(f"Second look done. Finalist passes: {[s['variant'] for s in success if s['passes']]}; {check}")


def write_charts(equity: pd.DataFrame, results: pd.DataFrame, finalists: list[str]) -> None:
    a, b = STOCK_WINDOWS["second_look"]
    look = {n: base._growth(equity[n], a, b) for n in ["SPY", *VARIANTS, "EW_PITt"]}
    dd = {n: s / s.cummax() - 1 for n, s in look.items() if n in ("SPY", *finalists)}
    fp_start = str(equity["F1"].dropna().index[0].date())
    full = {n: base._growth(equity[n], fp_start, b) for n in ["SPY", *VARIANTS, "EW_PITt"]}
    table = results[results["window"] == "second_look"][
        ["variant", "description", "total_return", "cagr", "sharpe", "sortino", "max_drawdown", "calmar",
         "turnover_per_year", "cost_drag_per_year", "information_ratio", "dsr"]]
    body = "".join("<tr>" + "".join(f"<td>{base._fmt(c, r[c])}</td>" for c in table.columns) + "</tr>"
                   for _, r in table.iterrows())
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>U.S. SEC-fundamentals research</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;max-width:1000px}}td,th{{padding:3px 8px;
border-bottom:1px solid #eee;font-size:12px;text-align:right}}td:nth-child(2){{text-align:left}}</style></head><body>
<h1>U.S. SEC-fundamentals research (second look at 2023-2026)</h1>
<p>Pre-registered addendum; finalists fixed on 2017-2022 validation: <b>{", ".join(finalists)}</b>.
2023-01-03 to 2026-11-05 was already used once (9 Nov 2026): a second look, not a holdout. Costs included.</p>
{base.svg_lines(look, "Second look: growth of $1 (2023-01-03 to 2026-11-05)", bold=finalists)}
{base.svg_lines(dd, "Second-look drawdown: SPY vs finalists", bold=finalists, percent=True)}
{base.svg_lines(full, f"Since the F/P start ({fp_start}), log scale", log=True, bold=finalists)}
<h2>Second-look table</h2><table><tr>{"".join(f"<th>{c}</th>" for c in table.columns)}</tr>{body}</table>
</body></html>"""
    (OUTPUT / "charts.html").write_text(page, encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stage", choices=("prepare", "dev", "second-look"), required=True)
    args = parser.parse_args(argv)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    {"prepare": stage_prepare, "dev": stage_dev, "second-look": stage_second_look}[args.stage]()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
