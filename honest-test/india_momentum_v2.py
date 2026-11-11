"""India momentum v2 research round (pre-registered; see india-momentum-v2-research/PREREGISTRATION.md).

Stages (run from ``honest-test``; data must first be cached by ``india_v2_data.py``):

* ``--audit``: build the point-in-time NSE panel 2005-2026 from the cached official bhavcopies and write a
  data-quality audit only (calendar, ETF exclusions, corporate-action coverage, residual jumps, cash and
  benchmark series checks). **No strategy performance is computed.**
* default (``--run``): evaluate V0-V4 and the benchmarks exactly as pre-registered, pre-tax and after
  Indian capital-gains tax, on the holdout (A), second look (B), full period (F) and the Nifty200
  Momentum 30 fund window (C); then re-run everything on inputs truncated at the holdout end and verify
  the holdout accounts are identical (direct look-ahead check).

Research only: no production strategy, risk limit, ``var`` state or forward ledger is read or changed.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import re
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

import india_v2_data as data  # noqa: E402
from india_momentum import execute, trade_cost  # noqa: E402
from momentum_improvements import buffered_holdings  # noqa: E402
from momentum_portfolio import deflated_sharpe_ratio, monthly_signal_dates  # noqa: E402

from trading_system.core.models import Market  # noqa: E402
from trading_system.data.bse import BseCorporateActionFeed, map_to_nse  # noqa: E402
from trading_system.data.corporate_actions import SPLIT, CorporateAction  # noqa: E402
from trading_system.data.errors import DataUnavailableError  # noqa: E402
from trading_system.data.nse_archive import (  # noqa: E402
    NseBhavcopyArchive,
    adjustment_factors,
    build_nse_panel,
)
from trading_system.data.store import BarStore  # noqa: E402
from trading_system.data.symbol_changes import SymbolChangeFeed  # noqa: E402

OUTPUT = ROOT / "india-momentum-v2-research"
CAPITAL = 1_000_000.0
ANNUAL = 252
CASH = "LIQUIDBEES"                 # cash sleeve: modelled with the liquid-fund NAV, LIQUIDBEES trading costs
BENCH = "NIFTYBEES"
HOLDOUT_END = pd.Timestamp("2022-11-30")
SECOND_LOOK_START = pd.Timestamp("2022-12-01")
END = pd.Timestamp(data.END)
EARLIEST_FILL = pd.Timestamp("2006-04-03")      # cash (liquid fund NAV) history starts 2006-04-02
PRIOR_TRIALS = 101                               # honest-test/README.md: "DSR count now 101"
NEW_TRIALS = ["V0", "V1", "V2", "V3", "V4"]
TRIALS = PRIOR_TRIALS + len(NEW_TRIALS)          # 106
MIN_TRIAL_SHARPE_STD = 0.0144                    # daily, from the survivorship study (as in the U.S. rounds)
VOL_TARGET = 0.20
VOL_LOOKBACK, VOL_MIN_OBS = 126, 63
SMA_SESSIONS = 200
PARTIAL_SESSION_SHARE = 0.75
LOOKAHEAD_CUTOFFS = (pd.Timestamp("2014-12-31"), pd.Timestamp("2022-11-30"))
# Tax (current law, applied to every year; see PREREGISTRATION.md)
STCG_RATE, LTCG_RATE, LTCG_EXEMPTION, CESS, SLAB_RATE = 0.20, 0.125, 125_000.0, 0.04, 0.30
LOSS_CARRY_YEARS = 8
CRASH_WINDOWS = [
    ("2008 global financial crisis", "2008-01-01", "2009-03-31"),
    ("2009 momentum-crash rebound", "2009-03-01", "2009-06-30"),
    ("2010-11 slide", "2010-11-01", "2011-12-31"),
    ("2013 taper tantrum", "2013-05-01", "2013-09-30"),
    ("2015-16 correction", "2015-03-01", "2016-02-29"),
    ("2018-19 mid/small-cap fall", "2018-01-01", "2019-08-31"),
    ("2020 COVID crash", "2020-01-01", "2020-03-31"),
    ("2020 recovery (momentum reversal)", "2020-04-01", "2020-06-30"),
    ("2022 rate-hike drawdown", "2022-01-01", "2022-06-30"),
    ("2024-25 correction", "2024-10-01", "2025-03-31"),
]
# Securities that are not company shares but traded in EQ series before ISINs appeared in bhavcopies.
NON_COMPANY_PATTERN = re.compile(r"(BEES$|ETF$|^KOTAK(NIFTY|BKETF|PSUBK|GOLD|NV20)|^Q(NIFTY|GOLD)|^UTI(SENS|NIF|GOLD)"
                                 r"|^RELGOLD|^GOLDSHARE|^HDFCMF|^ICICI(NIFTY|SPOT|GOLD)|^IDBIGOLD|^AXISGOLD|^SBIGETS"
                                 r"|^RELBANK|^RELCNX|^INDIANIFTY|^NIF100IWIN|^M100$|^N100$|^LICNETF|^CPSE|^SETF)")


# --------------------------------------------------------------------------- utilities


def write_csv(path: Path, rows, fields=None) -> None:
    rows = list(rows)
    frame = pd.DataFrame(rows, columns=fields) if fields else pd.DataFrame(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)


def sha256_frame(frame: pd.DataFrame) -> str:
    return hashlib.sha256(pd.util.hash_pandas_object(frame, index=True).values.tobytes()).hexdigest()


def fy_start(day: pd.Timestamp) -> int:
    """Indian financial year (April-March), identified by its starting calendar year."""
    return day.year if day.month >= 4 else day.year - 1


class _Offline:
    """HTTP stand-in for the evaluation stage: everything must come from the cache."""

    def get(self, url, **_):
        raise DataUnavailableError(f"offline research run: {url} is not cached")


# --------------------------------------------------------------------------- data


@dataclass
class ResearchData:
    calendar: pd.DatetimeIndex
    raw_close: pd.DataFrame          # as traded (unadjusted)
    raw_open: pd.DataFrame
    volume: pd.DataFrame             # as traded shares
    tr_close: pd.DataFrame           # total-return proxy (splits, bonuses, dividends)
    tr_open: pd.DataFrame
    split_close: pd.DataFrame        # split/bonus-adjusted price only (for the frozen jump filter)
    split_volume: pd.DataFrame
    cash_nav: pd.Series
    regime_close: pd.Series          # NIFTYBEES split-adjusted price (Nifty 50 proxy for the SMA200 rule)
    audit: dict = field(default_factory=dict)
    bench_adv20: pd.Series | None = None
    identity: dict | None = None


def research_sessions() -> list[date]:
    negatives = data.Negatives(data.CACHE / "archive_negatives.json").data
    return [d for d in data.probe_days() if d.isoformat() not in negatives]


def load_raw(cutoff: pd.Timestamp | None = None, partial_share: float = 0.75):
    """Per-year PIT panels from cached bhavcopies -> raw fields for company shares + NIFTYBEES series."""
    store = BarStore(data.CACHE / "nse_archive.sqlite")
    archive = NseBhavcopyArchive(_Offline(), documents=store, calendars={Market.IN: data.archive_calendar()})
    changes = SymbolChangeFeed(data.CACHE / "IN", None).cached()
    sessions = [d for d in research_sessions() if cutoff is None or pd.Timestamp(d) <= cutoff]
    by_year: dict[int, list[date]] = {}
    for d in sessions:
        by_year.setdefault(d.year, []).append(d)
    fields = {"open": [], "close": [], "volume": []}
    isins: dict[str, set[str]] = {}
    non_company: set[str] = set()
    nifty_rows, renamed, duplicates, formats = [], {}, 0, {}
    from trading_system.data.nse_archive import _RenameIndex  # same canonicalisation as build_nse_panel
    renames = _RenameIndex(changes)
    try:
        for year, days in sorted(by_year.items()):
            tables = {}
            for d in days:
                try:
                    tables[d] = archive.session(d)
                except DataUnavailableError as exc:
                    raise RuntimeError(f"bhavcopy for session {d} not cached ({exc}); run india_v2_data.py "
                                       "first - refusing an incomplete panel") from exc
                fmt = archive.sources[d]["format"]
                formats[fmt] = formats.get(fmt, 0) + 1
            for d, table in tables.items():
                eq = table.loc[table["series"].isin(("EQ", "BE"))]
                odd = eq.loc[eq["isin"].ne("") & ~eq["isin"].str.startswith("INE"), "symbol"]
                non_company.update(renames.canonical(s, d) if s in renames.by_old else s for s in odd)
                row = table.loc[(table["symbol"] == BENCH) & (table["series"] == "EQ")]
                if len(row) == 1:
                    keep = ["open", "close", "volume", "traded_value", "isin"]
                    nifty_rows.append({"date": pd.Timestamp(d), **row.iloc[0][keep]})
            panel = build_nse_panel(tables, symbol_changes=changes)
            for name in fields:
                fields[name].append(panel.fields[name])
            for symbol, values in panel.isins.items():
                isins.setdefault(symbol, set()).update(values)
            for new, olds in panel.renamed.items():
                renamed.setdefault(new, set()).update(olds)
            duplicates += len(panel.duplicates)
            print(f"  panel {year}: {len(days)} sessions, {panel.close.shape[1]} securities", flush=True)
    finally:
        store.close()
    frames = {name: pd.concat(parts, axis=0).sort_index() for name, parts in fields.items()}
    # Rerun-2 data-alignment fix (disclosed): a session where most securities did not trade (DR-site live
    # session, an empty Muhurat file, the 2009-05-18 market-wide circuit halt) is not a full session and
    # would break the frozen 253-complete-closes filter for a year. Causal: compares the session's count of
    # trading securities with the median of the previous 20 sessions.
    traded = frames["close"].notna().sum(axis=1)
    baseline = traded.shift(1).rolling(20, min_periods=5).median()
    partial = traded.index[(traded < partial_share * baseline).to_numpy()]
    frames = {name: frame.drop(index=partial) for name, frame in frames.items()}
    calendar = pd.DatetimeIndex(frames["close"].index, name="date")
    if calendar.has_duplicates or not calendar.is_monotonic_increasing:
        raise ValueError("research calendar is not unique/increasing")
    nifty = pd.DataFrame(nifty_rows).set_index("date").reindex(calendar)
    return {"fields": frames, "calendar": calendar, "isins": isins, "non_company": non_company,
            "nifty": nifty, "renamed": {k: sorted(v) for k, v in renamed.items()}, "duplicates": duplicates,
            "formats": formats, "changes": changes,
            "partial_sessions_dropped": [str(d.date()) for d in partial]}


def exclusions(columns, isins, non_company) -> tuple[list[str], dict[str, str]]:
    reasons = {}
    for symbol in columns:
        if symbol in non_company:
            reasons[symbol] = "non-INE ISIN (ETF/fund unit) seen in EQ/BE series"
        elif symbol not in isins and NON_COMPANY_PATTERN.search(symbol):
            reasons[symbol] = "no ISIN in any bhavcopy and ETF/fund-style symbol"
    return [c for c in columns if c not in reasons], reasons


def candidate_union(close: pd.DataFrame, volume: pd.DataFrame, calendar) -> list[str]:
    """Every symbol that is ever in the monthly top-200 liquidity / price>=50 candidate set (exact superset)."""
    adv63 = (close * volume).rolling(63, min_periods=63).mean()
    union: set[str] = set()
    for position in monthly_signal_dates(calendar):
        day = calendar[position]
        price, adv = close.loc[day], adv63.loc[day]
        ok = adv.loc[price.ge(50) & adv.notna()].sort_values(ascending=False, kind="stable").head(200)
        union.update(ok.index)
    return sorted(union)


def liquid_fund_nav(calendar: pd.DatetimeIndex) -> tuple[pd.Series, dict]:
    nav = data.fund_nav("NIPPON_LIQUID_GROWTH")
    ratio = nav / nav.shift(1)
    rebases = []
    for day, value in ratio[(ratio > 1.5) | (ratio < 0.67)].items():
        power = round(math.log10(value))
        if power == 0 or abs(value / 10 ** power - 1) > 0.01:
            raise ValueError(f"liquid fund NAV jump {value:.4f} on {day.date()} is not a face-value rebase")
        nav.loc[nav.index < day] *= 10 ** power
        rebases.append({"date": str(day.date()), "factor": 10 ** power})
    on_calendar = nav.reindex(nav.index.union(calendar)).ffill().reindex(calendar)
    last_seen = pd.Series(nav.index, index=nav.index).reindex(nav.index.union(calendar)).ffill().reindex(calendar)
    stale = (calendar - pd.DatetimeIndex(last_seen)).days
    return on_calendar, {"rebases": rebases, "first_nav": str(nav.index[0].date()),
                         "max_staleness_days_after_first_fill": int(stale[calendar >= EARLIEST_FILL].max())}


STANDARD_RATIOS = (1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0, 60.0, 100.0)
MIN_INFERRED_RATIO = 1.45
TIGHT_TOLERANCE, LOOSE_TOLERANCE = 1.03, 1.12     # 1.5 (1:2 bonus) needs 3%; larger ratios 12%


def infer_splits(close: pd.DataFrame, open_: pd.DataFrame, applied: list[dict]) -> list[CorporateAction]:
    """Unrecorded split/bonus candidates from the ex-date opening gap (pre-registered §4a).

    A day qualifies when prev close / open >= 1.45, the nearest standard split/bonus ratio (including
    combined split + bonus ratios such as 15) is within 3% (ratio 1.5) or 12% (larger ratios), and no BSE
    split/bonus was applied to that symbol within 5 sessions. Indian price bands make opening gaps of this
    size from genuine news very rare; real crashes usually open near the previous close and fall intraday.
    """
    done = {(a["symbol"], a["trading_day"]) for a in applied if a["kind"] == SPLIT}
    ratio = close.shift(1) / open_.where(open_ > 0, close)
    out = []
    for i, j in np.argwhere((ratio >= MIN_INFERRED_RATIO).to_numpy()):
        symbol, day = close.columns[j], close.index[i]
        observed = float(ratio.iat[i, j])
        best = min(STANDARD_RATIOS, key=lambda r: abs(math.log(observed / r)))
        tolerance = TIGHT_TOLERANCE if best < 1.8 else LOOSE_TOLERANCE
        if abs(math.log(observed / best)) > math.log(tolerance):
            continue
        near = close.index[max(0, i - 5): i + 6]
        if any((symbol, str(d.date())) in done for d in near):
            continue
        out.append(CorporateAction(symbol, day.date(), SPLIT, best, f"inferred:open-gap {observed:.3f}"))
    return out


def yahoo_residual_splits(split_close: pd.DataFrame, *, offline: bool) -> list[CorporateAction]:
    """Residual jumps (> +50% / < -45% close to close) confirmed as splits/bonuses by Yahoo (pre-registered §4a).

    Applied only when Yahoo reports a split/bonus for the symbol within 5 calendar days whose ratio matches
    the observed close ratio within 15%. Yahoo is a second, independent corporate-action source.
    """
    rets = split_close.pct_change(fill_method=None)
    hits = np.argwhere(((rets > 0.5) | (rets < -0.45)).to_numpy())
    if not len(hits):
        return []
    events = data.yahoo_split_events({split_close.columns[j] for _, j in hits}, offline=offline)
    out = []
    for i, j in hits:
        symbol, day = split_close.columns[j], split_close.index[i]
        observed = float(split_close.iat[i - 1, j] / split_close.iat[i, j])
        for event in events.get(symbol) or []:
            if abs((event["date"] - day).days) <= 5 and abs(math.log(observed / event["ratio"])) <= math.log(1.15):
                out.append(CorporateAction(symbol, day.date(), SPLIT, event["ratio"],
                                           f"yahoo:{event['date'].date()} observed {observed:.3f}"))
                break
    return out


def build_data(cutoff: pd.Timestamp | None = None, *, verbose: bool = True,
               identity: dict | None = None, offline: bool = True, infer: bool = True,
               partial_share: float = 0.75) -> ResearchData:
    """``identity`` (ISINs and non-company symbols, static identifiers) lets a truncated run reuse the full
    run's security identification so the look-ahead check isolates price/actions information."""
    started = time.monotonic()
    raw = load_raw(cutoff, partial_share)
    if identity is not None:
        raw["isins"], raw["non_company"] = identity["isins"], identity["non_company"]
    calendar = raw["calendar"]
    close, open_, volume = (raw["fields"][k] for k in ("close", "open", "volume"))
    companies, excluded = exclusions(close.columns, raw["isins"], raw["non_company"])
    union = candidate_union(close[companies], volume[companies], calendar)
    close, open_, volume = close[union].copy(), open_[union].copy(), volume[union].copy()
    nifty = raw["nifty"]
    bse = BseCorporateActionFeed(data.CACHE / "IN" / "bse", None)
    years = range(data.DATA_START.year, (cutoff or END).year + 1)
    actions = [a for a in bse.actions(years) if cutoff is None or pd.Timestamp(a.ex_date) <= cutoff]
    nse_isins = {s: raw["isins"].get(s, set()) for s in union}
    nifty_isins = identity["nifty_isin"] if identity is not None else {i for i in nifty["isin"].dropna() if i}
    nse_isins[BENCH] = nifty_isins
    scrips = bse.scrips()
    mapped = map_to_nse(actions, scrips, nse_isins)
    bse_stock_actions = [a for a in mapped.actions if a.symbol != BENCH]
    first_pass = adjustment_factors(close, open_, bse_stock_actions, include_dividends=False)
    inferred = infer_splits(close, open_, first_pass.applied) if infer else []
    second_pass = adjustment_factors(close, open_, bse_stock_actions + inferred, include_dividends=False)
    yahoo_confirmed = yahoo_residual_splits(close * second_pass.factor, offline=offline) if infer else []
    inferred = inferred + yahoo_confirmed
    stock_actions = bse_stock_actions + inferred
    tr = adjustment_factors(close, open_, stock_actions, include_dividends=True)
    split = adjustment_factors(close, open_, stock_actions, include_dividends=False)
    bench_frame = pd.DataFrame({BENCH: nifty["close"]})
    bench_open = pd.DataFrame({BENCH: nifty["open"]})
    bench_actions = [a for a in mapped.actions if a.symbol == BENCH]
    bench_first = adjustment_factors(bench_frame, bench_open, bench_actions, include_dividends=False)
    bench_actions += infer_splits(bench_frame, bench_open, bench_first.applied)
    bench_tr = adjustment_factors(bench_frame, bench_open, bench_actions, include_dividends=True)
    bench_split = adjustment_factors(bench_frame, bench_open, bench_actions, include_dividends=False)
    cash_nav, cash_audit = liquid_fund_nav(calendar)
    tr_close = close * tr.factor
    tr_open = open_ * tr.factor
    tr_close[BENCH] = nifty["close"] * bench_tr.factor[BENCH]
    # NIFTYBEES opening prints are unreliable (pre-registered §4a): fill the benchmark at the official VWAP.
    vwap = (nifty["traded_value"] / nifty["volume"]).where(nifty["volume"] > 0)
    tr_open[BENCH] = vwap * bench_tr.factor[BENCH]
    tr_close[CASH] = cash_nav
    tr_open[CASH] = cash_nav.shift(1)   # review fix: today's NAV is unknown at the open
    split_close = close * split.factor
    regime = nifty["close"] * bench_split.factor[BENCH]
    rets = split_close.pct_change(fill_method=None)
    residual = int(((rets > 0.5) | (rets < -0.45)).sum().sum())
    band = int(((rets < -0.45) & (rets >= -0.6)).sum().sum())
    audit = {
        "cutoff": None if cutoff is None else str(cutoff.date()),
        "sessions": len(calendar), "first_session": str(calendar[0].date()), "last_session": str(calendar[-1].date()),
        "sessions_per_year": {str(k): int(v) for k, v in pd.Series(calendar.year).value_counts().sort_index().items()},
        "weekend_sessions": [str(d.date()) for d in calendar if d.weekday() >= 5],
        "archive_formats": raw["formats"], "securities_seen": int(raw["fields"]["close"].shape[1]),
        "excluded_non_company": excluded, "candidate_union": len(union),
        "partial_sessions_dropped": raw["partial_sessions_dropped"],
        "renamed_series_merged": len(raw["renamed"]), "duplicate_rows_dropped": raw["duplicates"],
        "corporate_actions": {"bse_rows": len(actions), "scrip_master_rows": len(scrips),
                              "mapped": len(mapped.actions), "unmapped": len(mapped.unmapped),
                              "inferred_splits": len(inferred),
                              "inferred_by_year": pd.Series([str(a.ex_date.year) for a in inferred])
                              .value_counts().sort_index().to_dict(),
                              "applied_tr": len(tr.applied), "rejected_tr": len(tr.rejected),
                              "applied_by_year": pd.Series([a["ex_date"][:4] for a in tr.applied if a["kind"] == SPLIT])
                              .value_counts().sort_index().to_dict(),
                              "benchmark_actions": [a.__dict__ | {"ex_date": str(a.ex_date)} for a in bench_actions],
                              "benchmark_applied": bench_tr.applied, "benchmark_rejected": bench_tr.rejected},
        "residual_split_adjusted_jumps_gt50_or_lt_minus45": residual,
        "residual_jumps_between_minus45_and_minus60_not_caught_by_frozen_filter": band,
        "nifty_missing_closes_after_first_fill": int(nifty["close"][calendar >= EARLIEST_FILL].isna().sum()),
        "cash": cash_audit, "runtime_seconds": round(time.monotonic() - started, 1),
    }
    result = ResearchData(calendar, close, open_, volume, tr_close, tr_open, split_close, volume / split.factor,
                          cash_nav, regime, audit,
                          (nifty["close"] * nifty["volume"]).rolling(20, min_periods=20).mean())
    result.audit["_rejected"] = tr.rejected
    result.audit["_unmapped"] = mapped.unmapped
    result.audit["_inferred"] = [{"symbol": a.symbol, "ex_date": str(a.ex_date), "ratio": a.value,
                                  "source": a.source,
                                  "applied": any(r["symbol"] == a.symbol and r["ex_date"] == str(a.ex_date)
                                                 for r in split.applied)} for a in inferred]
    result.identity = {"isins": raw["isins"], "non_company": raw["non_company"], "nifty_isin": nifty_isins}
    result.audit["_band_jumps"] = [{"date": str(calendar[i].date()), "symbol": split_close.columns[j],
                                    "return": float(rets.iat[i, j])}
                                   for i, j in np.argwhere(((rets < -0.45) | (rets > 0.5)).to_numpy())]
    if verbose:
        print(f"  data built: {len(calendar)} sessions, {len(union)} candidate symbols, "
              f"{len(tr.applied)} adjustments ({audit['runtime_seconds']}s)", flush=True)
    return result

