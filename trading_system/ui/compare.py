"""Read-only comparison: the U.S. strategy on IBKR paper (sandbox) vs the built-in simulator (paper).

Both accounts run the same strategy, planner and risk configuration on the same session, but with different
capital (simulator USD 100k; IBKR free-trial paper account ~INR 10 lakh = ~USD 10.6k), so everything is
compared in **percent**: return since the IBKR account's first recorded day, per-fill slippage in basis points
of the simulator's fill price for the same (plan session, symbol, side), and holdings as weights of equity.

Sources (all opened read-only, never created): ``<state>/ops.sqlite`` (equity series, position snapshots,
runs) and ``<state>/markets/US/oms.sqlite`` (orders, fills) of each environment, plus the sandbox's
``broker_binding.json``. Used by ``python -m trading_system report --compare`` and the dashboard's
Performance page.
"""

from __future__ import annotations

import os
import statistics
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trading_system.oms.statement import plan_date_of

from .readonly import Issues, loads, num, query, read_json

UNFILLED = ("REJECTED", "CANCELLED", "EXPIRED")


@dataclass(frozen=True)
class CompareSources:
    """State directories of the simulator (paper) and the IBKR paper (sandbox) environments."""

    sim_state: Path
    ibkr_state: Path
    market: str = "US"

    def ops_db(self, side: str) -> Path:
        return self._root(side) / "ops.sqlite"

    def oms_db(self, side: str) -> Path:
        return self._root(side) / "markets" / self.market / "oms.sqlite"

    def _root(self, side: str) -> Path:
        return self.sim_state if side == "sim" else self.ibkr_state

    def fingerprint_paths(self) -> list[Path]:
        paths = [self.ops_db(s) for s in ("sim", "ibkr")] + [self.oms_db(s) for s in ("sim", "ibkr")]
        return paths + [Path(f"{p}-wal") for p in paths]


def compare_sources(settings: Any, environ: Mapping[str, str] | None = None) -> CompareSources | None:
    """Paper and sandbox state directories for the user configuration ``settings`` was loaded from."""
    from trading_system.ops.companion import user_config_file
    from trading_system.ops.config import ConfigError, load_settings

    config_file = user_config_file(settings)
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if k != "TS_CONFIG_FILE"}
    home = {"app": {"home": str(settings.paths.home)}}
    try:
        paper = load_settings("paper", config_file=config_file, environ=env, overrides=home, validate_secrets=False)
        sandbox = load_settings("sandbox", config_file=config_file, environ=env, overrides=home,
                                validate_secrets=False)
    except ConfigError:
        return None
    return CompareSources(Path(paper.paths.state_dir).resolve(), Path(sandbox.paths.state_dir).resolve())


# ---------------------------------------------------------------------------------------------- pieces


def _equity(src: CompareSources, side: str, issues: Issues | None) -> list[tuple[str, float]]:
    rows = query(src.ops_db(side), "SELECT series, as_of, value FROM equity WHERE market = ? AND series LIKE "
                 "'portfolio:%' ORDER BY as_of", (src.market,), issues=issues, source=f"{side}/ops.sqlite")
    out: dict[str, float] = {}
    for r in rows:
        v = num(r["value"])
        if v is not None and v > 0:
            out[str(r["as_of"])[:10]] = v
    return sorted(out.items())


def _value_on(points: list[tuple[str, float]], day: str) -> float | None:
    """Last value on or before ``day``."""
    best = None
    for d, v in points:
        if d <= day:
            best = v
        else:
            break
    return best


def equity_comparison(src: CompareSources, issues: Issues | None = None) -> dict[str, Any]:
    ibkr = _equity(src, "ibkr", issues)
    sim = _equity(src, "sim", issues)
    if not ibkr:
        return {"start": None, "points": [], "ibkr_return": None, "sim_return": None, "difference": None,
                "ibkr_equity": None, "sim_equity": None}
    start = ibkr[0][0]
    sim_base = _value_on(sim, start) or next((v for d, v in sim if d >= start), None)
    ibkr_base = ibkr[0][1]
    days = sorted({d for d, _ in ibkr} | {d for d, _ in sim if d >= start})
    points: list[dict[str, Any]] = []
    for d in days:
        iv, sv = _value_on(ibkr, d), _value_on(sim, d)
        points.append({"day": d, "ibkr": None if iv is None else iv / ibkr_base - 1,
                       "sim": None if sv is None or not sim_base else sv / sim_base - 1})
    ibkr_ret: float | None = points[-1]["ibkr"]
    sim_ret: float | None = points[-1]["sim"]
    diff = None if ibkr_ret is None or sim_ret is None else ibkr_ret - sim_ret
    return {"start": start, "points": points, "ibkr_return": ibkr_ret, "sim_return": sim_ret,
            "difference": diff, "ibkr_equity": ibkr[-1][1], "sim_equity": sim[-1][1] if sim else None,
            "ibkr_start_equity": ibkr_base, "sim_start_equity": sim_base}


