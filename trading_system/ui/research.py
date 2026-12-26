"""Read-only view models of the research artefacts in the research repository's ``honest-test/``
(``[paths] research_dir``; every view degrades to "missing" when the folder is absent).

* Forward paper tests (``india-forward``, ``india-forward-v4``, ``india-forward-lv``, ``us-forward``): the active
  version is shown
  live; superseded versions are listed as archived. Ledgers are only read.
* Backtests (``india-momentum``, ``momentum-improvements``, ``survivorship-bias``,
  ``us-strategy-research``): summary tables and equity curves, always labelled as BACKTEST.
"""

from __future__ import annotations

import html
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .cache import SnapshotCache, fingerprint
from .readonly import Issues, num, query, read_csv, read_json, read_text

MAX_POINTS = 500
FORWARD_TTL_S = 900
BACKTEST_TTL_S = 3600
BACKTEST_DIRS = ("india-momentum", "momentum-improvements", "survivorship-bias", "us-strategy-research")


@dataclass(frozen=True)
class ForwardSpec:
    key: str
    title: str
    market: str
    currency: str
    benchmark_account: str
    equity_col: str


FORWARD = (
    ForwardSpec("india-forward", "India forward paper test", "IN", "INR", "NIFTYBEES_buy_hold", "equity_inr"),
    ForwardSpec("india-forward-v4", "India V4 forward paper test (regime filter + vol target)", "IN", "INR",
                "NIFTYBEES_buy_hold", "equity_inr"),
    ForwardSpec("india-forward-lv", "India LV forward paper test (low volatility)", "IN", "INR",
                "NIFTYBEES_buy_hold", "equity_inr"),
    ForwardSpec("us-forward", "U.S. forward paper test", "US", "USD", "SPY_buy_hold", "equity_usd"),
)

ACCOUNT_LABELS = {
    "stock_momentum": "Stock momentum (top-30)",
    "etf_dual_momentum": "ETF dual momentum",
    "NIFTYBEES_buy_hold": "NIFTYBEES buy & hold (benchmark)",
    "v4_regime_voltarget": "V4 momentum + regime filter + vol target",
    "v0_control": "V0 control (current momentum rules)",
    "lv_low_volatility": "LV low-volatility factor",
    "core80_satellite20": "80% SPY + 20% momentum satellite",
    "SPY_buy_hold": "SPY buy & hold (benchmark)",
    "liquid_stock_momentum": "Liquid stock momentum",
    "liquid_stock_spy_regime": "Stock momentum + SPY regime filter",
    "RSP_buy_hold": "RSP equal-weight buy & hold",
}

BACKTEST_CAVEATS = [
    "Hypothetical results computed on historical data - nothing here was traded.",
    "Many variants were tried; the deflated Sharpe ratio (DSR) and trial counts show how much luck could explain.",
    "Costs, slippage and taxes are estimates; dividends use total-return proxies.",
    "Survivorship bias: most universes use today's listings unless marked point-in-time (PIT).",
    "Past performance does not predict future returns. Not investment advice.",
]


def label(name: str) -> str:
    return ACCOUNT_LABELS.get(name, name.replace("_", " "))


def downsample(points: list[tuple[str, float]], limit: int = MAX_POINTS) -> list[tuple[str, float]]:
    if len(points) <= limit:
        return points
    step = len(points) / (limit - 1)
    out = [points[int(i * step)] for i in range(limit - 1)]
    out.append(points[-1])
    return out


@lru_cache(maxsize=64)
def _curve_cached(path: str, mtime: float, size: int, value_col: str) -> tuple[tuple[str, float], ...]:
    rows = read_csv(Path(path))
    out = []
    for r in rows:
        v = num(r.get(value_col))
        if v is not None and r.get("date"):
            out.append((r["date"][:10], v))
    return tuple(out)