# --------------------------------------------------------------------------- tax (Indian equity capital gains)


class TaxBook:
    """FIFO lots and per-financial-year realized gains under current Indian law (see PREREGISTRATION.md).

    Listed equity / equity ETFs: short term (held <= 12 months) 20%, long term 12.5% above INR 1.25 lakh per
    financial year, plus 4% cess. Short-term losses offset short- or long-term gains, long-term losses only
    long-term gains; unabsorbed losses carry forward 8 financial years. The cash sleeve (liquid fund /
    LIQUIDBEES) is taxed at the 30% slab rate + cess on realized gains, without set-off.
    Transaction costs other than STT adjust cost / sale consideration (STT is not deductible).
    """

    def __init__(self) -> None:
        self.lots: dict[str, deque] = {}
        self.realized: dict[int, dict[str, float]] = {}
        self.carry: list[list] = []          # [fy, kind ('st'|'lt'), remaining loss > 0]
        self.settled: set[int] = set()
        self.holding_days: list[tuple[float, float]] = []   # (days held, cost basis) of realized equity lots
        self.history: list[dict] = []

    def _bucket(self, fy: int) -> dict[str, float]:
        return self.realized.setdefault(fy, {"st": 0.0, "lt": 0.0, "slab": 0.0})

    def buy(self, symbol: str, quantity: float, unit_cost: float, day: pd.Timestamp) -> None:
        if quantity > 0:
            self.lots.setdefault(symbol, deque()).append([quantity, unit_cost, day])

    def sell(self, symbol: str, quantity: float, unit_proceeds: float, day: pd.Timestamp) -> None:
        remaining, lots = quantity, self.lots.get(symbol, deque())
        bucket = self._bucket(fy_start(day))
        while remaining > 1e-12:
            if not lots:
                if remaining > 1e-6 * max(quantity, 1.0):
                    raise ValueError(f"selling {remaining} more {symbol} than held lots")
                break
            lot = lots[0]
            used = min(lot[0], remaining)
            gain = used * (unit_proceeds - lot[1])
            if symbol == CASH:
                bucket["slab"] += gain
            else:
                long_term = day > lot[2] + pd.DateOffset(months=12)
                bucket["lt" if long_term else "st"] += gain
                self.holding_days.append(((day - lot[2]).days, used * lot[1]))
            lot[0] -= used
            remaining -= used
            if lot[0] <= 1e-12:
                lots.popleft()

    def apply_fills(self, fills: list[dict], day: pd.Timestamp) -> None:
        for row in fills:
            if row.get("action") not in ("BUY", "SELL"):
                continue
            deductible = row["cost_total"] - row["cost_stt"]
            if row["action"] == "BUY":
                self.buy(row["symbol"], row["quantity"], (row["notional"] + deductible) / row["quantity"], day)
            else:
                self.sell(row["symbol"], row["quantity"], (row["notional"] - deductible) / row["quantity"], day)

    def settle(self, fy: int) -> float:
        bucket = self._bucket(fy)
        st, lt = bucket["st"], bucket["lt"]
        st_loss, lt_loss = max(-st, 0.0), max(-lt, 0.0)
        st, lt = max(st, 0.0), max(lt, 0.0)
        off = min(st_loss, lt)              # short-term loss may also absorb long-term gains
        lt, st_loss = lt - off, st_loss - off
        self.carry = [c for c in self.carry if fy - c[0] <= LOSS_CARRY_YEARS and c[2] > 1e-9]
        for entry in sorted(self.carry, key=lambda c: c[0]):
            if entry[1] == "st":
                off = min(entry[2], st)
                st, entry[2] = st - off, entry[2] - off
            off = min(entry[2], lt)
            lt, entry[2] = lt - off, entry[2] - off
        if st_loss > 0:
            self.carry.append([fy, "st", st_loss])
        if lt_loss > 0:
            self.carry.append([fy, "lt", lt_loss])
        equity_tax = (st * STCG_RATE + max(lt - LTCG_EXEMPTION, 0.0) * LTCG_RATE) * (1 + CESS)
        slab_tax = max(bucket["slab"], 0.0) * SLAB_RATE * (1 + CESS)
        self.settled.add(fy)
        self.history.append({"financial_year_start": fy, "realized_short_term": bucket["st"],
                             "realized_long_term": bucket["lt"], "realized_cash_sleeve": bucket["slab"],
                             "taxable_short_term": st, "taxable_long_term_before_exemption": lt,
                             "tax": equity_tax + slab_tax})
        return equity_tax + slab_tax

    def due_before(self, day: pd.Timestamp) -> float:
        """Settle every financial year that ended before ``day`` and has not been settled."""
        current = fy_start(day)
        return sum(self.settle(fy) for fy in sorted(self.realized) if fy < current and fy not in self.settled)

    def average_holding_days(self) -> float | None:
        if not self.holding_days:
            return None
        days, weights = np.array(self.holding_days).T
        return float(np.average(days, weights=weights)) if weights.sum() > 0 else None