def _fills(src: CompareSources, side: str, issues: Issues | None) -> dict[tuple[str, str, str], dict[str, float]]:
    rows = query(src.oms_db(side), "SELECT client_order_id, side, quantity, price, fees, instrument_json "
                 "FROM fills ORDER BY seq", issues=issues, source=f"{side}/oms.sqlite")
    out: dict[tuple[str, str, str], dict[str, float]] = defaultdict(lambda: {"qty": 0.0, "notional": 0.0,
                                                                              "fees": 0.0})
    for r in rows:
        planned = plan_date_of(str(r["client_order_id"]))
        qty, price = num(r["quantity"]), num(r["price"])
        if planned is None or not qty or price is None:
            continue
        symbol = (loads(r["instrument_json"], {}) or {}).get("symbol", "?")
        agg = out[(planned.isoformat(), str(symbol), str(r["side"]))]
        agg["qty"] += qty
        agg["notional"] += qty * price
        agg["fees"] += num(r["fees"], 0.0) or 0.0
    return dict(out)


def fill_comparison(src: CompareSources, issues: Issues | None = None) -> dict[str, Any]:
    """IBKR fill vs simulated fill for the same (plan session, symbol, side). Slippage > 0 = IBKR worse."""
    ibkr, sim = _fills(src, "ibkr", issues), _fills(src, "sim", issues)
    rows, unmatched = [], []
    for key in sorted(ibkr):
        plan, symbol, side = key
        i = ibkr[key]
        i_px = i["notional"] / i["qty"]
        s = sim.get(key)
        row: dict[str, Any] = {"plan_date": plan, "symbol": symbol, "side": side, "ibkr_qty": i["qty"],
                               "ibkr_price": i_px, "ibkr_notional": i["notional"],
                               "ibkr_fee_bps": i["fees"] / i["notional"] * 1e4 if i["notional"] else None}
        if s is None or not s["qty"]:
            unmatched.append(row)
            continue
        s_px = s["notional"] / s["qty"]
        sign = 1.0 if side == "BUY" else -1.0
        row.update(sim_qty=s["qty"], sim_price=s_px, slippage_bps=sign * (i_px / s_px - 1) * 1e4,
                   sim_fee_bps=s["fees"] / s["notional"] * 1e4 if s["notional"] else None)
        rows.append(row)
    slips = [r["slippage_bps"] for r in rows]
    weights = [r["ibkr_notional"] for r in rows]
    summary = {"matched": len(rows), "unmatched_ibkr": len(unmatched), "ibkr_fills": len(ibkr),
               "mean_bps": statistics.fmean(slips) if slips else None,
               "median_bps": statistics.median(slips) if slips else None,
               "weighted_bps": (sum(s * w for s, w in zip(slips, weights, strict=True)) / sum(weights)
                                if slips and sum(weights) else None),
               "worst_bps": max(slips) if slips else None}
    rows.sort(key=lambda r: (r["plan_date"], -abs(r["slippage_bps"])), reverse=False)
    return {"summary": summary, "rows": rows, "unmatched": unmatched}


def _orders(src: CompareSources, side: str, issues: Issues | None) -> list[dict[str, Any]]:
    rows = query(src.oms_db(side), "SELECT client_order_id, symbol, status, filled_qty, last_error, order_json, "
                 "updated_at FROM orders ORDER BY seq", issues=issues, source=f"{side}/oms.sqlite")
    out = []
    for r in rows:
        order = loads(r.pop("order_json"), {}) or {}
        planned = plan_date_of(str(r["client_order_id"]))
        out.append({**r, "side": order.get("side"), "quantity": num(order.get("quantity")),
                    "plan_date": planned.isoformat() if planned else None})
    return out


