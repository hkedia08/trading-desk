"""Read-only OMS, paper broker, risk and derived account/KPI view builders."""

from __future__ import annotations

import tomllib
from collections import defaultdict
from datetime import date
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

from . import fmt
from .config import CURRENCY, ETF_LABELS, MARKET_NAMES, OPEN_STATUSES, iso_day
from .readonly import Issues, loads, num, query, read_json, read_jsonl


def orders(db: Path, issues: Issues, market: str) -> list[dict[str, Any]]:
    src = f"{market}/oms.sqlite"
    rows = query(db, "SELECT seq, client_order_id, strategy_id, symbol, order_json, status, broker_order_id, "
                 "filled_qty, avg_fill_price, attempts, last_error, reasons_json, created_at, updated_at "
                 "FROM orders ORDER BY seq DESC", issues=issues, source=src)
    events = query(db, "SELECT seq, client_order_id, from_status, to_status, at, detail FROM order_events "
                   "ORDER BY seq", issues=issues, source=src)
    by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in events:
        by_order[e["client_order_id"]].append(e)
    for r in rows:
        o = loads(r.pop("order_json"), {}) or {}
        r["market"] = market
        r["currency"] = (o.get("instrument") or {}).get("currency") or CURRENCY.get(market, "")
        r["side"] = o.get("side")
        q = o.get("quantity")
        r["quantity"] = num(q) if isinstance(q, str) else q  # fractional shares are JSON strings
        r["order_type"] = o.get("order_type")
        r["limit_price"] = o.get("limit_price")
        r["order_created_at"] = o.get("created_at") or r["created_at"]
        r["reasons"] = loads(r.pop("reasons_json"), []) or []
        r["events"] = by_order.get(r["client_order_id"], [])
        r["is_open"] = r["status"] in OPEN_STATUSES
        r["avg_fill_price"] = num(r.get("avg_fill_price"))
    return rows


def fills(oms_db: Path, broker_db: Path, issues: Issues, market: str) -> list[dict[str, Any]]:
    src = f"{market}/oms.sqlite"
    rows = query(oms_db,
                 "SELECT f.seq, f.client_order_id, f.broker_order_id, f.instrument_json, f.side, f.quantity, "
                 "f.price, f.fees, f.filled_at, f.realized_pnl, o.strategy_id FROM fills f LEFT JOIN orders o "
                 "ON o.client_order_id = f.client_order_id ORDER BY f.filled_at DESC, f.seq DESC",
                 issues=issues, source=src)
    broker = query(broker_db, "SELECT client_order_id, quantity, price, fee_items, filled_at FROM fills",
                   issues=issues, source=f"{market}/paper_broker.sqlite")
    fee_items: dict[tuple[str, str], Any] = {}
    for b in broker:
        fee_items[(b["client_order_id"], str(b["quantity"]))] = loads(b.get("fee_items"), {})
    for r in rows:
        inst = loads(r.pop("instrument_json"), {}) or {}
        r["market"] = market
        r["symbol"] = inst.get("symbol", "?")
        r["currency"] = inst.get("currency") or CURRENCY.get(market, "")
        r["price"] = num(r["price"], 0.0)
        r["fees"] = num(r["fees"], 0.0)
        r["realized_pnl"] = num(r["realized_pnl"], 0.0)
        r["notional"] = (r["price"] or 0.0) * (r["quantity"] or 0)
        r["fee_items"] = fee_items.get((r["client_order_id"], str(r["quantity"]))) or {}
    return rows


def reconciliations(oms_db: Path, issues: Issues, market: str, limit: int = 20) -> list[dict[str, Any]]:
    rows = query(oms_db, "SELECT seq, at, ok, report_json FROM reconciliations ORDER BY seq DESC LIMIT ?",
                 (limit,), issues=issues, source=f"{market}/oms.sqlite")
    for r in rows:
        r["report"] = loads(r.pop("report_json"), {}) or {}
    return rows


def ledger_meta(oms_db: Path, issues: Issues, market: str) -> dict[str, str]:
    rows = query(oms_db, "SELECT key, value FROM ledger_meta", issues=issues, source=f"{market}/oms.sqlite")
    return {r["key"]: r["value"] for r in rows}


def broker_meta(broker_db: Path, issues: Issues, market: str) -> dict[str, str]:
    rows = query(broker_db, "SELECT key, value FROM meta", issues=issues, source=f"{market}/paper_broker.sqlite")
    return {r["key"]: r["value"] for r in rows}