# --------------------------------------------------------------------------- signals and variants


def stock_features(d: ResearchData) -> dict[str, pd.DataFrame]:
    """The frozen rule's inputs, point in time: as-traded price/turnover filters, adjusted momentum/vol."""
    stocks = d.raw_close.columns
    tr = d.tr_close[stocks]
    value = d.raw_close * d.volume
    split_ret = d.split_close.pct_change(fill_method=None)
    tr_ret = tr.pct_change(fill_method=None)
    events = split_ret.gt(.5) | split_ret.lt(-.6) | tr_ret.gt(.5) | tr_ret.lt(-.6)
    return {
        "price": d.raw_close, "momentum": tr.shift(21) / tr.shift(252) - 1,
        "vol63": tr_ret.rolling(63, min_periods=63).std() * math.sqrt(ANNUAL),
        "adv63": value.rolling(63, min_periods=63).mean(),
        "adv20": value.rolling(20, min_periods=20).mean(),
        "complete": tr.notna().rolling(253, min_periods=253).sum().eq(253),
        "jump": events.astype(float).rolling(253, min_periods=253).sum().gt(0),
    }


def v0_signals(d: ResearchData, f) -> list[dict]:
    """Monthly buffered top-30 (buffer 60) states, one continuous history from the first fill >= 2006-04-03."""
    from india_momentum import stock_rank
    calendar, out, previous = d.calendar, [], []
    for position in monthly_signal_dates(calendar):
        if position + 1 >= len(calendar) or calendar[position + 1] < EARLIEST_FILL:
            continue
        day = calendar[position]
        ranking, stage = stock_rank(f, day)
        previous = buffered_holdings(ranking, previous, count=30, buffer_rank=60)
        out.append({"position": position + 1, "signal_date": day, "holdings": list(previous), "stage": stage})
    return out