def load_curve(path: Path, value_col: str = "equity") -> list[tuple[str, float]]:
    try:
        st = path.stat()
    except OSError:
        return []
    return list(_curve_cached(str(path), st.st_mtime, st.st_size, value_col))


WideRows = tuple[tuple[str, tuple[float | None, ...]], ...]


@lru_cache(maxsize=8)
def _wide_cached(path: str, mtime: float, size: int) -> tuple[tuple[str, ...], WideRows]:
    rows = read_csv(Path(path))
    if not rows:
        return (), ()
    cols = tuple(c for c in rows[0] if c != "date")
    return cols, tuple((r["date"][:10], tuple(num(r.get(c)) for c in cols)) for r in rows)


def rebase(points: list[tuple[str, float]], base: float = 100.0,
           reference: float | None = None) -> list[tuple[str, float]]:
    """Index ``points`` to ``base``; relative to ``reference`` (e.g. starting capital) or the first value."""
    first = reference or next((v for _, v in points if v), None)
    if not first:
        return points
    return [(d, round(v / first * base, 4)) for d, v in points]


def drawdown(points: list[tuple[str, float]]) -> list[tuple[str, float]]:
    out, peak = [], None
    for d, v in points:
        peak = v if peak is None else max(peak, v)
        out.append((d, round((v / peak - 1) * 100, 4) if peak else 0.0))
    return out