def broker_positions(broker_db: Path, issues: Issues, market: str) -> list[dict[str, Any]]:
    src = f"{market}/paper_broker.sqlite"
    rows = query(broker_db, "SELECT symbol, instrument_json, quantity, avg_cost, realized_pnl "
                 "FROM positions ORDER BY symbol", issues=issues, source=src)
    marks = {r["symbol"]: r for r in query(broker_db, "SELECT symbol, price, as_of FROM marks",
                                           issues=issues, source=src)}
    for r in rows:
        r["instrument"] = loads(r.pop("instrument_json"), {}) or {}
        r["avg_cost"] = num(r["avg_cost"], 0.0)
        r["realized_pnl"] = num(r["realized_pnl"], 0.0)
        m = marks.get(r["symbol"])
        r["mark"] = num(m["price"]) if m else None
        r["mark_as_of"] = m["as_of"] if m else None
    return rows


def ledger_positions(oms_db: Path, issues: Issues, market: str) -> list[dict[str, Any]]:
    """OMS ledger positions in the shape of :func:`broker_positions` (no marks, no realized P&L)."""
    rows = query(oms_db, "SELECT symbol, instrument_json, quantity, avg_cost FROM ledger_positions ORDER BY symbol",
                 issues=issues, source=f"{market}/oms.sqlite")
    for r in rows:
        r["instrument"] = loads(r.pop("instrument_json"), {}) or {}
        r["quantity"] = num(r["quantity"], 0.0)
        r["avg_cost"] = num(r["avg_cost"], 0.0)
        r["realized_pnl"] = 0.0
        r["mark"] = None
        r["mark_as_of"] = None
    return rows


def statements(folder: Path, issues: Issues, limit: int = 30) -> list[dict[str, Any]]:
    if not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.glob("eod_*.json"), reverse=True)[:limit]:
        data = read_json(p, issues=issues)
        if isinstance(data, dict):
            data["_file"] = p.name
            out.append(data)
    return out


def risk_state(path: Path, issues: Issues) -> dict[str, Any]:
    data = read_json(path, issues=issues)
    if not isinstance(data, dict):
        return {}
    accounts = data.get("accounts") or {}
    return next(iter(accounts.values()), {}) if isinstance(accounts, dict) else {}


def risk_audit(path: Path, issues: Issues) -> list[dict[str, Any]]:
    return read_jsonl(path, issues=issues)


@lru_cache(maxsize=8)
def risk_limits(market: str) -> dict[str, Any]:
    name = {"IN": "risk_in.toml", "US": "risk_us.toml"}.get(market)
    if not name:
        return {}
    try:
        text = resources.files("trading_system.app").joinpath("config", name).read_text(encoding="utf-8")
        return tomllib.loads(text)
    except (OSError, ValueError, ModuleNotFoundError):
        return {}


def etf_symbols(market: str, limits: dict[str, Any]) -> set[str]:
    over = (limits.get("limits") or {}).get("position_weight_overrides") or {}
    out = {k.split(":", 1)[-1] for k in over}
    out |= {"NIFTYBEES", "BANKBEES", "JUNIORBEES", "ITBEES", "PSUBNKBEES", "PHARMABEES", "MON100", "GOLDBEES",
            "LIQUIDBEES"} if market == "IN" else {"SPY", "QQQ", "IWM", "XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
                                                  "XLP", "XLRE", "XLU", "XLV", "XLY", "IEF", "TLT", "BIL"}
    return out


def open_dates(oms_db: Path, issues: Issues, market: str) -> dict[str, str]:
    """IST day each current position was opened (its quantity last rose from zero), from the OMS fills."""
    rows = query(oms_db, "SELECT instrument_json, side, quantity, filled_at FROM fills ORDER BY filled_at, seq",
                 issues=issues, source=f"{market}/oms.sqlite")
    held: dict[str, float] = defaultdict(float)
    opened: dict[str, str] = {}
    for r in rows:
        sym = (loads(r.get("instrument_json"), {}) or {}).get("symbol")
        q = num(r.get("quantity")) or 0.0
        if not sym or not q:
            continue
        before = held[sym]
        held[sym] = before + (q if str(r.get("side")).upper() == "BUY" else -q)
        if before <= 1e-9 < held[sym]:
            opened[sym] = fmt.fmt_day_iso(r.get("filled_at"))
        elif held[sym] <= 1e-9:
            opened.pop(sym, None)
    return opened