def regime_off(regime_close: pd.Series, day: pd.Timestamp, *, max_stale_sessions: int = 5) -> bool:
    history = regime_close.loc[:day]
    if history.iloc[-max_stale_sessions:].isna().all():
        raise ValueError(f"no NIFTYBEES close within {max_stale_sessions} sessions of {day.date()}; "
                         "refusing to guess the regime")
    closes = history.dropna()
    if len(closes) < SMA_SESSIONS:
        raise ValueError(f"fewer than {SMA_SESSIONS} NIFTYBEES closes before {day.date()}")
    return bool(closes.iloc[-1] < closes.iloc[-SMA_SESSIONS:].mean())


def vol_exposure(shadow_returns: pd.Series, day: pd.Timestamp) -> tuple[float, float | None]:
    window = shadow_returns.loc[:day].dropna().iloc[-VOL_LOOKBACK:]
    if len(window) < VOL_MIN_OBS:
        return 1.0, None
    vol = float(window.std(ddof=1) * math.sqrt(ANNUAL))
    return (min(1.0, VOL_TARGET / vol) if vol > 0 else 1.0), vol


def variant_targets(name: str, signals: list[dict], f, d: ResearchData, shadow_returns: pd.Series | None):
    targets, log = {}, []
    for s in signals:
        day, holdings = s["signal_date"], s["holdings"]
        weights = {sym: 1 / 30 for sym in holdings}
        info = {"signal_date": str(day.date()), "holdings": len(holdings)}
        if name == "V3":
            inv = {sym: 1 / float(f["vol63"].at[day, sym]) for sym in holdings}
            total = sum(inv.values())
            weights = {sym: v / total * len(holdings) / 30 for sym, v in inv.items()}
        if name in ("V1", "V4"):
            off = regime_off(d.regime_close, day)
            info["risk_off"] = off
            if off:
                weights = {CASH: 1.0}
        if name in ("V2", "V4") and CASH not in weights:
            exposure, vol = vol_exposure(shadow_returns, day)
            info.update(exposure=exposure, trailing_vol=vol)
            weights = {sym: w * exposure for sym, w in weights.items()}
            if exposure < 1:
                weights[CASH] = 1 - exposure
        if any(not np.isfinite(w) or w < 0 for w in weights.values()) or sum(weights.values()) > 1 + 1e-9:
            raise ValueError(f"{name} invalid weights on {day.date()}")
        targets[s["position"]] = {"signal_date": day, "weights": weights}
        log.append(info)
    return targets, log


