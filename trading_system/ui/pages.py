"""Page view models: plain dicts consumed by the Jinja templates (and the JSON API)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from typing import Any

from . import fmt
from .production import FINAL_STATUSES, OPEN_STATUSES, ORDER_STATUSES, Production
from .readonly import Issues, num, read_json
from .research import BACKTEST_CAVEATS, Research, drawdown, rebase

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
ROW_LIMIT = 500  # newest rows rendered per orders/fills table; counts and totals cover every matching row


def _with_now(points: list[tuple[str, float]], day: str | None, value: float | None) -> list[tuple[str, float]]:
    pts = list(points)
    if day and value is not None:
        if pts and pts[-1][0] == day:
            pts[-1] = (day, value)
        elif not pts or pts[-1][0] < day:
            pts.append((day, value))
    return pts


def monthly_returns(points: list[tuple[str, float]]) -> dict[str, Any]:
    """Calendar-month returns from an equity series: {years, data: [[month_idx, year_idx, pct]]}."""
    month_end: dict[tuple[int, int], float] = {}
    first: tuple[tuple[int, int], float] | None = None
    for d, v in points:
        try:
            dt = date.fromisoformat(d[:10])
        except ValueError:
            continue
        key = (dt.year, dt.month)
        if first is None:
            first = (key, v)
        month_end[key] = v
    if not month_end or first is None:
        return {"years": [], "data": []}
    keys = sorted(month_end)
    years = sorted({y for y, _ in keys})
    data = []
    prev = first[1]
    for k in keys:
        val = month_end[k]
        if prev:
            data.append([k[1] - 1, years.index(k[0]), round((val / prev - 1) * 100, 3)])
        prev = val
    return {"years": [str(y) for y in years], "months": MONTHS, "data": data}


class Pages:
    def __init__(self, prod: Production, research: Research) -> None:
        self.prod = prod
        self.research = research

    @property
    def cfg(self) -> Any:
        return self.prod.cfg

    def fingerprint(self, key: str) -> tuple[Any, ...]:
        """Inputs of a page: its cached view model is rebuilt as soon as any of these files changes."""
        if key == "lab":
            return ("lab-v3",)
        if key == "research":
            return self.research.forward_fingerprint(), self.research.backtest_fingerprint()
        # Calendar readiness is part of the key: a page built before the background calendar load finished
        # (no session/staleness data) is rebuilt as soon as the calendar is available.
        fp = (self.prod.state_fingerprint(), self.prod.calendar_ready())
        return (fp, self.research.forward_fingerprint()) if key == "overview" else (fp,)

    def chrome(self, issues: Issues) -> dict[str, Any]:
        """Header data shared by every page (kill switch, health, next runs, exchange sessions)."""
        hb = self.prod.heartbeat(issues)
        return {"kill_switch": self.prod.kill_switch(issues), "health": hb,
                "next_runs": self.prod.next_runs(issues, hb), "sessions": self.prod.market_sessions(),
                "environment": self.cfg.environment,
                "mode": self.cfg.mode, "markets": list(self.cfg.markets), "now": self.prod.now().isoformat(),
                "refresh_seconds": self.cfg.refresh_seconds,
                "state_dir": self.cfg.state_label or str(self.cfg.state_dir),
                "research_dir": self.cfg.research_label
                or (str(self.cfg.research_dir) if self.cfg.research_dir.is_dir() else "—")}

    # ------------------------------------------------------------------ shared pieces

    def _curves(self, issues: Issues, market: str, s: dict[str, Any]) -> tuple[list[tuple[str, float]],
                                                                                list[tuple[str, float]], int]:
        """(account equity at the latest marked session, benchmark closes, recorded points)."""
        port: list[tuple[str, float]] = next((v for k, v in s["series"].items() if k.startswith("portfolio")), [])
        recorded = len(port)
        marked = s.get("settled_through") or s.get("last_equity_day")
        priced = max((str(p["last_as_of"])[:10] for p in s.get("positions", []) if p.get("last_as_of")),
                     default=None)
        # The live valuation is dated by its newest price: a later quote must never overwrite a recorded day.
        marked = max((str(d)[:10] for d in (marked, priced) if d), default=None)
        port = _with_now(port, marked, s["equity"]) if s["exists"] else port
        bench_sym = s["benchmark"]
        bench = s.get("benchmark_history") or [] if port and s.get("start_day") == port[0][0] else []
        if not bench:
            bench = self.prod.price_history(issues, market, bench_sym, port[0][0]) if port and bench_sym else []
        if not bench:
            bench = s["series"].get(f"benchmark:{bench_sym}", [])
        return port, bench, recorded

    @staticmethod
    def _treemap(positions: list[dict[str, Any]], currency: str) -> dict[str, Any]:
        return {"type": "treemap", "currency": currency, "data": [
            {"name": p["symbol"], "value": round(p["market_value"], 2), "weight": p["weight"],
             "pnl": p["unrealized"], "pnl_pct": p["unrealized_pct"], "group": p.get("group") or p["kind"]}
            for p in positions if p["market_value"] > 0]}

    @staticmethod
    def concentration(positions: list[dict[str, Any]]) -> dict[str, Any]:
        weights = sorted((p["weight"] or 0.0 for p in positions), reverse=True)
        hhi = sum(w * w for w in weights)
        return {"top1": weights[0] if weights else None, "top5": sum(weights[:5]) if weights else None,
                "top10": sum(weights[:10]) if weights else None, "hhi": hhi if weights else None,
                "effective_n": (sum(weights) ** 2 / hhi) if hhi else None, "count": len(weights)}

    @staticmethod
    def exposure_groups(acct: dict[str, Any]) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for p in acct["positions"]:
            g = groups.setdefault(p.get("group") or p["kind"], {"name": p.get("group") or p["kind"], "kind": p["kind"],
                                                                  "weight": 0.0, "value": 0.0, "pnl": 0.0, "n": 0})
            g["weight"] += p["weight"] or 0.0
            g["value"] += p["market_value"]
            g["pnl"] += p["unrealized"]
            g["n"] += 1
        out = sorted(groups.values(), key=lambda g: -g["weight"])
        if acct.get("cash_weight") is not None:
            out.append({"name": "Cash", "kind": "Cash", "weight": acct["cash_weight"], "value": acct["cash"] or 0.0,
                        "pnl": 0.0, "n": 0})
        return out

    def _runs_timeline(self, runs: list[dict[str, Any]]) -> dict[str, Any]:
        pts = []
        for r in runs:
            lane = r["market"] or r["kind"] or "?"
            pts.append({"t": r["started_at"], "lane": lane, "status": r["status"], "run_id": r["run_id"],
                        "dur": round(r["duration_s"], 1) if r["duration_s"] is not None else None,
                        "label": f"{lane} {r['kind']} · session {r['session_date'] or '—'}",
                        "pending": r["data_pending"]})
        lanes = sorted({p["lane"] for p in pts}, key=lambda x: (x not in self.cfg.markets, x))
        return {"type": "timeline", "lanes": lanes, "points": pts}

    # ------------------------------------------------------------------ desk (overview)

    def overview(self, issues: Issues) -> dict[str, Any]:
        markets = []
        charts: dict[str, Any] = {}
        runs = self.prod.runs(issues, limit=120)
        next_runs = self.prod.next_runs(issues)
        blotter: list[dict[str, Any]] = []
        for m in self.cfg.markets:
            s = self.prod.summary(issues, m)
            port, bench, _ = self._curves(issues, m, s)
            series = []
            if port:
                series.append({"name": "Portfolio", "data": rebase(port)})
            if bench:
                series.append({"name": f"{s['benchmark']} (benchmark)", "data": rebase(bench)})
            charts[f"ov-{m}"] = {"type": "line", "series": series, "y": "index", "compact": True}
            dds = [{"name": "Portfolio", "data": drawdown(port)}] if port else []
            if bench:
                dds.append({"name": s["benchmark"], "data": drawdown(bench)})
            charts[f"uw-{m}"] = {"type": "line", "series": dds, "y": "pct", "area": True, "compact": True}
            charts[f"tm-{m}"] = {**self._treemap(s["positions"], s["currency"]), "labelMin": 0.04}
            limits = self._limit_usage(m, s, s["risk"], self.prod.risk_limits(m))
            s["gauges"] = [lim for lim in limits if lim["kind"] in ("pct", "floor")]
            s["concentration"] = self.concentration(s["positions"])
            s["freshness"] = self.prod.freshness(issues, m, s, next_runs.get(m))
            s["last_run"] = next((r for r in runs if r["market"] == m and r["kind"] == "daily"), None)
            today = fmt.fmt_day_iso(self.cfg.snapshot_at or self.prod.now())
            s["filled_today"] = sum(1 for o in s["orders"] if o["status"] == "FILLED"
                                    and fmt.fmt_day_iso(o["updated_at"]) == today)
            s["order_count"] = len(s["orders"])
            blotter += [{k: o.get(k) for k in ("market", "client_order_id", "strategy_id", "symbol", "side", "quantity",
                                               "status", "filled_qty", "avg_fill_price", "currency", "updated_at",
                                               "order_created_at", "is_open", "last_error")}
                        for o in s["orders"][:40]]
            s["top"] = s["positions"][:10]
            for key in ("series", "benchmark_history"):
                s.pop(key, None)
            s["orders"] = []
            s["positions"] = []
            markets.append(s)
        blotter.sort(key=lambda o: str(o.get("updated_at") or ""), reverse=True)
        charts["runs-tl"] = self._runs_timeline(runs[:80])
        forward = self.research.forward(issues)
        for f in forward:
            if f.get("series"):
                charts[f"fw-{f['spec'].key}"] = {"type": "line", "y": "index", "compact": True, "mini": True,
                                                  "series": [{"name": k, "data": v} for k, v in f["series"].items()]}
        alerts = self.prod.events(issues, limit=12, min_severity="WARNING")
        return {"markets": markets, "charts": charts, "alerts": alerts,
                "recent_runs": runs[:8], "blotter": blotter[:18], "forward": forward,
                "maintenance": self.prod.maintenance(issues),
                "run_counts": dict(Counter(r["status"] for r in runs[:60]))}

    # ------------------------------------------------------------------ positions

    def positions(self, issues: Issues) -> dict[str, Any]:
        accounts = []
        charts: dict[str, Any] = {}
        for m in self.cfg.markets:
            a = self.prod.account(issues, m)
            a["orders"] = []
            charts[f"tm-{m}"] = self._treemap(a["positions"], a["currency"])
            groups = self.exposure_groups(a)
            a["groups"] = groups
            charts[f"sec-{m}"] = {"type": "hbar", "currency": a["currency"],
                                  "data": [{"name": g["name"], "value": round((g["weight"] or 0) * 100, 3),
                                            "money": round(g["value"], 2), "pnl": round(g["pnl"], 2), "kind": g["kind"]}
                                           for g in groups]}
            a["concentration"] = self.concentration(a["positions"])
            accounts.append(a)
        return {"accounts": accounts, "charts": charts}

    # ------------------------------------------------------------------ orders & trades

    def orders(self, issues: Issues, filters: dict[str, str]) -> dict[str, Any]:
        orders: list[dict[str, Any]] = []
        fills: list[dict[str, Any]] = []
        recon: dict[str, Any] = {}
        trading_day: dict[str, str] = {}
        decisions: dict[str, dict[str, Any]] = {}
        for m in self.cfg.markets:
            orders += self.prod.orders(issues, m)
            fills += self.prod.fills(issues, m)
            recs = self.prod.reconciliations(issues, m, limit=1)
            recon[m] = recs[0] if recs else None
            risk = self.prod.risk_state(issues, m)
            for coid, o in (risk.get("orders") or {}).items():
                if isinstance(o, dict) and o.get("trading_day"):
                    trading_day[coid] = o["trading_day"]
            for e in self.prod.risk_audit(issues, m):
                if e.get("event") == "decision":
                    coid = (e.get("order") or {}).get("client_order_id")
                    if coid:
                        decisions[coid] = {"approved": e.get("approved"), "reasons": e.get("reasons") or [],
                                           "warnings": e.get("warnings") or [], "ts": e.get("ts"),
                                           "adjusted": e.get("adjusted_quantity")}
        for o in orders:
            o["fill_day"] = trading_day.get(o["client_order_id"])
            o["decision"] = decisions.get(o["client_order_id"])
        options = {"market": sorted({o["market"] for o in orders} | set(self.cfg.markets)),
                   "strategy": sorted({o["strategy_id"] for o in orders}),
                   "status": list(ORDER_STATUSES), "side": ["BUY", "SELL"]}

        def keep(o: dict[str, Any], when: str) -> bool:
            if filters.get("market") and o["market"] != filters["market"]:
                return False
            if filters.get("strategy") and o.get("strategy_id") != filters["strategy"]:
                return False
            if filters.get("side") and o.get("side") != filters["side"]:
                return False
            day = fmt.fmt_day_iso(when)
            if filters.get("date_from") and day < filters["date_from"]:
                return False
            if filters.get("date_to") and day > filters["date_to"]:
                return False
            q = (filters.get("q") or "").strip().casefold()
            return not (q and q not in str(o.get("symbol", "")).casefold()
                        and q not in str(o.get("client_order_id", "")).casefold())

        status = filters.get("status")
        sel_orders = [o for o in orders if keep(o, o["order_created_at"])
                      and (not status or o["status"] == status or (status == "OPEN" and o["is_open"]))]
        sel_fills = [f for f in fills if keep(f, f["filled_at"])]
        counts = Counter(o["status"] for o in sel_orders)
        pending = [o for o in sel_orders if o["is_open"]]
        charts = {
            "status": {"type": "bar", "categories": list(ORDER_STATUSES),
                       "series": [{"name": "Orders", "data": [counts.get(s, 0) for s in ORDER_STATUSES]}],
                       "colorByCategory": True},
        }
        by_day: dict[str, float] = defaultdict(float)
        for f in sel_fills:
            by_day[fmt.fmt_day_iso(f["filled_at"])] += f["fees"] or 0
        totals = {"buy": sum(f["notional"] for f in sel_fills if f["side"] == "BUY"),
                  "sell": sum(f["notional"] for f in sel_fills if f["side"] == "SELL"),
                  "fees": sum(f["fees"] for f in sel_fills),
                  "realized": sum(f["realized_pnl"] for f in sel_fills)}
        currencies = {f["currency"] for f in sel_fills} | {o["currency"] for o in sel_orders}
        statements = {m: self.prod.statements(issues, m, limit=10) for m in self.cfg.markets}
        return {"orders": sel_orders[:ROW_LIMIT], "fills": sel_fills[:ROW_LIMIT], "pending": pending,
                "counts": dict(counts), "order_count": len(sel_orders), "fill_count": len(sel_fills),
                "row_limit": ROW_LIMIT,
                "total_orders": len(orders), "options": options, "filters": filters, "charts": charts,
                "totals": totals, "single_currency": next(iter(currencies)) if len(currencies) == 1 else None,
                "reconciliation": recon, "statements": statements, "open_statuses": OPEN_STATUSES,
                "final_statuses": FINAL_STATUSES}

    # ------------------------------------------------------------------ performance

    def performance(self, issues: Issues) -> dict[str, Any]:
        markets = []
        charts: dict[str, Any] = {}
        for m in self.cfg.markets:
            s = self.prod.summary(issues, m)
            port, bench, recorded = self._curves(issues, m, s)
            bench_sym = s["benchmark"]
            lines = []
            if port:
                lines.append({"name": "Portfolio", "data": rebase(port)})
            if bench:
                lines.append({"name": f"{bench_sym} (benchmark)", "data": rebase(bench)})
            charts[f"eq-{m}"] = {"type": "line", "series": lines, "y": "index"}
            dds = []
            if port:
                dds.append({"name": "Portfolio", "data": drawdown(port)})
            if bench:
                dds.append({"name": bench_sym, "data": drawdown(bench)})
            charts[f"dd-{m}"] = {"type": "line", "series": dds, "y": "pct", "area": True}
            charts[f"mr-{m}"] = {"type": "heatmap", **monthly_returns(port)}
            daily = [(port[i][0], round(port[i][1] - port[i - 1][1], 2)) for i in range(1, len(port))]
            charts[f"pnl-{m}"] = {"type": "bars", "data": daily if any(v for _, v in daily) else [],
                                  "currency": s["currency"]}
            attribution = self._attribution(issues, m, s)
            charts[f"attr-{m}"] = {"type": "bar", "categories": [a["label"] for a in attribution] or ["—"],
                                   "series": [{"name": "Unrealized", "data": [round(a["unrealized"], 2)
                                                                              for a in attribution] or [0]},
                                              {"name": "Realized", "data": [round(a["realized"], 2)
                                                                            for a in attribution] or [0]}],
                                   "currency": s["currency"], "stack": True}
            s["attribution"] = attribution
            s["points"] = recorded
            s.pop("series", None)
            s.pop("benchmark_history", None)
            s["orders"] = []
            markets.append(s)
        return {"markets": markets, "charts": charts}

    def _attribution(self, issues: Issues, market: str, summary: dict[str, Any]) -> list[dict[str, Any]]:
        groups: dict[tuple[str, str], dict[str, float]] = defaultdict(
            lambda: {"market_value": 0.0, "unrealized": 0.0, "realized": 0.0, "fees": 0.0, "positions": 0})
        kinds = self.prod.etf_symbols(market)
        for p in summary["positions"]:
            g = groups[(p["strategy"], p["kind"])]
            g["market_value"] += p["market_value"]
            g["unrealized"] += p["unrealized"]
            g["positions"] += 1
        for f in self.prod.fills(issues, market):
            g = groups[(f.get("strategy_id") or "—", "ETF" if f["symbol"] in kinds else "Stock")]
            g["realized"] += f["realized_pnl"] or 0
            g["fees"] += f["fees"] or 0
        out = []
        for (strategy, kind), g in sorted(groups.items()):
            out.append({"strategy": strategy, "kind": kind, "label": f"{strategy} · {kind}s", **g,
                        "total": g["unrealized"] + g["realized"] - 0.0})
        return out

    # ------------------------------------------------------------------ risk & data quality

    def risk(self, issues: Issues) -> dict[str, Any]:
        markets = []
        runs = self.prod.runs(issues, limit=200)
        steps = self.prod.steps(issues, [r["run_id"] for r in runs[:40]])
        for m in self.cfg.markets:
            acct = self.prod.account(issues, m)
            risk = self.prod.risk_state(issues, m)
            audit = self.prod.risk_audit(issues, m)
            limits_cfg = self.prod.risk_limits(m)
            decisions = [e for e in audit if e.get("event") == "decision"]
            rejected = [e for e in decisions if not e.get("approved")]
            adjusted = [e for e in decisions if e.get("adjusted_quantity") not in (None, "")]
            warned = [e for e in decisions if e.get("warnings")]
            other = [e for e in audit if e.get("event") not in ("decision",)]
            equity = acct["equity"]
            limits = self._limit_usage(m, acct, risk, limits_cfg)
            skipped, quality, target_quality = [], [], []
            for r in runs:
                if r["market"] != m:
                    continue
                for st in steps.get(r["run_id"], []):
                    out = st["output"] if isinstance(st["output"], dict) else {}
                    if st["name"] == "order_planning":
                        raw_skipped = out.get("skipped")
                        if isinstance(raw_skipped, list):
                            for item in raw_skipped:
                                sym, why = [*item, "", ""][:2] if isinstance(item, list) else (str(item), "")
                                skipped.append({"run_id": r["run_id"], "session": r["session_date"], "symbol": sym,
                                                "reason": why})
                    elif st["name"] == "quality_gate":
                        quality.append({"run_id": r["run_id"], "session": r["session_date"], "at": st["started_at"],
                                        "passed": out.get("passed"), "issues": out.get("issues") or []})
                    elif st["name"] == "target_quality":
                        target_quality.append({"run_id": r["run_id"], "session": r["session_date"], **out})
            dq_events = [e for e in self.prod.events(issues, limit=100, categories=("data_quality",), market=m)
                         if e["market"] == m]
            for e in dq_events:
                warns = e["details"].get("warnings") or {}
                e["warning_count"] = sum(len(v) for v in warns.values()) if isinstance(warns, dict) else 0
                e["warning_list"] = [(k, w) for k, v in warns.items() for w in v] if isinstance(warns, dict) else []
            markets.append({
                "market": m, "currency": acct["currency"], "equity": equity, "risk": risk, "limits": limits,
                "decisions": len(decisions), "approved": len(decisions) - len(rejected),
                "rejected": rejected[-100:][::-1],
                "adjusted": adjusted[-50:][::-1], "warned": warned[-50:][::-1], "lifecycle": other[-30:][::-1],
                "skipped": skipped[:50], "quality": quality[:20], "target_quality": target_quality[:20],
                "dq_events": dq_events[:30], "coverage": self.prod.data_coverage(issues, m),
                "sources": self.prod.source_coverage(runs, steps, m),
                "reviews": self.prod.action_reviews(issues, m),
                "exists": acct["exists"],
            })
        risk_events = self.prod.events(issues, limit=100, categories=("risk", "kill_switch", "reconcile", "oms"))
        return {"markets": markets, "kill_switch_audit": self.prod.kill_switch_audit(issues),
                "risk_events": risk_events,
                "optional_sources": self.prod.optional_sources([m["sources"] for m in markets])}

    def _limit_usage(self, market: str, acct: dict[str, Any], risk: dict[str, Any],
                     cfg: dict[str, Any]) -> list[dict[str, Any]]:
        lim: dict[str, Any] = cfg.get("limits") or {}
        port: dict[str, Any] = cfg.get("portfolio") or {}
        equity: float = acct["equity"] or 0.0
        overrides = {k.split(":", 1)[-1]: num(v) for k, v in (lim.get("position_weight_overrides") or {}).items()}
        default_w: float = num(lim.get("max_position_weight"), 0.1) or 0.1
        worst: tuple[float, str, float, float] | None = None
        for p in acct["positions"]:
            cap = overrides.get(p["symbol"]) or default_w
            use = (p["weight"] or 0.0) / cap
            if worst is None or use > worst[0]:
                worst = (use, p["symbol"], p["weight"] or 0.0, cap)
        hwm = max((v for v in (num(risk.get("high_water_mark")), num(acct.get("hwm"))) if v is not None),
                  default=None)
        dd = (equity / hwm - 1) if hwm and equity else 0.0
        levels: list[tuple[float, float, bool]] = sorted(
            (num(lv.get("drawdown"), 0.0) or 0.0, num(lv.get("max_gross_exposure"), 1.0) or 0.0,
             bool(lv.get("kill_switch"))) for lv in port.get("drawdown_levels") or [])
        configured_gross: float = num(lim.get("max_gross_exposure"), 1.0) or 1.0
        eff_cap = configured_gross
        for depth, cap_level, _ in levels:
            if -dd >= depth:
                eff_cap = min(eff_cap, cap_level)
        sod = num(risk.get("sod_equity"))
        day_loss = (equity / sod - 1) if sod and equity else 0.0
        loss_limit: float = num(port.get("daily_loss_limit_pct"), 0.03) or 0.03
        today = fmt.fmt_day_iso(self.cfg.snapshot_at or self.prod.now())
        orders_today = sum(1 for o in acct["orders"] if fmt.fmt_day_iso(o["order_created_at"]) == today)
        breached = risk.get("loss_breached_day")
        rows: list[dict[str, Any]] = [
            {"name": "Gross exposure", "short": "Gross exposure", "value": acct["gross"] or 0.0, "limit": eff_cap,
             "kind": "pct", "warn_at": 1.0,
             "note": f"effective cap {fmt.pct(eff_cap, 0, signed=False)} "
                     f"(configured {fmt.pct(configured_gross, 0, signed=False)})"},
            {"name": "Largest position", "short": "Single name", "value": worst[2] if worst else 0.0,
             "limit": worst[3] if worst else default_w, "kind": "pct",
             "note": f"{worst[1]} vs its cap" if worst else "no positions"},
            {"name": "Positions", "value": len(acct["positions"]), "limit": num(lim.get("max_positions")),
             "kind": "count", "note": ""},
            {"name": "Orders created today (IST)", "value": orders_today, "limit": num(lim.get("max_orders_per_day")),
             "kind": "count", "note": ""},
            {"name": "Drawdown from high-water mark", "short": "Drawdown", "value": max(0.0, -dd),
             "limit": levels[0][0] if levels else 0.10,
             "kind": "pct", "note": "de-risk levels " + ", ".join(
                 f"{fmt.pct(d, 0, signed=False)}→gross {fmt.pct(c, 0, signed=False)}" + (" + KILL" if k else "")
                 for d, c, k in levels)},
            {"name": "Loss today vs start of day", "short": "Daily loss", "value": max(0.0, -day_loss),
             "limit": loss_limit,
             "kind": "pct",
             "note": "breach blocks new buys" + (f" · BREACHED {breached}" if breached else "")},
        ]
        for r in rows:
            limit = r["limit"]
            usage = (r["value"] / limit) if limit else None
            r["usage"] = usage
            warn_at = r.pop("warn_at", 0.8)
            over = usage is not None and usage > 1.0 + 1e-9
            r["level"] = "danger" if over or (usage is not None and usage >= 1 and warn_at < 1) else \
                "warn" if usage is not None and usage >= warn_at else "ok"
        cash_w = acct.get("cash_weight")
        buffer = num(lim.get("cash_buffer_pct"), 0.0) or 0.0
        rows.insert(2, {"name": "Cash vs minimum buffer", "short": "Cash", "value": cash_w, "limit": buffer,
                        "kind": "floor", "usage": cash_w,
                        "level": "danger" if cash_w is not None and cash_w < buffer - 1e-9 else "ok",
                        "note": f"minimum cash buffer {fmt.pct(buffer, 1, signed=False)} of equity; "
                                "the bar shows the cash share of equity"})
        return rows

    # ------------------------------------------------------------------ runs & alerts

    def runs(self, issues: Issues, selected: str | None, severity: str | None) -> dict[str, Any]:
        runs = self.prod.runs(issues, limit=300)
        sel = next((r for r in runs if r["run_id"] == selected), None) or (runs[0] if runs else None)
        steps = self.prod.steps(issues, [sel["run_id"]]) if sel else {}
        sel_steps = steps.get(sel["run_id"], []) if sel else []
        charts: dict[str, Any] = {}
        if sel_steps:
            start = fmt.parse_ts(sel_steps[0]["started_at"])
            gantt = []
            for st in sel_steps:
                s0 = fmt.parse_ts(st["started_at"])
                offset = (s0 - start).total_seconds() if s0 and start else 0
                gantt.append({"name": st["name"], "start": round(offset, 2),
                              "duration": round((st["duration_ms"] or 0) / 1000, 3), "status": st["status"]})
            charts["gantt"] = {"type": "gantt", "steps": gantt}
        hist = [r for r in reversed(runs) if r["duration_s"] is not None][-60:]
        charts["durations"] = {"type": "runbars", "data": [
            {"label": f"{r['market'] or '-'} {r['session_date'] or ''}", "value": round(r["duration_s"], 1),
             "status": r["status"], "at": r["started_at"]} for r in hist]}
        counts = Counter(r["status"] for r in runs)
        charts["runs-tl"] = self._runs_timeline(runs[:150])
        events = self.prod.events(issues, limit=300, min_severity=severity or None)
        recent = self.prod.steps(issues, [r["run_id"] for r in runs[:40] if r.get("market")])
        coverage = {m: self.prod.source_coverage(runs, recent, m) for m in self.cfg.markets}
        return {"runs": runs[:200], "selected": sel, "steps": sel_steps, "charts": charts, "counts": dict(counts),
                "events": events, "severity": severity or "", "maintenance": self.prod.maintenance(issues),
                "heartbeat": self.prod.heartbeat(issues),
                "data_sources": coverage, "optional_sources": self.prod.optional_sources(list(coverage.values())),
                "missed": read_json(self.cfg.layout.missed_runs_file, issues=issues) or {},
                "retried": [r for r in runs if r["attempts"] > 1][:50],
                "pending_data": [r for r in runs if r["data_pending"]][:50]}

    # ------------------------------------------------------------------ research

    def research_page(self, issues: Issues) -> dict[str, Any]:
        forward = self.research.forward(issues)
        backtests = self.research.backtests(issues)
        charts: dict[str, Any] = {}
        for f in forward:
            if f.get("series"):
                charts[f"fw-{f['spec'].key}"] = {"type": "line", "y": "index", "series": [
                    {"name": k, "data": v} for k, v in f["series"].items()]}
                charts[f"sm-{f['spec'].key}"] = {"type": "line", "y": "index", "compact": True, "mini": True,
                                                 "series": [{"name": k, "data": v} for k, v in f["series"].items()]}
        for b in backtests:
            charts[f"bt-{b['key']}"] = {"type": "line", "y": "index", "backtest": True,
                                        "series": [{"name": k, "data": v} for k, v in b["curves"].items()],
                                        "highlight": b.get("benchmark")}
        return {"forward": forward, "backtests": backtests, "charts": charts, "caveats": BACKTEST_CAVEATS}

    # ------------------------------------------------------------------ interactive backtest lab

    def lab_page(self, issues: Issues) -> dict[str, Any]:
        """Build the stateless Interactive Backtest Lab page with an instant deterministic initial tearsheet."""
        from .backtest_lab import LabParams, lab_catalog, run_backtest

        snapshot = self.cfg.snapshot_at
        initial = run_backtest(LabParams(symbol="RELIANCE.NS", offline=True), counters=None,
                               end_day=date.fromisoformat(fmt.fmt_day_iso(snapshot)) if snapshot else None)
        return {
            "initial": initial,
            "catalog": lab_catalog(),
            "charts": {},
        }