def exposure_group(market: str, symbol: str, kind: str, sectors: dict[str, str]) -> str:
    if kind == "ETF":
        return f"{symbol} · {ETF_LABELS.get(symbol, 'ETF')}"
    if market == "US":
        return sectors.get(symbol.upper(), "Stocks · sector n/a")
    return "Stocks · industry n/a"


def build_account(prod: Any, issues: Issues, market: str) -> dict[str, Any]:
    """Paper account now: cash + positions marked at the latest known price."""
    currency = CURRENCY.get(market, "")
    meta = prod.broker_meta(issues, market)
    ledger = prod.ledger_meta(issues, market)
    positions = prod.broker_positions(issues, market)
    if not meta and ledger:
        # No readable paper broker account: value the OMS ledger instead of showing its cash as the whole account.
        positions = prod.ledger_positions(issues, market)
        issues.add(f"{market}/paper_broker.sqlite",
                   "paper broker database unavailable; account valued from the OMS ledger")
    currency = meta.get("currency") or ledger.get("currency") or currency
    exists = bool(meta) or bool(ledger)
    initial = num(meta.get("initial_cash"))
    cash = num(meta.get("cash"), num(ledger.get("cash")))
    etfs = prod.etf_symbols(market)
    orders_list = prod.orders(issues, market) if exists else []
    strategy_of: dict[str, str] = {}
    for o in reversed(orders_list):  # oldest first, so the latest order wins
        strategy_of[o["symbol"]] = o["strategy_id"]
    prices = prod.latest_prices(issues, market, [p["symbol"] for p in positions])
    opened = prod.open_dates(issues, market) if exists and positions else {}
    sector_map = prod.sectors(issues, market) if positions else {}
    today = date.fromisoformat(fmt.fmt_day_iso(prod.cfg.snapshot_at or prod.now()))
    rows = []
    for p in positions:
        qty = p["quantity"] or 0
        if not qty:
            continue
        bar = prices.get(p["symbol"])
        last, as_of, src = p["mark"], p["mark_as_of"], "broker mark"
        if bar and bar["price"] is not None and (last is None or iso_day(bar["date"]) >= iso_day(as_of)):
            last, as_of, src = bar["price"], bar["date"], bar["source"]
        if last is None:
            last, src = p["avg_cost"], "avg cost (no price)"
        mv = qty * last
        kind = "ETF" if p["symbol"] in etfs else "Stock"
        since = opened.get(p["symbol"])
        try:
            held_days = (today - date.fromisoformat(since)).days if since else None
        except ValueError:
            held_days = None
        rows.append({
            "symbol": p["symbol"], "quantity": qty, "avg_cost": p["avg_cost"], "last": last, "last_as_of": as_of,
            "price_source": src, "market_value": mv, "cost_value": qty * p["avg_cost"],
            "unrealized": (last - p["avg_cost"]) * qty,
            "unrealized_pct": (last / p["avg_cost"] - 1) if p["avg_cost"] else None,
            "realized": p["realized_pnl"], "strategy": strategy_of.get(p["symbol"], "—"),
            "kind": kind, "group": prod.exposure_group(market, p["symbol"], kind, sector_map),
            "isin": p["instrument"].get("isin"), "opened": since, "days_held": held_days,
        })
    mv_total = sum(r["market_value"] for r in rows)
    equity = (cash or 0.0) + mv_total if (cash is not None or rows) else None
    for r in rows:
        r["weight"] = r["market_value"] / equity if equity else None
    rows.sort(key=lambda r: -r["market_value"])
    open_orders = [o for o in orders_list if o["is_open"]]
    return {
        "market": market, "name": MARKET_NAMES.get(market, market), "currency": currency, "exists": exists,
        "account_id": meta.get("account_id") or ledger.get("account_id"), "initial": initial, "cash": cash,
        "equity": equity, "market_value": mv_total, "positions": rows, "orders": orders_list,
        "open_orders": open_orders, "seeded_at": ledger.get("seeded_at"),
        "settled_through": ledger.get("paper_settled_through"),
        "gross": mv_total / equity if equity else None, "cash_weight": (cash or 0) / equity if equity else None,
        "unrealized": sum(r["unrealized"] for r in rows),
        "realized": sum(p["realized_pnl"] or 0 for p in positions),
    }