def rejection_comparison(src: CompareSources, issues: Issues | None = None) -> dict[str, Any]:
    ibkr = _orders(src, "ibkr", issues)
    sim = _orders(src, "sim", issues)
    rejected = [o for o in ibkr if o["status"] == "REJECTED"]
    unfilled = [o for o in ibkr if o["status"] in ("CANCELLED", "EXPIRED") and not num(o.get("filled_qty"))]
    since = min((o["plan_date"] for o in ibkr if o["plan_date"]), default=None)
    sim_rejected = [o for o in sim if o["status"] == "REJECTED" and since and (o["plan_date"] or "") >= since]
    return {"ibkr_orders": len(ibkr), "ibkr_rejected": len(rejected), "ibkr_unfilled": len(unfilled),
            "sim_rejected_since_start": len(sim_rejected),
            "rows": sorted(rejected + unfilled, key=lambda o: str(o.get("updated_at") or ""), reverse=True)}


def _holdings(src: CompareSources, side: str, issues: Issues | None) -> tuple[str | None, dict[str, float]]:
    db = src.ops_db(side)
    latest = query(db, "SELECT MAX(as_of) AS d FROM positions WHERE market = ?", (src.market,), issues=issues,
                   source=f"{side}/ops.sqlite")
    day = latest[0]["d"] if latest and latest[0].get("d") else None
    if day is None:
        return None, {}
    rows = query(db, "SELECT symbol, quantity, avg_cost, last_price, market_value FROM positions "
                 "WHERE market = ? AND as_of = ?", (src.market, day), issues=issues, source=f"{side}/ops.sqlite")
    values: dict[str, float] = {}
    for r in rows:
        mv = num(r.get("market_value"))
        if mv is None:
            qty, px = num(r.get("quantity"), 0.0) or 0.0, num(r.get("last_price")) or num(r.get("avg_cost"), 0.0)
            mv = qty * (px or 0.0)
        if mv:
            values[str(r["symbol"])] = mv
    equity = _value_on(_equity(src, side, issues), str(day)[:10])
    total = equity or sum(values.values())
    return str(day)[:10], {s: v / total for s, v in values.items()} if total else {}


def holdings_comparison(src: CompareSources, issues: Issues | None = None) -> dict[str, Any]:
    ibkr_day, ibkr = _holdings(src, "ibkr", issues)
    sim_day, sim = _holdings(src, "sim", issues)
    if ibkr_day is None or sim_day is None:  # nothing to compare until both accounts recorded holdings
        ibkr, sim = {}, {}
    rows: list[dict[str, Any]] = []
    for symbol in sorted(set(ibkr) | set(sim)):
        i, s = ibkr.get(symbol, 0.0), sim.get(symbol, 0.0)
        rows.append({"symbol": symbol, "ibkr_weight": i, "sim_weight": s, "difference": i - s,
                     "where": "both" if symbol in ibkr and symbol in sim else "IBKR only" if symbol in ibkr
                     else "simulator only"})
    rows.sort(key=lambda r: -abs(r["difference"]))
    return {"ibkr_as_of": ibkr_day, "sim_as_of": sim_day, "rows": rows,
            "both": sum(1 for r in rows if r["where"] == "both"),
            "ibkr_only": sum(1 for r in rows if r["where"] == "IBKR only"),
            "sim_only": sum(1 for r in rows if r["where"] == "simulator only"),
            "ibkr_invested": sum(ibkr.values()), "sim_invested": sum(sim.values()),
            # Half the sum of absolute weight differences: the share of equity held differently (0..1).
            "distance": sum(abs(r["difference"]) for r in rows) / 2 if rows else None}


def last_ibkr_run(src: CompareSources, issues: Issues | None = None) -> dict[str, Any] | None:
    rows = query(src.ops_db("ibkr"), "SELECT run_id, session_date, status, started_at, error, summary FROM runs "
                 "WHERE kind = 'daily' AND market = ? ORDER BY started_at DESC LIMIT 1", (src.market,),
                 issues=issues, source="ibkr/ops.sqlite")
    if not rows:
        return None
    r = rows[0]
    summary = loads(r.pop("summary"), {}) or {}
    r["reason"] = r.pop("error") or summary.get("reason") or ""
    return r