# --------------------------------------------------------------------------- accounts


def run_account(closes: pd.DataFrame, opens: pd.DataFrame, adv20: pd.DataFrame, targets: dict,
                start: pd.Timestamp, end: pd.Timestamp, *, taxed: bool, rebalance: bool = True) -> dict:
    """One cash-funded long-only account; frozen ``india_momentum.execute`` fills/costs; optional tax drag.

    ``rebalance=False`` executes only the first target (buy-and-hold benchmark).
    """
    calendar = closes.index
    positions = [p for p in sorted(targets) if start <= calendar[p] <= end]
    if not positions:
        raise ValueError(f"no executable target between {start.date()} and {end.date()}")
    if not rebalance:
        usable = [p for p in positions
                  if all(np.isfinite(opens.at[calendar[p], s]) for s in targets[p]["weights"])]
        positions = usable[:1]
    first, last = positions[0], int(calendar.searchsorted(end, side="right")) - 1
    todo = set(positions)
    cash, units, marks, book = CAPITAL, {}, {}, TaxBook()
    last_traded: dict[str, pd.Timestamp] = {}
    daily, trades, taxes, high = [], [], [], CAPITAL
    for position in range(first, last + 1):
        day = calendar[position]
        fee = turnover = tax = 0.0
        if position in todo:
            target = targets[position]
            if target["signal_date"] != calendar[position - 1]:
                raise ValueError("target must use the previous completed session close")
            if taxed:
                tax = book.due_before(day)
                cash -= tax
                if tax:
                    taxes.append({"date": str(day.date()), "tax": tax})
            cash, units, fee, turnover, fills = execute(cash, units, target["weights"], opens.loc[day].to_dict(),
                                                        marks, adv20.iloc[position - 1].to_dict())
            book.apply_fills(fills, day)
            trades.extend({"date": str(day.date()), **row} for row in fills)
        value, stale = 0.0, 0
        for symbol, quantity in units.items():
            close = closes.at[day, symbol]
            if np.isfinite(close):
                last_traded[symbol] = day
            else:
                close, stale = marks.get(symbol, np.nan), stale + 1
            if not np.isfinite(close):
                raise ValueError(f"missing holding mark {symbol} {day.date()}")
            marks[symbol] = float(close)
            value += quantity * close
        equity = cash + value
        if equity <= 0:
            raise ValueError("equity invariant failed")
        high = max(high, equity)
        sleeve = units.get(CASH, 0.0) * marks.get(CASH, 0.0)
        daily.append({"date": day, "equity": equity, "cash": cash, "exposure": (value - sleeve) / equity,
                      "fee": fee, "turnover": turnover, "tax_paid": tax, "holdings": len(units),
                      "stale_marks": stale})
    day = calendar[last]
    exit_costs = 0.0
    liquidation = []
    for symbol, quantity in units.items():
        if quantity <= 1e-12:
            continue
        notional = quantity * marks[symbol]
        liq = adv20.iloc[last].get(symbol, np.nan)
        from india_momentum import security_kind
        kind = security_kind(symbol)
        costs = trade_cost(notional, "SELL", kind, 0.0 if kind == "stock" and not np.isfinite(liq) else liq, symbol)
        exit_costs += costs["total"]
        liquidation.append({"action": "SELL", "symbol": symbol, "quantity": quantity, "notional": notional,
                            "cost_total": costs["total"], "cost_stt": costs["stt"]})
    stale_cutoff = calendar[max(last - 20, 0)]
    stale_value = sum(q * marks[s] for s, q in units.items()
                      if s != CASH and q > 1e-12 and last_traded.get(s, calendar[first]) < stale_cutoff)
    final_book = book
    if taxed:
        final_book.apply_fills(liquidation, day)
        exit_tax = sum(final_book.settle(fy) for fy in sorted(final_book.realized) if fy not in final_book.settled)
    else:
        exit_tax = 0.0
    equity = daily[-1]["equity"]
    return {"daily": pd.DataFrame(daily).set_index("date"), "trades": trades, "taxes_paid": taxes,
            "tax_history": final_book.history, "exit_costs": exit_costs, "exit_tax": exit_tax,
            "liquidation_value": equity - exit_costs - exit_tax if taxed else equity,
            "average_holding_days": book.average_holding_days(),
            "costs": float(sum(r.get("estimated_fee", 0.0) for r in trades if r.get("action") in ("BUY", "SELL"))),
            "turnover": float(sum(r["turnover"] for r in daily)), "start": calendar[first], "end": day,
            "stale_value": stale_value}


def fund_account(nav: pd.Series, calendar: pd.DatetimeIndex, start: pd.Timestamp, end: pd.Timestamp,
                 *, taxed: bool, prior_nav_entry: bool = False) -> dict:
    """Buy-and-hold of a mutual fund at the fill date's NAV (TER inside NAV; no load; 0.001% STT at exit).

    ``prior_nav_entry`` buys at the previous session's NAV instead (close-to-close convention, sensitivity)."""
    days = calendar[(calendar >= start) & (calendar <= end)]
    on_cal = nav.reindex(nav.index.union(calendar)).ffill().reindex(days)
    first_nav = nav.loc[:days[0]]
    if first_nav.empty or (days[0] - first_nav.index[-1]).days > 4:
        raise ValueError(f"no fund NAV near {days[0].date()}")
    entry = on_cal.iloc[0]
    if prior_nav_entry:
        previous = calendar[calendar.searchsorted(days[0]) - 1]
        entry = float(nav.loc[:previous].iloc[-1])
    units = CAPITAL / entry
    equity = units * on_cal
    daily = pd.DataFrame({"equity": equity, "cash": 0.0, "exposure": 1.0, "fee": 0.0, "turnover": 0.0,
                          "tax_paid": 0.0, "holdings": 1, "stale_marks": 0})
    daily.iloc[0, daily.columns.get_loc("turnover")] = 1.0
    final = float(equity.iloc[-1])
    stt = final * 0.00001
    tax = 0.0
    if taxed:
        book = TaxBook()
        book.buy("FUND", units, entry, days[0])
        book.sell("FUND", units, final / units, days[-1])   # STT not deductible
        tax = sum(book.settle(fy) for fy in sorted(book.realized))
    return {"daily": daily, "trades": [], "taxes_paid": [], "tax_history": [], "exit_costs": stt,
            "exit_tax": tax, "liquidation_value": final - stt - tax if taxed else final,
            "average_holding_days": float((days[-1] - days[0]).days), "costs": 0.0, "turnover": 1.0,
            "start": days[0], "end": days[-1], "stale_value": 0.0}


# --------------------------------------------------------------------------- metrics


