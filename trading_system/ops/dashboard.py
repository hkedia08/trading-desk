"""Read-only static HTML dashboard built from the ops state store.

No third-party dependencies: charts are inline SVG. The page has a strict
Content-Security-Policy (no scripts) and every value is HTML-escaped.
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from trading_system.core.quantity import format_quantity

from .config import Settings
from .killswitch import FileKillSwitch, Heartbeat
from .state import StateStore

PALETTE = ("#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2", "#7f7f7f")
STATUS_COLORS = {"succeeded": "#2ca02c", "failed": "#d62728", "blocked": "#ff7f0e", "running": "#1f77b4",
                 "skipped": "#7f7f7f", "abandoned": "#8c564b"}


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def normalize(series: Sequence[tuple[date, float]], base: float = 100.0) -> list[tuple[date, float]]:
    if not series or series[0][1] == 0:
        return list(series)
    first = series[0][1]
    return [(d, v / first * base) for d, v in series]


def drawdown(series: Sequence[tuple[date, float]]) -> list[tuple[date, float]]:
    out, peak = [], float("-inf")
    for d, v in series:
        peak = max(peak, v)
        out.append((d, (v / peak - 1.0) * 100 if peak > 0 else 0.0))
    return out


def max_drawdown(series: Sequence[tuple[date, float]]) -> float:
    return min((v for _, v in drawdown(series)), default=0.0)


def total_return(series: Sequence[tuple[date, float]]) -> float | None:
    if len(series) < 2 or series[0][1] == 0:
        return None
    return (series[-1][1] / series[0][1] - 1.0) * 100


def svg_line_chart(series: dict[str, list[tuple[date, float]]], *, width: int = 760, height: int = 260,
                   y_label: str = "", zero_line: bool = False) -> str:
    pts = [(d, v) for s in series.values() for d, v in s]
    if not pts:
        return '<p class="muted">No data yet.</p>'
    dates = sorted({d for d, _ in pts})
    d0, d1 = dates[0].toordinal(), dates[-1].toordinal()
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    if zero_line:
        hi = max(hi, 0.0)
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    pad_l, pad_r, pad_t, pad_b = 56, 12, 12, 28
    w, h = width - pad_l - pad_r, height - pad_t - pad_b

    def x(d: date) -> float:
        return pad_l + (0.5 * w if d1 == d0 else (d.toordinal() - d0) / (d1 - d0) * w)

    def y(v: float) -> float:
        return pad_t + (hi - v) / (hi - lo) * h

    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="{_e(y_label)}">',
             f'<rect x="{pad_l}" y="{pad_t}" width="{w}" height="{h}" fill="#fafafa" stroke="#ddd"/>']
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#eee"/>'
                     f'<text x="{pad_l - 6}" y="{y(v) + 4:.1f}" font-size="11" text-anchor="end">{v:,.1f}</text>')
    if zero_line and lo < 0 < hi:
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="#999"/>')
    parts.append(f'<text x="{pad_l}" y="{height - 8}" font-size="11">{_e(dates[0])}</text>'
                 f'<text x="{pad_l + w}" y="{height - 8}" font-size="11" text-anchor="end">{_e(dates[-1])}</text>')
    legend = []
    for i, (name, s) in enumerate(series.items()):
        color = PALETTE[i % len(PALETTE)]
        if len(s) == 1:
            parts.append(f'<circle cx="{x(s[0][0]):.1f}" cy="{y(s[0][1]):.1f}" r="3" fill="{color}"/>')
        elif s:
            path = " ".join(f"{x(d):.1f},{y(v):.1f}" for d, v in s)
            parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{path}"/>')
        legend.append(f'<span class="legend"><span style="background:{color}"></span>{_e(name)}</span>')
    parts.append("</svg>")
    return "".join(parts) + f'<div>{"".join(legend)}</div>'


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]], *, raw_cols: frozenset[int] = frozenset()) -> str:
    if not rows:
        return '<p class="muted">None.</p>'
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{c if i in raw_cols else _e(c)}</td>" for i, c in enumerate(r)) + "</tr>"
        for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _badge(status: str) -> str:
    color = STATUS_COLORS.get(status, "#555")
    return f'<span class="badge" style="background:{color}">{_e(status)}</span>'


def _fmt_num(v: Any, digits: int = 2) -> str:
    if v is None:
        return ""
    try:
        return f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return str(v)


CSS = """
body{font-family:Segoe UI,Helvetica,Arial,sans-serif;margin:24px;color:#222;max-width:1100px}
h1{margin-bottom:4px} h2{border-bottom:1px solid #ddd;padding-bottom:4px;margin-top:32px}
table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}
th,td{border:1px solid #e3e3e3;padding:4px 8px;text-align:left;vertical-align:top}
th{background:#f4f4f4} .muted{color:#888} .badge{color:#fff;border-radius:3px;padding:1px 6px;font-size:12px}
.cards{display:flex;gap:12px;flex-wrap:wrap}
.card{border:1px solid #ddd;border-radius:6px;padding:10px 14px;min-width:160px}
.card b{display:block;font-size:20px}
.legend{margin-right:14px;font-size:12px}
.legend span{display:inline-block;width:10px;height:10px;margin-right:4px}
.alert{background:#fdecea;border:1px solid #d62728;padding:8px 12px;border-radius:4px}
"""


def _checked(details: dict[str, Any]) -> str:
    """'9 required' / '30 targets (+3 held); candidates 300 scanned, 4 excluded'."""
    checked = len(details.get("checked") or [])
    parts = []
    if details.get("scope"):
        extra = len(details.get("already_checked") or [])
        parts.append(f"{checked} targets" + (f" (+{extra} already gated)" if extra else ""))
        if details.get("unchecked"):
            parts.append(f"{len(details['unchecked'])} over cap")
    else:
        parts.append(f"{checked} required")
    cand = details.get("candidates")
    if isinstance(cand, dict) and cand.get("scanned"):
        parts.append(f"candidates {cand.get('scanned')} scanned, {cand.get('excluded_count', 0)} excluded")
    return "; ".join(parts)


def _summary_line(summary: dict[str, Any]) -> str:
    keys = ("targets", "orders_planned", "targets_skipped", "orders_approved", "orders_rejected", "orders_sent",
            "equity", "data_quality", "reconcile", "trading_halted")
    line = ", ".join(f"{k}={summary[k]}" for k in keys if k in summary)
    if summary.get("data_pending"):
        line = f"waiting for official data: {summary['data_pending']}" + (f"; {line}" if line else "")
    return line


def build_dashboard(settings: Settings, store: StateStore, *, now: datetime | None = None,
                    run_limit: int = 30, event_limit: int = 30) -> str:
    now = now or datetime.now(UTC)
    tz = settings.display_timezone
    ks = FileKillSwitch.for_paths(settings.paths).state()
    health = Heartbeat(settings.heartbeat_file).check(settings.heartbeat_stale_after)
    out: list[str] = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>Trading system - {_e(settings.environment)}</title><style>{CSS}</style></head><body>",
        f"<h1>Trading system dashboard <small class='muted'>({_e(settings.environment)})</small></h1>",
        f"<p class='muted'>Generated {_e(now.astimezone(tz).strftime('%Y-%m-%d %H:%M %Z'))}. Read-only.</p>",
    ]
    if ks.active:
        out.append(f"<p class='alert'><b>KILL SWITCH ENGAGED</b> - {_e(ks.reason)} "
                   f"(by {_e(ks.changed_by)} at {_e(ks.changed_at)})</p>")
    cards = [("Mode", settings.mode.value), ("Kill switch", "ON" if ks.active else "off"),
             ("Health", "ok" if health.ok else "attention"),
             ("Markets", ", ".join(m.value for m in settings.markets))]
    out.append("<div class='cards'>" + "".join(f"<div class='card'>{_e(k)}<b>{_e(v)}</b></div>" for k, v in cards)
               + "</div>")
    out.append(f"<p class='muted'>Heartbeat: {_e(health.message)}</p>")

    for market in settings.markets:
        m = market.value
        out.append(f"<h2>{_e(m)} market</h2>")
        series = store.equity_series(m)
        if series:
            out.append("<h3>Equity vs benchmarks (rebased to 100)</h3>")
            out.append(svg_line_chart({k: normalize(v) for k, v in series.items()}, y_label=f"{m} equity"))
            stats = []
            for name, s in series.items():
                tr = total_return(s)
                stats.append([name, s[0][0], s[-1][0], _fmt_num(s[-1][1]),
                              "" if tr is None else f"{tr:+.2f}%", f"{max_drawdown(s):.2f}%"])
            out.append(_table(["Series", "From", "To", "Last value", "Total return", "Max drawdown"], stats))
            portfolio = {k: drawdown(v) for k, v in series.items() if k.startswith("portfolio")}
            if portfolio:
                out.append("<h3>Drawdown (%)</h3>")
                out.append(svg_line_chart(portfolio, height=180, y_label=f"{m} drawdown", zero_line=True))
        else:
            out.append("<p class='muted'>No equity history yet.</p>")
        as_of, positions = store.latest_positions(m)
        out.append(f"<h3>Positions{f' as of {_e(as_of)}' if as_of else ''}</h3>")
        out.append(_table(["Symbol", "Qty", "Avg cost", "Last", "Market value", "Ccy"],
                          [[p["symbol"], format_quantity(p["quantity"], group=True), _fmt_num(p["avg_cost"]),
                            _fmt_num(p["last_price"]), _fmt_num(p["market_value"]), p["currency"]]
                           for p in positions]))
        planned = next((r for r in store.recent_runs(20, market=m, kind="daily", include_skipped=False)
                        if "orders_planned" in r.summary or "skipped_targets" in r.summary), None)
        if planned is not None:
            skipped = [s for s in planned.summary.get("skipped_targets") or [] if isinstance(s, dict)]
            out.append(f"<h3>Skipped targets (latest plan: session {_e(planned.session_date)}, "
                       f"{_e(planned.summary.get('orders_planned', 0))} orders planned)</h3>")
            out.append("<p class='muted'>Targets that produced no order; the strategy is unchanged "
                       "(whole shares only, no price, data quality, frozen holding).</p>")
            out.append(_table(["Symbol", "Target weight", "Target value", "Price", "Reason"],
                              [[s.get("symbol"), s.get("target_weight") or "", _fmt_num(s.get("target_value")),
                                _fmt_num(s.get("price")), s.get("reason")] for s in skipped]))

    out.append("<h2>Data quality</h2>")
    dq = store.events(category="data_quality", limit=event_limit)
    out.append(_table(["Time", "Market", "Severity", "Message", "Checked", "Issues"],
                      [[e.ts.astimezone(tz).strftime("%Y-%m-%d %H:%M"), e.market, e.severity, e.message,
                        _checked(e.details), "; ".join(map(str, e.details.get("issues", [])))] for e in dq]))
    out.append("<h2>Risk, kill switch and reconciliation events</h2>")
    ev = store.events(category=("risk", "kill_switch", "reconcile", "oms", "failure"), limit=event_limit)
    out.append(_table(["Time", "Category", "Market", "Severity", "Message"],
                      [[e.ts.astimezone(tz).strftime("%Y-%m-%d %H:%M"), e.category, e.market, e.severity,
                        e.message] for e in ev]))
    out.append("<h2>Run history</h2>")
    runs = store.recent_runs(run_limit)
    out.append(_table(
        ["Started", "Kind", "Market", "Session", "Status", "Duration", "Details"],
        [[r.started_at.astimezone(tz).strftime("%Y-%m-%d %H:%M"), r.kind, r.market, r.session_date,
          _badge(r.status), "" if r.duration_seconds is None else f"{r.duration_seconds:.0f}s",
          _e(r.error or r.summary.get("reason") or _summary_line(r.summary))] for r in runs],
        raw_cols=frozenset({4, 6})))
    out.append("</body></html>")
    return "\n".join(out)


def write_dashboard(settings: Settings, store: StateStore, path: Path | None = None) -> Path:
    target = path or settings.paths.report_dir / "dashboard.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(build_dashboard(settings, store), encoding="utf-8")
    tmp.replace(target)
    return target
