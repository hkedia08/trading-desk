"""Optional read-only Streamlit dashboard.

Run with::

    pip install ".[dashboard]"
    streamlit run trading_system/ops/streamlit_app.py

Honours TS_ENV / TS_HOME / TS_CONFIG_FILE. Opens the state database in SQLite
read-only mode, so it can never modify ledgers or run state.
"""

from __future__ import annotations

from typing import Any

from trading_system.ops.config import load_settings
from trading_system.ops.dashboard import drawdown, max_drawdown, normalize, total_return
from trading_system.ops.killswitch import FileKillSwitch, Heartbeat
from trading_system.ops.state import StateStore


def render() -> None:  # pragma: no cover - exercised manually via `streamlit run`
    import pandas as pd
    import streamlit as st

    settings = load_settings(validate_secrets=False)
    st.set_page_config(page_title=f"Trading system ({settings.environment})", layout="wide")
    st.title(f"Trading system - {settings.environment}")
    try:
        store = StateStore(settings.paths.state_db, read_only=True)
    except FileNotFoundError:
        st.warning(f"No state database yet at {settings.paths.state_db}")
        return

    ks = FileKillSwitch(settings.paths.kill_switch_file).state()
    health = Heartbeat(settings.heartbeat_file).check(settings.heartbeat_stale_after)
    c1, c2, c3 = st.columns(3)
    c1.metric("Mode", settings.mode.value)
    c2.metric("Kill switch", "ON" if ks.active else "off")
    c3.metric("Health", "ok" if health.ok else "attention")
    if ks.active:
        st.error(f"Kill switch engaged: {ks.reason} (by {ks.changed_by})")

    for market in settings.markets:
        st.header(f"{market.value} market")
        series = store.equity_series(market.value)
        if not series:
            st.info("No equity history yet.")
        else:
            frame = pd.DataFrame({name: dict(normalize(s)) for name, s in series.items()}).sort_index()
            st.subheader("Equity vs benchmarks (rebased to 100)")
            st.line_chart(frame)
            dd = {k: dict(drawdown(v)) for k, v in series.items() if k.startswith("portfolio")}
            if dd:
                st.subheader("Drawdown (%)")
                st.area_chart(pd.DataFrame(dd).sort_index())
            st.dataframe(pd.DataFrame([
                {"series": k, "total_return_%": total_return(v), "max_drawdown_%": max_drawdown(v),
                 "last": v[-1][1]} for k, v in series.items()]))
        as_of, positions = store.latest_positions(market.value)
        st.subheader(f"Positions {as_of or ''}")
        st.dataframe(pd.DataFrame(positions) if positions else pd.DataFrame())

    def events(cats: Any) -> Any:
        return pd.DataFrame([{"ts": e.ts, "category": e.category, "market": e.market, "severity": e.severity,
                              "message": e.message} for e in store.events(category=cats, limit=200)])

    st.header("Data quality")
    st.dataframe(events("data_quality"))
    st.header("Risk / kill switch / reconciliation")
    st.dataframe(events(("risk", "kill_switch", "reconcile", "oms", "failure")))
    st.header("Run history")
    st.dataframe(pd.DataFrame([{"started": r.started_at, "kind": r.kind, "market": r.market,
                                "session": r.session_date, "status": r.status, "error": r.error}
                               for r in store.recent_runs(100)]))


if __name__ == "__main__":  # pragma: no cover
    render()