def metrics(account: dict, cash_nav: pd.Series, *, trials: int = 1, dispersion: float | None = None) -> dict:
    daily = account["daily"]
    equity = daily["equity"]
    returns = equity.pct_change()
    returns.iloc[0] = equity.iloc[0] / CAPITAL - 1
    cash_ret = cash_nav.pct_change().reindex(equity.index).fillna(0.0)
    excess = returns - cash_ret
    years = max((account["end"] - account["start"]).days + 1, 1) / 365.25
    final = account["liquidation_value"]
    peak = equity.cummax().clip(lower=CAPITAL)
    drawdown = equity / peak - 1
    max_dd = float(drawdown.min())
    cagr = (final / CAPITAL) ** (1 / years) - 1
    base = pd.concat([pd.Series([CAPITAL]), equity.reset_index(drop=True)], ignore_index=True)
    rolling = (base / base.shift(ANNUAL) - 1).dropna()
    std = float(excess.std(ddof=1))
    dsr = deflated_sharpe_ratio(excess.to_numpy(), trials, dispersion) if trials > 1 else None
    return {
        "start": str(account["start"].date()), "end": str(account["end"].date()), "sessions": len(equity),
        "final_value": final, "total_return_percent": (final / CAPITAL - 1) * 100, "cagr_percent": cagr * 100,
        "volatility_percent": float(returns.std(ddof=1) * math.sqrt(ANNUAL) * 100),
        "sharpe_excess_cash": float(excess.mean() / std * math.sqrt(ANNUAL)) if std else 0.0,
        "max_drawdown_percent": max_dd * 100,
        "calmar": cagr / abs(max_dd) if max_dd < 0 else None,
        "worst_12m_return_percent": float(rolling.min() * 100) if len(rolling) else None,
        "turnover_per_year": account["turnover"] / years, "costs_inr": account["costs"],
        "taxes_paid_inr": float(sum(t["tax"] for t in account["taxes_paid"])),
        "exit_costs_inr": account["exit_costs"], "exit_tax_inr": account["exit_tax"],
        "average_holding_days": account["average_holding_days"],
        "stale_positions_percent_of_final": account.get("stale_value", 0.0) / equity.iloc[-1] * 100,
        "average_equity_exposure_percent": float(daily["exposure"].mean() * 100),
        "dsr": None if dsr is None else dsr["deflated_sharpe_probability"],
        "daily_excess_sharpe": float(excess.mean() / std) if std else 0.0,
    }


def crash_rows(account: dict, label: str) -> list[dict]:
    equity = account["daily"]["equity"]
    rows = []
    for name, begin, end in CRASH_WINDOWS:
        begin, end = pd.Timestamp(begin), pd.Timestamp(end)
        if equity.index[0] >= begin or equity.index[-1] < end:
            continue
        before = equity.loc[:begin - pd.Timedelta(days=1)].iloc[-1]
        inside = equity.loc[begin:end]
        path = pd.concat([pd.Series([before]), inside.reset_index(drop=True)], ignore_index=True)
        rows.append({"account": label, "window": name, "start": str(begin.date()), "end": str(end.date()),
                     "return_percent": (inside.iloc[-1] / before - 1) * 100,
                     "max_drawdown_percent": float((path / path.cummax() - 1).min() * 100)})
    return rows


# --------------------------------------------------------------------------- orchestration

VARIANTS = ("V0", "V1", "V2", "V3", "V4")
VARIANT_NAMES = {"V0": "baseline (frozen production rule)", "V1": "Nifty SMA200 regime filter -> cash",
                 "V2": "20% vol-targeted exposure", "V3": "inverse-volatility weights",
                 "V4": "regime filter + vol target (V1+V2)"}


def windows_for(d: ResearchData, fund_first: pd.Timestamp | None, cutoff: pd.Timestamp | None):
    if cutoff is not None:
        return {"A_holdout": (EARLIEST_FILL, cutoff)}
    out = {"A_holdout": (EARLIEST_FILL, HOLDOUT_END), "B_second_look": (SECOND_LOOK_START, END),
           "F_full": (EARLIEST_FILL, END)}
    if fund_first is not None:
        out["C_momentum30_fund"] = (fund_first, END)
    return out


def prepare(d: ResearchData, end: pd.Timestamp):
    f = stock_features(d)
    signals = v0_signals(d, f)
    adv20 = f["adv20"].copy()
    adv20[BENCH] = d.bench_adv20
    adv20[CASH] = np.nan
    t0, log0 = variant_targets("V0", signals, f, d, None)
    shadow = run_account(d.tr_close, d.tr_open, adv20, t0, EARLIEST_FILL, end, taxed=False)
    shadow_returns = shadow["daily"]["equity"].pct_change()
    targets, logs = {"V0": t0}, {"V0": log0}
    for name in VARIANTS[1:]:
        targets[name], logs[name] = variant_targets(name, signals, f, d, shadow_returns)
    bench = {s["position"]: {"signal_date": s["signal_date"], "weights": {BENCH: 1.0}} for s in signals}
    return f, signals, adv20, targets, logs, bench, shadow


def evaluate(d: ResearchData, windows: dict, fund_nav: pd.Series | None) -> dict:
    end = max(w[1] for w in windows.values())
    _f, signals, adv20, targets, logs, bench, shadow = prepare(d, end)
    accounts = {}
    for wname, (start, wend) in windows.items():
        for taxed in (False, True):
            basis = "after_tax" if taxed else "pre_tax"
            for name in VARIANTS:
                accounts[(wname, name, basis)] = run_account(d.tr_close, d.tr_open, adv20, targets[name],
                                                             start, wend, taxed=taxed)
            accounts[(wname, "NIFTYBEES buy-and-hold", basis)] = run_account(
                d.tr_close, d.tr_open, adv20, bench, start, wend, taxed=taxed, rebalance=False)
            if fund_nav is not None and start >= fund_nav.index[0]:
                first_fill = accounts[(wname, "V0", basis)]["start"]
                accounts[(wname, "UTI Nifty200 Momentum 30 index fund (direct)", basis)] = fund_account(
                    fund_nav, d.calendar, first_fill, wend, taxed=taxed)
                accounts[(wname, "UTI Momentum 30 fund, entry at prior-session NAV (sensitivity)", basis)] = \
                    fund_account(fund_nav, d.calendar, first_fill, wend, taxed=taxed, prior_nav_entry=True)
    return {"accounts": accounts, "logs": logs, "signals": signals, "shadow": shadow}


def decide(table: pd.DataFrame) -> dict:
    """The pre-registered decision rule (PREREGISTRATION.md, section 'Decision rule')."""
    def row(window, account, basis):
        hit = table[(table.window == window) & (table.account == account) & (table.basis == basis)]
        return hit.iloc[0]
    out = {}
    v0a, v0a_tax = row("A_holdout", "V0", "pre_tax"), row("A_holdout", "V0", "after_tax")
    v0b, v0b_tax = row("B_second_look", "V0", "pre_tax"), row("B_second_look", "V0", "after_tax")
    for name in VARIANTS[1:]:
        a, a_tax = row("A_holdout", name, "pre_tax"), row("A_holdout", name, "after_tax")
        b, b_tax = row("B_second_look", name, "pre_tax"), row("B_second_look", name, "after_tax")
        checks = {
            "a_after_tax_calmar_ge_1.25x_V0": bool(a_tax.calmar is not None and v0a_tax.calmar is not None
                                                  and a_tax.calmar >= 1.25 * v0a_tax.calmar),
            "b_max_dd_10pp_shallower_than_V0": bool(a.max_drawdown_percent >= v0a.max_drawdown_percent + 10),
            "c_after_tax_cagr_ge_V0_minus_1pp": bool(a_tax.cagr_percent >= v0a_tax.cagr_percent - 1),
            "d_dsr_ge_0.90": bool(a.dsr is not None and a.dsr >= 0.90),
        }
        consistency = {
            "e1_second_look_max_dd_not_worse_than_V0_by_2pp": bool(b.max_drawdown_percent
                                                                   >= v0b.max_drawdown_percent - 2),
            "e2_second_look_after_tax_cagr_ge_V0_minus_3pp": bool(b_tax.cagr_percent >= v0b_tax.cagr_percent - 3),
        }
        holdout_pass = all(checks.values())
        verdict = ("PASS" if holdout_pass and all(consistency.values())
                   else "INCONCLUSIVE (holdout pass, second look fails)" if holdout_pass else "FAIL")
        out[name] = {"holdout_checks": checks, "second_look_checks": consistency, "verdict": verdict}
    passing = [n for n, v in out.items() if v["verdict"] == "PASS"]
    best = max(passing, key=lambda n: row("A_holdout", n, "after_tax").calmar) if passing else None
    return {"variants": out, "recommended_variant": best}