def build_comparison(src: CompareSources, issues: Issues | None = None) -> dict[str, Any]:
    binding = read_json(src.ibkr_state / "markets" / src.market / "broker_binding.json", issues=issues)
    broker = binding.get("broker") if isinstance(binding, dict) else None
    available = src.ops_db("ibkr").is_file()
    last_run = last_ibkr_run(src, issues) if available else None
    return {"market": src.market, "available": last_run is not None, "broker": broker,
            "sim_state": str(src.sim_state), "ibkr_state": str(src.ibkr_state), "last_run": last_run,
            "equity": equity_comparison(src, issues), "fills": fill_comparison(src, issues),
            "rejections": rejection_comparison(src, issues), "holdings": holdings_comparison(src, issues)}


# ---------------------------------------------------------------------------------------------- text


def _pct(v: float | None, digits: int = 2) -> str:
    return "-" if v is None else f"{v * 100:+.{digits}f}%"


def _bps(v: float | None) -> str:
    return "-" if v is None else f"{v:+.1f} bp"


def format_text(cmp: Mapping[str, Any], *, limit: int = 15) -> str:
    """Plain-text report for the CLI."""
    lines = [f"{cmp['market']} strategy: IBKR paper (sandbox, broker {cmp.get('broker') or 'not bound yet'}) vs "
             "built-in simulator (paper)", "Compared in % terms: the accounts have different capital."]
    if not cmp["available"]:
        lines.append(f"No IBKR paper run recorded yet ({cmp['ibkr_state']}): the first IBKR paper run has not "
                     "happened.")
        return "\n".join(lines)
    run = cmp.get("last_run")
    if run:
        lines.append(f"Last IBKR run: {run['status']} session {run['session_date']} at {run['started_at']}"
                     + (f" - {str(run['reason'])[:200]}" if run.get("reason") else ""))
    eq = cmp["equity"]
    lines.append("")
    lines.append(f"Equity since {eq['start'] or '-'}: IBKR {_pct(eq['ibkr_return'])}, simulator "
                 f"{_pct(eq['sim_return'])}, difference {_pct(eq['difference'])} "
                 f"(IBKR equity {eq['ibkr_equity'] or 0:,.2f} USD-equivalent; "
                 f"simulator {eq['sim_equity'] or 0:,.2f} USD)")
    f = cmp["fills"]
    s = f["summary"]
    lines.append("")
    lines.append(f"Fills: {s['ibkr_fills']} IBKR fill groups, {s['matched']} matched to a simulated fill "
                 f"(slippage mean {_bps(s['mean_bps'])}, median {_bps(s['median_bps'])}, notional-weighted "
                 f"{_bps(s['weighted_bps'])}, worst {_bps(s['worst_bps'])}; > 0 = IBKR worse), "
                 f"{s['unmatched_ibkr']} without a simulated counterpart")
    for r in f["rows"][-limit:]:
        lines.append(f"  {r['plan_date']} {r['side']:<4} {r['symbol']:<8} IBKR {r['ibkr_price']:.4f} vs sim "
                     f"{r['sim_price']:.4f}  {_bps(r['slippage_bps'])}")
    rj = cmp["rejections"]
    lines.append("")
    lines.append(f"Orders: {rj['ibkr_orders']} sent to IBKR, {rj['ibkr_rejected']} rejected, {rj['ibkr_unfilled']} "
                 f"cancelled/expired unfilled (simulator rejections in the same period: "
                 f"{rj['sim_rejected_since_start']})")
    for o in rj["rows"][:limit]:
        lines.append(f"  {o['plan_date']} {o['side'] or '?':<4} {o['symbol']:<8} {o['status']:<9} "
                     f"{str(o.get('last_error') or '')[:120]}")
    h = cmp["holdings"]
    lines.append("")
    lines.append(f"Holdings (weights of equity; IBKR {h['ibkr_as_of'] or '-'}, simulator {h['sim_as_of'] or '-'}): "
                 f"{h['both']} in both, {h['ibkr_only']} IBKR only, {h['sim_only']} simulator only; invested IBKR "
                 f"{_pct(h['ibkr_invested'], 1)} vs simulator {_pct(h['sim_invested'], 1)}; held differently "
                 f"{_pct(h['distance'], 1)} of equity")
    for r in h["rows"][:limit]:
        lines.append(f"  {r['symbol']:<8} IBKR {r['ibkr_weight'] * 100:6.2f}%  sim {r['sim_weight'] * 100:6.2f}%  "
                     f"diff {r['difference'] * 100:+6.2f} pp  ({r['where']})")
    return "\n".join(lines)