def build_freshness(prod: Any, market: str, acct: dict[str, Any],
                    next_run: dict[str, Any] | None = None) -> dict[str, Any]:
    """How current the prices behind the account are, against the exchange's latest completed session."""
    cal = prod._trading_calendar()
    latest = None
    ec = None
    try:
        from trading_system.core.models import Market

        ec = (getattr(cal, "calendars", None) or {}).get(Market(market))
        latest = ec.last_completed_session(prod.cfg.snapshot_at or prod.now()).isoformat() if ec is not None else None
    except Exception:
        latest = None
    positions = acct.get("positions") or []
    days = sorted(str(p.get("last_as_of") or "")[:10] for p in positions if p.get("last_as_of"))
    no_price = [p["symbol"] for p in positions if str(p.get("price_source", "")).startswith("avg cost")]
    oldest = days[0] if days else None
    behind = None
    if latest and oldest and ec is not None:
        try:
            behind = len([d for d in ec.sessions(date.fromisoformat(oldest), date.fromisoformat(latest))
                          if d.isoformat() > oldest])
        except Exception:
            behind = None
    awaiting = bool(next_run and latest and next_run.get("session_date") == latest)
    if no_price or (behind is not None and behind >= 3):
        level = "bad"
    elif latest is None or (days and behind is None):
        level = "unknown"  # no verified exchange calendar (yet): staleness was not measured
    elif behind and not (behind == 1 and awaiting):
        level = "warn"
    else:
        level = "ok"
    stale = [p["symbol"] for p in positions if latest and str(p.get("last_as_of") or "")[:10] < latest]
    return {"latest_session": latest, "oldest_price": oldest, "newest_price": days[-1] if days else None,
            "sessions_behind": behind, "awaiting_run": awaiting, "stale": stale, "no_price": no_price,
            "priced": len(days), "positions": len(positions), "level": level}


def build_summary(prod: Any, issues: Issues, market: str) -> dict[str, Any]:
    """Account + performance KPIs for one market."""
    acct = prod.account(issues, market)
    series: dict[str, list[tuple[str, float]]] = prod.equity_series(issues, market)
    portfolio: list[tuple[str, float]] = next((v for k, v in series.items() if k.startswith("portfolio")), [])
    bench_sym = prod.cfg.benchmarks.get(market)
    bench_series: list[tuple[str, float]] = series.get(f"benchmark:{bench_sym}", [])
    equity = acct["equity"]
    values = [v for _, v in portfolio]
    if equity is not None:
        values.append(equity)
    risk = prod.risk_state(issues, market)
    risk_hwm = num(risk.get("high_water_mark"))
    hwm = max([*values, *([risk_hwm] if risk_hwm is not None else [])], default=None)
    sod = num(risk.get("sod_equity"))
    day_pnl, day_basis = None, None
    if equity is not None and sod:
        day_pnl, day_basis = equity - sod, f"vs start-of-day equity ({fmt.day(risk.get('sod_day'))})"
    elif len(portfolio) >= 2:
        day_pnl, day_basis = portfolio[-1][1] - portfolio[-2][1], f"last session ({fmt.day(portfolio[-1][0])})"
    start_day = portfolio[0][0] if portfolio else iso_day(acct.get("seeded_at")) or None
    bench_ret = bench_last = bench_last_day = None
    hist: list[tuple[str, float]] = []
    if bench_sym:
        hist = prod.price_history(issues, market, bench_sym, start_day) if start_day else []
        first = bench_series[0][1] if bench_series else (hist[0][1] if hist else None)
        if hist:
            bench_last, bench_last_day = hist[-1][1], hist[-1][0]
        elif bench_series:
            bench_last, bench_last_day = bench_series[-1][1], bench_series[-1][0]
        if first and bench_last:
            bench_ret = bench_last / first - 1
    initial = acct["initial"] or (portfolio[0][1] if portfolio else None)
    ret = equity / initial - 1 if equity is not None and initial else None
    max_dd = 0.0
    peak = None
    for v in values:
        peak = v if peak is None else max(peak, v)
        if peak:
            max_dd = min(max_dd, v / peak - 1)
    return {
        **acct, "benchmark": bench_sym, "benchmark_return": bench_ret, "benchmark_last": bench_last,
        "benchmark_last_day": bench_last_day, "return": ret, "excess": (ret - bench_ret)
        if ret is not None and bench_ret is not None else None, "day_pnl": day_pnl, "day_basis": day_basis,
        "day_pct": day_pnl / sod if day_pnl is not None and sod else None, "hwm": hwm,
        "drawdown": (equity / hwm - 1) if equity is not None and hwm else None, "max_drawdown": max_dd,
        "start_day": start_day, "series": series, "risk": risk, "benchmark_history": hist if bench_sym else [],
        "last_equity_day": portfolio[-1][0] if portfolio else None,
    }