def benchmark_answer(table: pd.DataFrame) -> dict:
    """Pre-registered: 'beats the Momentum 30 fund' = higher after-tax CAGR AND higher after-tax Calmar (window C)."""
    sub = table[(table.window == "C_momentum30_fund") & (table.basis == "after_tax")].set_index("account")
    fund = "UTI Nifty200 Momentum 30 index fund (direct)"
    if fund not in sub.index:
        return {"status": "fund window unavailable"}
    out = {}
    for name in VARIANTS:
        out[name] = {"after_tax_cagr_minus_fund_pp": sub.at[name, "cagr_percent"] - sub.at[fund, "cagr_percent"],
                     "after_tax_calmar": sub.at[name, "calmar"], "fund_after_tax_calmar": sub.at[fund, "calmar"],
                     "beats_fund": bool(sub.at[name, "cagr_percent"] > sub.at[fund, "cagr_percent"]
                                        and (sub.at[name, "calmar"] or -1e9) > (sub.at[fund, "calmar"] or -1e9))}
    return out


def tabulate(result: dict, cash_nav: pd.Series) -> tuple[pd.DataFrame, dict]:
    accounts = result["accounts"]
    dispersion = {}
    for (wname, name, basis), acct in accounts.items():
        if basis == "pre_tax" and name in VARIANTS:
            m = metrics(acct, cash_nav)
            dispersion.setdefault(wname, []).append(m["daily_excess_sharpe"])
    dispersion = {w: max(float(np.std(v, ddof=1)), MIN_TRIAL_SHARPE_STD) for w, v in dispersion.items()}
    rows = []
    for (wname, name, basis), acct in accounts.items():
        is_variant = name in VARIANTS
        m = metrics(acct, cash_nav, trials=TRIALS if is_variant and basis == "pre_tax" else 1,
                    dispersion=dispersion[wname] if is_variant else None)
        rows.append({"window": wname, "account": name, "basis": basis, **m})
    return pd.DataFrame(rows), dispersion


def regime_crosscheck(d: ResearchData) -> dict:
    nsei = data.yahoo_nsei()
    agree = total = 0
    for position in monthly_signal_dates(d.calendar):
        day = d.calendar[position]
        if day < EARLIEST_FILL:
            continue
        history = nsei.loc[:day]
        if len(history) < SMA_SESSIONS or (day - history.index[-1]).days > 3:
            continue
        yahoo_off = bool(history.iloc[-1] < history.iloc[-SMA_SESSIONS:].mean())
        total += 1
        agree += int(yahoo_off == regime_off(d.regime_close, day))
    return {"months_compared": total, "agreement_percent": 100 * agree / total if total else None,
            "source": "Yahoo ^NSEI price index (from 2007-09-17) vs official-bhavcopy NIFTYBEES"}


def momentum30_references(calendar: pd.DatetimeIndex, start: pd.Timestamp, end: pd.Timestamp) -> list[dict]:
    """Official NSE Momentum 30 price index and a labelled TRI estimate (zero-cost references, window C)."""
    from trading_system.data.nifty_indices import estimate_total_return_index
    try:
        snaps = data.index_history(_Offline())
    except Exception as exc:
        return [{"error": f"{type(exc).__name__}: {exc}"}]
    frame = snaps["frames"].get("NIFTY200 MOMENTUM 30")
    if frame is None or frame.empty:
        return [{"error": "no cached Momentum 30 snapshots"}]
    out = []
    for label, series in (("Nifty200 Momentum 30 price index (official, reference)", frame["close"]),
                          ("Nifty200 Momentum 30 TRI estimate (price + published yield)",
                           estimate_total_return_index(frame["close"], frame["div_yield"]))):
        s = series.loc[:end]
        before = s.loc[:start - pd.Timedelta(days=1)]
        if before.empty:
            out.append({"account": label, "error": "series starts after the window"})
            continue
        path = pd.concat([before.iloc[-1:], s.loc[start:]])
        equity = path / path.iloc[0] * CAPITAL
        dd = float((equity / equity.cummax() - 1).min() * 100)
        years = (path.index[-1] - path.index[0]).days / 365.25
        cagr = (equity.iloc[-1] / CAPITAL) ** (1 / years) - 1
        out.append({"account": label, "start": str(path.index[0].date()), "end": str(path.index[-1].date()),
                    "total_return_percent": (equity.iloc[-1] / CAPITAL - 1) * 100, "cagr_percent": cagr * 100,
                    "max_drawdown_percent": dd, "calmar": cagr * 100 / abs(dd) if dd < 0 else None,
                    "missing_snapshots": len(snaps["unavailable"])})
    return out


def lookahead_check(full: dict, truncated: dict, cutoff: pd.Timestamp) -> dict:
    """Holdout accounts and monthly variant decisions from inputs truncated at ``cutoff`` must equal the
    full run's up to ``cutoff`` (fail closed if nothing was compared)."""
    worst, compared, problems = 0.0, 0, []
    for key, acct in truncated["accounts"].items():
        if key[0] != "A_holdout":
            continue
        ref = full["accounts"][key]["daily"]["equity"].loc[:cutoff]
        got = acct["daily"]["equity"]
        if not ref.index.equals(got.index):
            problems.append(f"{key}: different dates")
            continue
        worst = max(worst, float((got / ref - 1).abs().max()))
        compared += 1
    decisions = 0
    for name, rows in truncated["logs"].items():
        ref_rows = {r["signal_date"]: r for r in full["logs"][name]}
        for row in rows:
            other = ref_rows.get(row["signal_date"])
            same = other is not None and all(
                (isinstance(v, float) and isinstance(other.get(k), float) and abs(v - other[k]) <= 1e-9)
                or v == other.get(k) for k, v in row.items())
            if not same:
                problems.append(f"{name} {row['signal_date']}: decision differs")
            decisions += 1
    return {"cutoff": str(cutoff.date()), "passed": compared > 0 and decisions > 0 and not problems
            and worst < 1e-8, "accounts_compared": compared, "monthly_decisions_compared": decisions,
            "max_relative_difference": worst, "problems": problems[:20]}


def git_head() -> str:
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,  # noqa: S607
                              check=True).stdout.strip()
    except Exception:
        return "unknown"