def markdown_to_html(text: str) -> str:
    """Tiny, escape-first Markdown subset (headings, lists, code, bold, tables as preformatted)."""
    out: list[str] = []
    in_list = False
    for raw in text.splitlines():
        line = html.escape(raw.rstrip())
        line = re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
        line = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", line)
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            if in_list:
                out.append("</ul>")
                in_list = False
            level = min(len(m.group(1)) + 2, 6)
            out.append(f"<h{level}>{m.group(2)}</h{level}>")
            continue
        if re.match(r"^\s*[-*]\s+", line):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{re.sub(r'^\s*[-*]\s+', '', line)}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.startswith("|"):
            out.append(f"<pre class='md-table'>{line}</pre>")
        elif line.strip():
            out.append(f"<p>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


class Research:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.cache = SnapshotCache()

    def forward_fingerprint(self) -> tuple[Any, ...]:
        parts: list[Any] = []
        for spec in FORWARD:
            base = self.root / spec.key
            parts.append(fingerprint([base / "active.json", base / "superseded.json"], [base / "reports"]))
            versions = base / "versions"
            try:
                with os.scandir(versions) as it:
                    names = sorted(e.name for e in it if e.is_dir())
            except OSError:
                names = []
            parts.append(fingerprint((), [versions / n for n in names]))
        return tuple(parts)

    def backtest_fingerprint(self) -> tuple[Any, ...]:
        return fingerprint((), [self.root / k for k in BACKTEST_DIRS])

    # ------------------------------------------------------------------ forward tests

    def forward(self, issues: Issues) -> list[dict[str, Any]]:
        """Every forward ledger (cached until one of its files changes). Treat the result as read-only."""
        return self.cache.get("forward", self.forward_fingerprint(),
                              lambda iss: [self._forward_one(spec, iss) for spec in FORWARD], issues, FORWARD_TTL_S)

    def _forward_one(self, spec: ForwardSpec, issues: Issues) -> dict[str, Any]:
        base = self.root / spec.key
        out: dict[str, Any] = {"spec": spec, "exists": base.is_dir(), "path": str(base)}
        if not base.is_dir():
            return out
        active = read_json(base / "active.json", issues=issues) or {}
        active_version = active.get("version") if isinstance(active, dict) else None
        superseded = read_json(base / "superseded.json", issues=issues) or {}
        versions_dir = base / "versions"
        names = sorted(p.name for p in versions_dir.iterdir() if p.is_dir()) if versions_dir.is_dir() else []
        archived = []
        for n in names:
            if n == active_version:
                continue
            info = superseded.get(n, {}) if isinstance(superseded, dict) else {}
            archived.append({"version": n, "label": "V1 · archived", "status": info.get("status", "superseded"),
                             "superseded_by": info.get("superseded_by"), "reason": info.get("reason"),
                             "at": info.get("superseded_at_ist"), "fills": self._trade_count(versions_dir / n)})
        out["archived"] = archived
        out["active_version"] = active_version
        if not active_version:
            issues.add(spec.key, "no active version (active.json missing)")
            return out
        vdir = versions_dir / active_version
        manifest = read_json(vdir / "manifest.json", issues=issues) or {}
        state = read_json(vdir / "state.json", issues=issues) or {}
        config = manifest.get("config", {}) if isinstance(manifest, dict) else {}
        out["label"] = (config.get("version_label") or "v2").upper() + " · current"
        out["manifest"] = {"version": manifest.get("version"), "sha": manifest.get("sha256_config_and_code")
                           or manifest.get("sha256"), "rebalance": config.get("rebalance"),
                           "costs": config.get("costs"), "basis": config.get("basis"),
                           "capital": config.get("capital_inr_per_account") or config.get("initial_capital_usd")}
        daily = read_csv(vdir / "daily.csv", issues=issues)
        series: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for r in daily:
            v = num(r.get(spec.equity_col) or r.get("equity"))
            if v is not None and r.get("account"):
                series[r["account"]].append((str(r.get("date", ""))[:10], v))
        accounts = []
        st_accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
        # Returns are measured from the frozen starting capital; the first daily row is already the
        # first marked session (after the initial fills), so it is only a fallback.
        capital = num(out["manifest"]["capital"])
        starts: dict[str, float | None] = {}
        has_marks = bool(series)
        out["marked"] = has_marks
        for name, acct in st_accounts.items():
            pts = series.get(name) or []
            equity = num(acct.get("equity"), pts[-1][1] if pts else None)
            start = capital or (pts[0][1] if pts else num(acct.get("cash")))
            starts[name] = start
            high = num(acct.get("high"))
            accounts.append({
                "name": name, "label": label(name), "benchmark": name == spec.benchmark_account,
                "equity": equity, "cash": num(acct.get("cash")), "holdings": len(acct.get("units") or {}),
                # Before the first marked day the accounts are uninvested cash: no return to report yet.
                "return": (equity / start - 1) if has_marks and equity is not None and start else None,
                "drawdown": (equity / high - 1) if has_marks and equity is not None and high else None,
            })
        bench = next((a for a in accounts if a["benchmark"]), None)
        for a in accounts:
            a["excess"] = (a["return"] - bench["return"]) if bench and a["return"] is not None \
                and bench["return"] is not None and not a["benchmark"] else None
        out["accounts"] = accounts
        st = state if isinstance(state, dict) else {}
        freeze = str(st.get("freeze_date") or st.get("freeze_at_ist") or "")[:10]
        curves = {}
        for k, marked in series.items():
            ref = starts.get(k) or capital
            pts = [(freeze, ref), *marked] if ref and freeze and marked and freeze < marked[0][0] else marked
            curves[label(k)] = rebase(pts, reference=ref)
        out["series"] = curves
        pending = state.get("pending") if isinstance(state, dict) else None
        if isinstance(pending, dict):
            weights = pending.get("weights") or {}
            out["pending"] = {"signal_date": pending.get("signal_date"), "fill_date": pending.get("fill_date"),
                              "created": pending.get("created_at_ist"),
                              "targets": {label(k): sum(1 for w in (v or {}).values() if num(w, 0) or 0)
                                          for k, v in weights.items()}}
        out["start_date"] = state.get("start_date") if isinstance(state, dict) else None
        out["last_date"] = state.get("last_date") if isinstance(state, dict) else None
        trades = read_csv(vdir / "trades.csv", issues=issues)
        out["trades"] = list(reversed(trades))[:300]
        out["trade_count"] = len(trades)
        ledger = vdir / "ledger.sqlite"
        out["ledger_days"] = len(query(ledger, "SELECT date FROM days", issues=issues, source=f"{spec.key} ledger"))
        reports = sorted((base / "reports").glob("*.md"), reverse=True) if (base / "reports").is_dir() else []
        out["reports"] = [p.name for p in reports[:20]]
        if reports:
            text = read_text(reports[0], issues=issues, limit=200_000) or ""
            out["latest_report"] = {"name": reports[0].name, "html": markdown_to_html(text[:20_000])}
        return out

    @staticmethod
    def _trade_count(vdir: Path) -> int:
        rows = read_csv(vdir / "trades.csv")
        return len(rows)

    # ------------------------------------------------------------------ backtests

    def _comparison(self, rel: str, issues: Issues, keep: dict[str, str] | None = None) -> list[dict[str, Any]]:
        rows = read_csv(self.root / rel, issues=issues)
        out = []
        for r in rows:
            if keep and any(r.get(k) != v for k, v in keep.items()):
                continue
            out.append({
                "name": r.get("portfolio") or r.get("universe") or r.get("variant") or "?",
                "label": label(r.get("portfolio") or r.get("universe") or ""),
                "market": r.get("market"), "period": r.get("period"),
                "start": r.get("start_date"), "end": r.get("end_date"),
                "cagr": _pct(r.get("cagr_percent")), "total": _pct(r.get("cumulative_return_percent")),
                "vol": _pct(r.get("annualized_volatility_percent")), "sharpe": num(r.get("sharpe_ratio")),
                "max_dd": _pct(r.get("max_drawdown_percent")), "dsr": num(r.get("dsr_probability")),
                "trials": r.get("trials_tested"), "turnover": num(r.get("average_annual_one_way_turnover")),
            })
        return out

    def backtests(self, issues: Issues) -> list[dict[str, Any]]:
        """Backtest studies (static result files; cached until a file in a study folder changes)."""
        return self.cache.get("backtests", self.backtest_fingerprint(), self._backtests, issues, BACKTEST_TTL_S)

    def _backtests(self, issues: Issues) -> list[dict[str, Any]]:
        studies: list[dict[str, Any]] = []
        root = self.root

        im = root / "india-momentum"
        if im.is_dir():
            names = ["liquid_stock_momentum", "core80_satellite20", "etf_dual_momentum", "NIFTYBEES_buy_hold"]
            studies.append({
                "key": "india-momentum", "title": "India momentum (NSE)", "currency": "INR",
                "subtitle": "Total-return proxy, common period, net of estimated costs",
                "rows": self._comparison("india-momentum/comparison.csv", issues,
                                         {"basis": "total_return_proxy", "period": "common"}),
                "curves": self._curves(im, "total_return_proxy_{}_common_daily.csv", names),
                "benchmark": label("NIFTYBEES_buy_hold"),
            })
        mi = root / "momentum-improvements"
        if mi.is_dir():
            names = ["liquid_stock_momentum", "liquid_stock_spy_regime", "core80_satellite20", "etf_dual_momentum",
                     "SPY_buy_hold", "RSP_buy_hold"]
            studies.append({
                "key": "momentum-improvements", "title": "U.S. momentum improvements", "currency": "USD",
                "subtitle": "Total-return proxy, stock period, net of estimated costs",
                "rows": self._comparison("momentum-improvements/comparison.csv", issues,
                                         {"basis": "total_return_proxy", "period": "stock_period"}),
                "curves": self._curves(mi, "total_return_proxy_{}_stock_period_daily.csv", names),
                "benchmark": label("SPY_buy_hold"),
            })
        sb = root / "survivorship-bias"
        if sb.is_dir():
            curves = {}
            for fname, lab in [("in_pit_including_delisted", "IN · point-in-time incl. delisted"),
                               ("in_survivors_only_control", "IN · survivors only (biased)"),
                               ("us_pit_sp500_members", "US · point-in-time S&P 500"),
                               ("us_todays_members_control", "US · today's members (biased)")]:
                pts = load_curve(sb / f"{fname}_daily.csv")
                if pts:
                    curves[lab] = rebase(downsample(pts))
            rows = self._comparison("survivorship-bias/comparison.csv", issues)
            for r in rows:
                r["label"] = f"{r['market']} · {r['name'].replace('_', ' ')}"
            studies.append({"key": "survivorship-bias", "title": "Survivorship bias check", "currency": "",
                            "subtitle": "Same momentum rules on point-in-time vs today's universes",
                            "rows": rows, "curves": curves, "benchmark": None})
        us = root / "us-strategy-research"
        if us.is_dir():
            studies.append(self._us_research(us, issues))
        return studies

    def _curves(self, folder: Path, pattern: str, names: list[str]) -> dict[str, list[tuple[str, float]]]:
        out = {}
        for n in names:
            pts = load_curve(folder / pattern.format(n))
            if pts:
                out[label(n)] = rebase(downsample(pts))
        return out

    def _us_research(self, folder: Path, issues: Issues) -> dict[str, Any]:
        rows = read_csv(folder / "results.csv", issues=issues)
        windows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            windows[r.get("window", "?")].append({
                "name": r.get("variant"), "label": f"{r.get('variant')} · {r.get('description')}",
                "family": r.get("family"), "cagr": num(r.get("cagr")), "total": num(r.get("total_return")),
                "vol": num(r.get("volatility")), "sharpe": num(r.get("sharpe")), "max_dd": num(r.get("max_drawdown")),
                "ir": num(r.get("information_ratio")), "dsr": num(r.get("dsr")), "start": r.get("start"),
                "end": r.get("end"),
            })
        curves: dict[str, list[tuple[str, float]]] = {}
        path = folder / "daily_equity.csv.gz"
        try:
            st = path.stat()
            cols, data = _wide_cached(str(path), st.st_mtime, st.st_size)
        except OSError:
            cols, data = (), ()
        holdout = windows.get("holdout", [])
        holdout.sort(key=lambda r: -(r["cagr"] if r["cagr"] is not None else -9.0))
        start = holdout[0]["start"] if holdout else ""
        end = max((r["end"] for r in holdout if r["end"]), default="")
        names = {r["name"]: r["label"] for r in holdout}
        keep = [c for c in ("SPY", "C1", "C2", "E1", "S4", "M1") if c in cols]
        for c in keep:
            i = cols.index(c)
            pts: list[tuple[str, float]] = [
                (d, v) for d, vals in data
                if (v := vals[i]) is not None and d >= start and (not end or d <= end)
            ]
            if pts:
                curves[names.get(c, c) if c != "SPY" else "SPY buy & hold (benchmark)"] = rebase(downsample(pts))
        readme = read_text(folder / "README.md", issues=issues, limit=200_000) or ""
        answer = _first_paragraph(readme, "**Answer")
        return {"key": "us-strategy-research", "title": "U.S. strategy research (pre-registered)", "currency": "USD",
                "subtitle": "Pre-registered: train 2005-2016, validation, then a one-time holdout. "
                            "Chart: holdout period only, rebased to 100 at its start.",
                "answer": answer, "windows": dict(windows), "holdout": holdout, "curves": curves,
                "holdout_start": start or None, "benchmark": "SPY buy & hold (benchmark)",
                "rows": []}


def _first_paragraph(text: str, marker: str) -> str | None:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith(marker):
            para = []
            for ln in lines[i:]:
                if not ln.strip():
                    break
                para.append(ln.strip())
            return re.sub(r"\*\*([^*]+)\*\*", r"\1", " ".join(para)).replace("**", "")
    return None


def _pct(value: Any) -> float | None:
    v = num(value)
    return v / 100 if v is not None else None