def audit_stage() -> None:
    d = build_data(offline=False)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    audit = {k: v for k, v in d.audit.items() if not k.startswith("_")}
    audit["regime_crosscheck"] = regime_crosscheck(d)
    gap_inferred = [r for r in d.audit["_inferred"] if r["source"].startswith("inferred")]
    events = data.yahoo_split_events({r["symbol"] for r in gap_inferred}, offline=False)
    status = {"confirmed": 0, "no_yahoo_event_nearby": 0, "no_yahoo_history": 0}
    for r in gap_inferred:
        found = events.get(r["symbol"])
        if found is None:
            r["yahoo"] = "no_yahoo_history"
        else:
            day = pd.Timestamp(r["ex_date"])
            near = [e for e in found if abs((e["date"] - day).days) <= 5]
            match = [e for e in near if abs(math.log(e["ratio"] / r["ratio"])) <= math.log(1.15)]
            r["yahoo"] = (f"confirmed ratio {match[0]['ratio']:.3f}" if match
                          else f"event nearby, different ratio {near[0]['ratio']:.3f}" if near
                          else "no_yahoo_event_nearby")
        key = r["yahoo"].split(" ratio")[0].replace("event nearby, different", "event_nearby_different_ratio")
        status[key] = status.get(key, 0) + 1
    audit["open_gap_inference_vs_yahoo"] = status
    bench_fill_vs_close = (d.tr_open[BENCH] / d.tr_close[BENCH] - 1).abs()
    audit["niftybees_vwap_fill_vs_close"] = {"median_abs_percent": float(bench_fill_vs_close.median() * 100),
                                             "max_abs_percent": float(bench_fill_vs_close.max() * 100),
                                             "days_over_2_percent": int((bench_fill_vs_close > 0.02).sum())}
    fund = data.fund_nav("UTI_N200M30_DIRECT")
    audit["momentum30_fund"] = {"first_nav": str(fund.index[0].date()), "last_nav": str(fund.index[-1].date()),
                                "navs": len(fund)}
    (OUTPUT / "data_audit.json").write_text(json.dumps(audit, indent=2, default=str), "utf-8")
    write_csv(OUTPUT / "audit_rejected_adjustments.csv", d.audit["_rejected"])
    write_csv(OUTPUT / "audit_unmapped_actions.csv", d.audit["_unmapped"])
    write_csv(OUTPUT / "audit_residual_jumps.csv", d.audit["_band_jumps"])
    write_csv(OUTPUT / "audit_inferred_splits.csv", d.audit["_inferred"])
    write_csv(OUTPUT / "audit_excluded_non_company.csv",
              [{"symbol": s, "reason": r} for s, r in sorted(d.audit["excluded_non_company"].items())])
    print(json.dumps({k: v for k, v in audit.items() if k != "excluded_non_company"}, indent=1, default=str)[:6000])


def run_stage() -> None:
    started = time.monotonic()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    log_path = OUTPUT / "run_log.json"
    run_log = json.loads(log_path.read_text("utf-8")) if log_path.exists() else []
    code_sha = hashlib.sha256((ROOT / "india_momentum_v2.py").read_bytes()).hexdigest()
    run_log.append({"started_utc": datetime.now(UTC).isoformat(), "git_head": git_head(), "code_sha256": code_sha})
    d = build_data()
    fund = data.fund_nav("UTI_N200M30_DIRECT")
    fund_first = d.calendar[d.calendar.searchsorted(fund.index[0])]
    signal_after = [p + 1 for p in monthly_signal_dates(d.calendar) if d.calendar[p + 1 if p + 1 < len(d.calendar)
                                                                                    else p] >= fund_first]
    fund_fill = d.calendar[min(signal_after)]
    windows = windows_for(d, fund_fill, None)
    full = evaluate(d, windows, fund)
    table, dispersion = tabulate(full, d.cash_nav)
    checks = []
    for cutoff in LOOKAHEAD_CUTOFFS:
        print(f"  look-ahead check: inputs truncated at {cutoff.date()}", flush=True)
        dt = build_data(cutoff, verbose=False, identity=d.identity)
        checks.append(lookahead_check(full, evaluate(dt, windows_for(dt, None, cutoff), None), cutoff))
        del dt
    check = {"passed": all(c["passed"] for c in checks), "cutoffs": checks}
    sensitivity = []
    for label, kwargs in (("BSE corporate actions only (no inferred splits)", {"infer": False}),
                          ("partial-session threshold 25% (keeps 2009-05-18)", {"partial_share": 0.25})):
        print(f"  sensitivity: {label}", flush=True)
        ds = build_data(verbose=False, **kwargs)
        sens = evaluate(ds, {"A_holdout": (EARLIEST_FILL, HOLDOUT_END)}, None)
        stable, _ = tabulate(sens, ds.cash_nav)
        sensitivity.extend({"sensitivity": label, **row} for row in stable.to_dict("records"))
        del ds
    decision = decide(table)
    answer = benchmark_answer(table)
    references = momentum30_references(d.calendar, fund_fill, END)
    crashes = []
    for (wname, name, basis), acct in full["accounts"].items():
        if wname == "F_full" and basis == "pre_tax":
            crashes.extend(crash_rows(acct, name))
    annual = []
    for (wname, name, basis), acct in full["accounts"].items():
        if wname == "F_full":
            eq = acct["daily"]["equity"]
            yearly = pd.concat([pd.Series([CAPITAL], index=[eq.index[0] - pd.Timedelta(days=1)]), eq])
            yearly = yearly.groupby(yearly.index.year).last()
            prev = yearly.shift(1)
            prev.iloc[0] = CAPITAL
            for year, value in (yearly / prev - 1).items():
                if year >= eq.index[0].year:
                    annual.append({"account": name, "basis": basis, "year": int(year), "return_percent": value * 100})
    taxes = []
    for (wname, name, basis), acct in full["accounts"].items():
        if basis == "after_tax" and wname == "F_full":
            taxes.extend({"account": name, **r} for r in acct["tax_history"])
    signals_log = [{"variant": v, **row} for v, rows in full["logs"].items() for row in rows]
    equity = pd.DataFrame({f"{w}|{n}|{b}": a["daily"]["equity"] for (w, n, b), a in full["accounts"].items()})
    table.to_csv(OUTPUT / "results.csv", index=False)
    write_csv(OUTPUT / "crash_windows.csv", crashes)
    write_csv(OUTPUT / "annual_returns.csv", annual)
    write_csv(OUTPUT / "tax_years.csv", taxes)
    write_csv(OUTPUT / "signals_log.csv", signals_log)
    write_csv(OUTPUT / "momentum30_index_references.csv", references)
    write_csv(OUTPUT / "sensitivity_holdout.csv", sensitivity)
    with gzip.open(OUTPUT / "daily_equity.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        equity.to_csv(fh)
    summary = {
        "generated_utc": datetime.now(UTC).isoformat(), "git_head": git_head(), "code_sha256": code_sha,
        "trials": {"prior": PRIOR_TRIALS, "new": NEW_TRIALS, "total": TRIALS},
        "dsr_trial_sharpe_dispersion_daily": dispersion, "windows": {k: [str(a.date()), str(b.date())]
                                                                      for k, (a, b) in windows.items()},
        "decision": decision, "beats_momentum30_fund": answer, "lookahead_check": check,
        "data_audit": {k: v for k, v in d.audit.items() if not k.startswith("_") and k != "excluded_non_company"},
        "regime_crosscheck": regime_crosscheck(d),
        "vol_target_shadow_account": "V0 pre-tax full-period account (2006-04 onward), trailing 126 sessions",
        "runtime_seconds": round(time.monotonic() - started, 1),
    }
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2, default=str), "utf-8")
    run_log[-1].update(finished_utc=datetime.now(UTC).isoformat(), lookahead_passed=check["passed"])
    log_path.write_text(json.dumps(run_log, indent=2), "utf-8")
    if not check["passed"]:
        raise SystemExit(f"look-ahead check FAILED: {check}")
    show = table[table.window.isin(["A_holdout", "B_second_look", "C_momentum30_fund"])]
    print(show[["window", "account", "basis", "cagr_percent", "max_drawdown_percent", "calmar", "sharpe_excess_cash",
                "dsr"]].to_string(index=False))
    print(json.dumps({"decision": decision, "lookahead": check}, indent=1, default=str))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--audit", action="store_true", help="data-quality audit only (no performance)")
    args = ap.parse_args()
    if args.audit:
        audit_stage()
    else:
        if not (OUTPUT / "PREREGISTRATION.md").exists():
            raise SystemExit("PREREGISTRATION.md missing: refusing to evaluate variants")
        run_stage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
