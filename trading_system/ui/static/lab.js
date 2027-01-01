/* Interactive Backtest Lab client controller.
   Server stays read-only: GET requests only; browser-local saved snapshots, ECharts tearsheets,
   Monte Carlo drawdown cones, HTML5 Canvas PNG tearsheet export, and TradeGate policy.yaml. */
(function () {
  "use strict";

  var root = document.getElementById("lab-root");
  if (!root) return;

  var labCharts = {};
  var currentResult = null;
  var catalog = {};
  var saveable = false;
  var busy = false;

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function byId(id) { return document.getElementById(id); }
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function mono() { return css("--mono") || "monospace"; }
  function theme() { return document.documentElement.getAttribute("data-theme") || "dark"; }
  function isStaticDemo() { return document.body && document.body.getAttribute("data-static-demo") === "1"; }

  function groupIndian(intStr) {
    if (intStr.length <= 3) return intStr;
    return intStr.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + intStr.slice(-3);
  }
  function fmtNum(v, digits, indian) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var neg = v < 0, s = Math.abs(v).toFixed(digits === undefined ? 2 : digits), parts = s.split(".");
    var i = indian ? groupIndian(parts[0]) : parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return (neg ? "-" : "") + i + (parts[1] ? "." + parts[1] : "");
  }
  function fmtMoney(v, cur, digits) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var sym = cur === "INR" ? "₹" : "$";
    return (v < 0 ? "-" : "") + sym + fmtNum(Math.abs(v), digits === undefined ? 0 : digits, cur === "INR");
  }
  function fmtPct(v, signed) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var prefix = signed && v > 0 ? "+" : "";
    return prefix + Number(v).toFixed(2) + "%";
  }
  function setTone(el, v) {
    if (!el) return;
    el.classList.remove("pos", "neg");
    if (v === null || v === undefined || isNaN(v)) return;
    if (v > 0.005) el.classList.add("pos");
    else if (v < -0.005) el.classList.add("neg");
  }

  function readJson(id) {
    var el = byId(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent || "null"); } catch (e) { return null; }
  }

  function showError(msg) {
    var box = byId("lab-error");
    if (!box) return;
    if (!msg) {
      box.hidden = true; box.textContent = "";
      byId("lab-recovery").hidden = true;
      return;
    }
    box.hidden = false;
    box.textContent = msg;
  }

  function setBusy(value) {
    busy = value;
    byId("research-draft").disabled = busy || !!setup;
    if (serverDraft) serverDraft.disabled = busy || !!setup;
    byId("research-setup").disabled = busy || !!setup;
    byId("research-run").disabled = busy;
    var btn1 = byId("lab-run-btn"), btn2 = byId("lab-submit-btn");
    if (btn1) { btn1.disabled = busy; btn1.textContent = busy ? "Running…" : "▶ Run Backtest"; }
    if (btn2) { btn2.disabled = busy; btn2.textContent = busy ? "Simulating…" : "▶ Run Simulation"; }
    updateSaveButtons();
    root.classList.toggle("is-loading", !!busy);
    root.setAttribute("aria-busy", busy && !controller ? "true" : "false");
  }

  // ------------------------------------------------------------------ ECharts rendering
  function disposeLabCharts() {
    Object.keys(labCharts).forEach(function (k) {
      try { labCharts[k].dispose(); } catch (e) { /* ignore */ }
    });
    labCharts = {};
  }

  function chartBase() {
    var text = css("--text-2"), muted = css("--muted"), grid = css("--chart-grid");
    return {
      backgroundColor: "transparent",
      animation: false,
      textStyle: { fontFamily: mono(), color: text, fontSize: 10.5 },
      grid: { left: 8, right: 12, top: 28, bottom: 8, containLabel: true },
      tooltip: {
        trigger: "axis",
        backgroundColor: css("--panel"),
        borderColor: css("--accent"),
        borderWidth: 1,
        textStyle: { color: css("--text"), fontSize: 11, fontFamily: mono() }
      },
      legend: { top: 0, left: 0, textStyle: { color: text, fontSize: 10 }, icon: "rect", itemWidth: 10, itemHeight: 3 },
      _axis: { axisLine: { lineStyle: { color: grid } }, axisLabel: { color: muted, fontSize: 9.5 }, splitLine: { lineStyle: { color: grid } } }
    };
  }
  function cloneAxis(base, extra) {
    var a = JSON.parse(JSON.stringify(base._axis));
    Object.keys(extra || {}).forEach(function (k) { a[k] = extra[k]; });
    return a;
  }

  function renderEquityChart(data) {
    var div = byId("chart-lab-equity");
    if (!div || !window.echarts) return;
    var spec = (data.charts && data.charts["lab-equity"]) || {};
    var series = spec.series || [];
    if (!series.length) return;

    var o = chartBase();
    var good = css("--good"), cyan = css("--accent-2"), amber = css("--accent");
    o.xAxis = cloneAxis(o, { type: "time", splitLine: { show: false } });
    o.yAxis = cloneAxis(o, { type: "value", position: "right", scale: true, axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: function (v) { return fmtNum(v, 0); } } });
    o.tooltip.valueFormatter = function (v) { return v === null ? "—" : fmtNum(v, 2); };
    o.series = series.map(function (s, idx) {
      var color = idx === 0 ? good : idx === 1 ? cyan : amber;
      var lineType = idx === 0 ? "solid" : idx === 1 ? "dashed" : "dotted";
      return {
        name: s.name,
        type: "line",
        data: s.data,
        showSymbol: false,
        sampling: "lttb",
        lineStyle: { width: idx === 0 ? 2.4 : 1.5, type: lineType, color: color },
        itemStyle: { color: color },
        areaStyle: idx === 0 ? { opacity: 0.10, color: good } : undefined,
        markLine: idx === 0 ? { symbol: "none", silent: true, label: { show: false }, lineStyle: { color: css("--muted"), type: "dotted", opacity: 0.5 }, data: [{ yAxis: 100 }] } : undefined
      };
    });
    var c = window.echarts.init(div, null, { renderer: "canvas" });
    c.setOption(o);
    labCharts.equity = c;
  }

  function renderDrawdownChart(data) {
    var div = byId("chart-lab-drawdown");
    if (!div || !window.echarts) return;
    var spec = (data.charts && data.charts["lab-drawdown"]) || {};
    var series = spec.series || [];
    if (!series.length) return;

    var o = chartBase();
    var bad = css("--bad"), muted = css("--accent-2");
    o.xAxis = cloneAxis(o, { type: "time", splitLine: { show: false } });
    o.yAxis = cloneAxis(o, { type: "value", position: "right", max: 0, axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: function (v) { return v.toFixed(0) + "%"; } } });
    o.tooltip.valueFormatter = function (v) { return v === null ? "—" : Number(v).toFixed(2) + "%"; };
    o.series = series.map(function (s, idx) {
      var color = idx === 0 ? bad : muted;
      return {
        name: s.name,
        type: "line",
        data: s.data,
        showSymbol: false,
        sampling: "lttb",
        lineStyle: { width: idx === 0 ? 1.8 : 1.3, type: idx === 0 ? "solid" : "dashed", color: color },
        itemStyle: { color: color },
        areaStyle: { opacity: idx === 0 ? 0.24 : 0.06, color: color }
      };
    });
    var c = window.echarts.init(div, null, { renderer: "canvas" });
    c.setOption(o);
    labCharts.drawdown = c;
  }

  function renderMonteCarloChart(data) {
    var div = byId("chart-lab-mc");
    if (!div || !window.echarts) return;
    var mc = data.monte_carlo || {};
    var b = mc.bands || {};
    if (!b.dates || !b.dates.length) return;

    var o = chartBase();
    var cyan = css("--accent-2"), amber = css("--accent"), good = css("--good"), bad = css("--bad");
    var bandOuter = b.p95.map(function (v, i) { return Math.max(0, Number((v - b.p5[i]).toFixed(2))); });
    var bandInner = b.p75.map(function (v, i) { return Math.max(0, Number((v - b.p25[i]).toFixed(2))); });

    o.xAxis = cloneAxis(o, { type: "category", data: b.dates, boundaryGap: false, splitLine: { show: false }, axisLabel: { color: css("--muted"), fontSize: 9.5 } });
    o.yAxis = cloneAxis(o, { type: "value", position: "right", scale: true, axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: function (v) { return fmtNum(v, 0); } } });
    o.legend.data = ["Actual Net", "MC Median (P50)", "P95 Upside", "P5 Downside"];
    o.tooltip = {
      trigger: "axis",
      backgroundColor: css("--panel"),
      borderColor: css("--accent"),
      textStyle: { color: css("--text"), fontSize: 11, fontFamily: mono() },
      formatter: function (params) {
        if (!params || !params.length) return "";
        var idx = params[0].dataIndex;
        return "<b>" + escapeHtml(b.dates[idx]) + "</b><br>" +
          "Actual Net: <b>" + fmtNum(b.actual[idx], 1) + "</b><br>" +
          "P95: " + fmtNum(b.p95[idx], 1) + " · P75: " + fmtNum(b.p75[idx], 1) + "<br>" +
          "Median P50: <b>" + fmtNum(b.p50[idx], 1) + "</b><br>" +
          "P25: " + fmtNum(b.p25[idx], 1) + " · P5: " + fmtNum(b.p5[idx], 1);
      }
    };
    o.series = [
      { name: "_p5base", type: "line", stack: "outer", data: b.p5, showSymbol: false, lineStyle: { opacity: 0 }, silent: true },
      { name: "_outer", type: "line", stack: "outer", data: bandOuter, showSymbol: false, lineStyle: { opacity: 0 }, areaStyle: { color: cyan, opacity: 0.13 }, silent: true },
      { name: "_p25base", type: "line", stack: "inner", data: b.p25, showSymbol: false, lineStyle: { opacity: 0 }, silent: true },
      { name: "_inner", type: "line", stack: "inner", data: bandInner, showSymbol: false, lineStyle: { opacity: 0 }, areaStyle: { color: cyan, opacity: 0.22 }, silent: true },
      { name: "P95 Upside", type: "line", data: b.p95, showSymbol: false, lineStyle: { width: 1, type: "dotted", color: cyan }, itemStyle: { color: cyan } },
      { name: "P5 Downside", type: "line", data: b.p5, showSymbol: false, lineStyle: { width: 1, type: "dotted", color: bad }, itemStyle: { color: bad } },
      { name: "MC Median (P50)", type: "line", data: b.p50, showSymbol: false, lineStyle: { width: 1.8, type: "dashed", color: amber }, itemStyle: { color: amber } },
      { name: "Actual Net", type: "line", data: b.actual, showSymbol: false, lineStyle: { width: 2.3, color: good }, itemStyle: { color: good } }
    ];
    var c = window.echarts.init(div, null, { renderer: "canvas" });
    c.setOption(o);
    labCharts.mc = c;
  }

  function renderHeatmapChart(data) {
    var div = byId("chart-lab-heatmap");
    if (!div || !window.echarts) return;
    var spec = (data.charts && data.charts["lab-heatmap"]) || {};
    if (!spec.data || !spec.data.length) {
      div.innerHTML = '<div class="chart-empty">Monthly heatmap needs at least one full month.</div>';
      return;
    }
    var o = chartBase();
    var maxAbs = Math.max(1, Math.max.apply(null, spec.data.map(function (d) { return Math.abs(d[2]); })));
    o.legend.show = false;
    o.grid = { left: 6, right: 6, top: 6, bottom: 34, containLabel: true };
    o.tooltip = {
      position: "top",
      backgroundColor: css("--panel"),
      borderColor: css("--accent"),
      textStyle: { color: css("--text"), fontFamily: mono(), fontSize: 11 },
      formatter: function (p) {
        return escapeHtml(spec.months[p.data[0]]) + " " + escapeHtml(spec.years[p.data[1]]) + ": <b>" + (p.data[2] > 0 ? "+" : "") + p.data[2].toFixed(2) + "%</b>";
      }
    };
    o.xAxis = cloneAxis(o, { type: "category", data: spec.months, splitLine: { show: false } });
    o.yAxis = cloneAxis(o, { type: "category", data: spec.years, splitLine: { show: false } });
    o.visualMap = {
      min: -maxAbs, max: maxAbs, calculable: false, orient: "horizontal", left: "center", bottom: 0,
      itemHeight: 110, itemWidth: 8, textStyle: { color: css("--muted"), fontSize: 9.5 },
      inRange: { color: [css("--bad"), css("--panel-3"), css("--good")] },
      formatter: function (v) { return v.toFixed(1) + "%"; }
    };
    o.series = [{
      type: "heatmap",
      data: spec.data,
      label: { show: true, color: css("--text"), fontSize: 9.5, fontFamily: mono(), formatter: function (p) { return (p.data[2] > 0 ? "+" : "") + p.data[2].toFixed(1); } },
      itemStyle: { borderColor: css("--panel"), borderWidth: 2 }
    }];
    var c = window.echarts.init(div, null, { renderer: "canvas" });
    c.setOption(o);
    labCharts.heatmap = c;
  }

  // ------------------------------------------------------------------ Render entire tearsheet
  // Public plan settings only (ticker + Lab settings) for the optional account workspace; never holdings.
  function announceResult(data) {
    // A pinned replay is not a workspace plan (plans always run to the latest window), so it is never offered for saving.
    document.dispatchEvent(new CustomEvent("lab:result", { detail: data && !data.replay_end_date ? {
      params: Object.assign({}, data.params), offline: data.data_source === "offline_fallback",
      symbol: data.symbol, strategy: (data.strategy || {}).short || data.params.strategy
    } : null }));
  }
  // Closed/open split recorded by the engine from simulation cash flows. Returns null when absent (older
  // snapshots) or when it is incomplete or does not reconcile with the result, so nothing is inferred.
  function pnlAttribution(data) {
    var a = data.pnl_attribution, m = data.metrics || {}, trades = data.trades || [];
    function finite() { return Array.prototype.every.call(arguments, Number.isFinite); }
    if (!a || typeof a !== "object" || !finite(a.closed_net_pnl, a.total_net_pnl, m.final_equity_net, m.initial_capital) ||
        a.closed_trades !== m.trade_count || a.trades_listed !== trades.length || a.trades_listed > a.closed_trades) return null;
    var o = a.open_position, open = 0;
    if (o !== null) {
      if (!o || typeof o !== "object" || typeof o.entry_date !== "string" || typeof o.mark_date !== "string" ||
          !finite(o.qty, o.avg_entry_price, o.fees_paid, o.mark_price, o.market_value, o.round_trip_net_pnl) || !(o.qty > 0) ||
          typeof o.resized !== "boolean") return null;
      open = o.round_trip_net_pnl;
    }
    // Each figure is rounded to the cent on its own, so allow one cent per rounded term.
    if (Math.abs(a.closed_net_pnl + open - a.total_net_pnl) > 0.021 + 1e-7 ||
        Math.abs(a.total_net_pnl - (m.final_equity_net - m.initial_capital)) > 0.011 + 1e-7) return null;
    return a;
  }

  function renderAttribution(data) {
    var m = data.metrics || {}, cur = data.currency || "INR", trades = data.trades || [], a = pnlAttribution(data);
    var count = Number.isInteger(m.trade_count) ? m.trade_count : trades.length;
    var signed = function (v) { return (v > 0 ? "+" : "") + fmtMoney(v, cur, 2); };
    var plain, note;
    if (a) {
      var o = a.open_position, closed = count + " closed round trip" + (count === 1 ? "" : "s");
      if (o) {
        var shares = fmtNum(o.qty, cur === "INR" ? 0 : 4, cur === "INR");
        plain = "Where the net result comes from: " + closed + " made " + signed(a.closed_net_pnl) + ", and one position was still open at the end. " +
          "Bought from " + o.entry_date + " at an average " + fmtMoney(o.avg_entry_price, cur, 2) + ", " + shares +
          " shares are marked at the " + o.mark_date + " close of " + fmtMoney(o.mark_price, cur, 2) +
          " (" + fmtMoney(o.market_value, cur, 2) + "): " + signed(o.round_trip_net_pnl) +
          (o.resized ? " for the open round trip, including proceeds of partial sells (already realized) and the " :
            " unrealized, after the ") +
          fmtMoney(o.fees_paid, cur, 2) + " fees already paid. No final sale was simulated; an exit could add selling costs under this cost model. " +
          "Together: " + signed(a.total_net_pnl) + ". These are simulation totals, each rounded to the cent on its own.";
        note = "The open position is shown as the first row, marked at the last close, not a completed trade. ";
      } else {
        plain = "Where the net result comes from: no position was open at the end; " + closed + " account for the full " +
          signed(a.total_net_pnl) + ".";
        note = "";
      }
      var rowSum = Math.round(trades.reduce(function (s, t) { return s + t.net_pnl; }, 0) * 100) / 100;
      note += a.trades_listed < a.closed_trades ?
        "Only the newest " + a.trades_listed + " of " + a.closed_trades + " closed trades are listed; the totals above cover all of them." :
        "All " + a.closed_trades + " closed trades are listed. Their rounded Net P&L cells add up to " + signed(rowSum) +
        "; the precise simulation total for closed trades is " + signed(a.closed_net_pnl) +
        (rowSum === a.closed_net_pnl ? "." : ". The difference comes only from rounding each row to the cent.");
    } else {
      var e = data.entries, stillOpen = e && Number.isInteger(e.filled) && e.filled === count + 1;
      plain = "The closed-trade / open-position split was not recorded with this " +
        (data.pnl_attribution === undefined ? "result (saved with an earlier version)" : "result (recorded split is incomplete)") + ". " +
        (stillOpen ? "Its buy count shows one position was still open at the end; its value is in ending equity but not in the trade log. " :
          "Ending equity includes any position still held at the end, which the trade log does not list. ") +
        "Recalculate to see the split.";
      note = (trades.length < count ? "Only the newest " + trades.length + " of " + count + " closed trades are listed. " :
        "") + "The rows may not add up to the net result: " + (stillOpen ? "the open position is not listed." : "an open position, if any, is not listed.");
    }
    byId("lab-plain-attribution").textContent = plain;
    byId("lab-trades-note").textContent = note;
    if (byId("lab-trades-meta")) {
      byId("lab-trades-meta").textContent = (trades.length < count ? trades.length + " of " + count : count) + " closed trades" +
        (a && a.open_position ? " + 1 open position" : "") + " · zero SQLite writes";
    }
    return a;
  }

  function renderResult(data) {
    root.classList.add("has-result");
    if (currentResult !== data) {
      byId("lab-save-next").textContent = "3. Save this result to revisit it after reload. Save a second run to compare them side by side.";
    }
    currentResult = data;
    byId("lab-result-empty").hidden = true;
    byId("lab-results").hidden = false;
    byId("lab-explanation-title").textContent = "2. Read your completed backtest";
    var m = data.metrics || {}, mc = data.monte_carlo || {}, cur = data.currency || "INR";
    var pnl = m.final_equity_net - m.initial_capital;
    var sample = data.data_source === "offline_fallback";
    byId("lab-plain-result").textContent = (sample ? "Synthetic sample (not historical prices). " : "") +
      "Starting with " + fmtMoney(m.initial_capital, cur, 2) + " of simulated capital, you would have ended with " +
      fmtMoney(m.final_equity_net, cur, 2) + ": " +
      (pnl === 0 ? "no net gain or loss" : "a net " + (pnl > 0 ? "gain of " : "loss of ") + fmtMoney(Math.abs(pnl), cur, 2)) +
      " (" + fmtPct(m.net_return_pct, true) + ") after estimated transaction fees and slippage.";
    var excess = m.excess_return_pct;
    byId("lab-plain-benchmark").textContent = excess === null || excess === undefined ?
      "No benchmark comparison is available. You can select a benchmark in Signal, Risk & Benchmark Controls." :
      "Against buying and holding " + data.benchmark + ", this simulation " +
      (excess === 0 ? "matched the return within rounding" :
        "returned " + fmtNum(Math.abs(excess), 2) + " percentage points " + (excess > 0 ? "more" : "less")) +
      " (" + fmtPct(m.net_return_pct, true) + " strategy vs " + fmtPct(m.benchmark_return_pct, true) +
      " benchmark). The benchmark excludes transaction costs.";
    byId("lab-plain-drawdown").textContent = "The worst observed drawdown was " +
      fmtPct(Math.abs(m.max_drawdown_pct)) + ": the largest fall from an earlier portfolio peak in this simulation.";
    function sourceDescription(source) {
      if (source === "offline_fallback") return "generated synthetic prices, not market data";
      if (source === "cached_yahoo") return "Yahoo Finance daily prices from the 15-minute memory cache";
      if (source === "live_yahoo") return "Yahoo Finance historical daily prices";
      return "source unavailable";
    }
    byId("lab-plain-source").textContent = "Data: " + sourceDescription(data.data_source) + ". Period: " +
      data.start_date + " to " + data.end_date + " (" + data.sessions + " sessions)." +
      (data.benchmark ? " Benchmark: " + sourceDescription(data.benchmark_source) + "." : "");
    renderBasis(byId("lab-basis"), data);

    var badge = byId("lab-data-badge");
    if (badge) {
      badge.textContent = data.data_badge || "Unknown data source";
      badge.className = "badge " + (data.data_source === "offline_fallback" ? "badge-archived" : "badge-v2");
    }
    if (byId("lab-timing")) byId("lab-timing").textContent = (data.elapsed_ms || 0) + " ms";
    if (byId("lab-data-note")) byId("lab-data-note").textContent = (data.data_note || "") +
      (data.benchmark ? " Benchmark " + data.benchmark + ": " + sourceDescription(data.benchmark_source) + "." : "");
    updateStrategyDescription();
    previewPlan();
    if (byId("lab-cost-summary")) byId("lab-cost-summary").textContent = (data.cost_model && data.cost_model.summary) || "";
    if (byId("lab-headline")) byId("lab-headline").textContent = data.symbol + " · " + (data.strategy ? data.strategy.short : "");
    if (byId("lab-meta-strip")) {
      byId("lab-meta-strip").innerHTML =
        '<span class="mono">' + escapeHtml(data.start_date) + " → " + escapeHtml(data.end_date) + " (" + escapeHtml(data.sessions) + ' sessions)</span>' +
        '<span class="badge">' + escapeHtml(cur) + "</span>" +
        '<span class="badge' + (engineIsCurrent(data) ? "" : " badge-bad") + '">' + escapeHtml(data.engine_version || "engine unknown") + "</span>";
    }

    var netRet = byId("m-net-ret");
    if (netRet) { netRet.textContent = fmtPct(m.net_return_pct, true); setTone(netRet, m.net_return_pct); }
    if (byId("m-net-eq")) byId("m-net-eq").textContent = "Final " + fmtMoney(m.final_equity_net, cur, 0) + " (start " + fmtMoney(m.initial_capital, cur, 0) + ")";

    var grossRet = byId("m-gross-ret");
    if (grossRet) { grossRet.textContent = fmtPct(m.gross_return_pct, true); setTone(grossRet, m.gross_return_pct); }
    if (byId("m-gross-eq")) byId("m-gross-eq").textContent = "Gross final " + fmtMoney(m.final_equity_gross, cur, 0);

    if (byId("m-cost-drag")) byId("m-cost-drag").textContent = Number(m.cost_drag_pct || 0).toFixed(2) + " pp";
    if (byId("m-cost-amt")) byId("m-cost-amt").textContent = fmtMoney(m.cost_drag_amount, cur, 2) + " gross minus net; direct costs " + fmtMoney(m.direct_costs_total, cur, 2);

    if (byId("m-sharpe-sub")) byId("m-sharpe-sub").textContent = "Sortino " + fmtNum(m.sortino, 2) + " · Calmar " + fmtNum(m.calmar, 2);
    if (byId("m-mc-dd")) byId("m-mc-dd").textContent = fmtPct(mc.p95_drawdown_pct, false);
    if (byId("m-mc-sub")) byId("m-mc-sub").textContent = "MC P95 DD " + fmtPct(mc.p95_drawdown_pct, false) + " (" + (mc.paths || 500) + " paths)";

    function setMetric(id, text, val) {
      var el = byId(id);
      if (!el) return;
      el.textContent = text;
      if (val !== undefined) setTone(el, val);
    }
    setMetric("m-cagr", fmtPct(m.cagr_pct, true), m.cagr_pct);
    setMetric("m-sharpe", fmtNum(m.sharpe, 2), m.sharpe);
    setMetric("m-sortino", fmtNum(m.sortino, 2), m.sortino);
    setMetric("m-calmar", fmtNum(m.calmar, 2), m.calmar);
    setMetric("m-maxdd", fmtPct(m.max_drawdown_pct, false));
    setMetric("m-vol", fmtPct(m.annual_vol_pct, false));
    setMetric("m-bench", m.benchmark_return_pct === null || m.benchmark_return_pct === undefined ? "—" : fmtPct(m.benchmark_return_pct, true), m.benchmark_return_pct);
    setMetric("m-excess", m.excess_return_pct === null || m.excess_return_pct === undefined ? "—" : fmtPct(m.excess_return_pct, true), m.excess_return_pct);
    setMetric("m-winrate", fmtPct(m.win_rate_pct, false));
    setMetric("m-pf", fmtNum(m.profit_factor, 2));
    setMetric("m-trades", (m.trade_count || 0) + " · " + fmtNum(m.avg_hold_days, 1) + "d");
    setMetric("m-exposure", fmtPct(m.exposure_pct, false));

    if (byId("mc-foot-stats")) {
      byId("mc-foot-stats").textContent =
        "Terminal return: P5 " + fmtPct(mc.p5_return_pct, true) +
        " · Median P50 " + fmtPct(mc.p50_return_pct, true) +
        " · P95 " + fmtPct(mc.p95_return_pct, true) +
        "  |  P99 Worst DD: " + fmtPct(mc.p99_drawdown_pct, false);
    }

    // Cost breakdown bars
    var cbEl = byId("lab-cost-breakdown");
    var breakdown = (data.cost_model && data.cost_model.breakdown) || [];
    if (byId("cost-rates-meta") && data.cost_model) {
      byId("cost-rates-meta").textContent = data.cost_model.label + " · verified " + data.cost_model.rates_as_of;
    }
    if (cbEl) {
      if (!breakdown.length) {
        cbEl.innerHTML = '<div class="small muted">Zero transaction costs under current cost mode or zero closed trades.</div>';
      } else {
        var totalDrag = breakdown.reduce(function (acc, r) { return acc + (r.amount || 0); }, 0) || 1;
        cbEl.innerHTML = breakdown.map(function (row) {
          var pct = Math.min(100, (row.amount / totalDrag) * 100);
          return '<div class="cost-row">' +
            '<span class="cost-name">' + escapeHtml(row.label) + "</span>" +
            '<div class="cost-bar"><i style="width:' + pct.toFixed(1) + '%"></i></div>' +
            '<span class="cost-val num">' + fmtMoney(row.amount, cur, 2) + "</span>" +
            "</div>";
        }).join("") +
        '<div class="cost-row cost-row-total"><span class="cost-name">Total Direct Costs (Fees + Slippage)</span><span></span><span class="cost-val num">' +
          fmtMoney(m.direct_costs_total, cur, 2) + "</span></div>";
      }
      cbEl.innerHTML += '<p class="small">Gross − net effect: ' + fmtMoney(m.cost_drag_amount, cur, 2) +
        ' = direct costs ' + fmtMoney(m.direct_costs_total, cur, 2) + ' + sizing / compounding / exit path effect ' +
        fmtMoney(m.path_effect_amount, cur, 2) + '.</p>';
    }

    // TradeGate policy
    var pol = data.tradegate_policy || {};
    if (byId("tg-profile")) byId("tg-profile").textContent = pol.profile || "";
    if (byId("tg-yaml")) byId("tg-yaml").textContent = pol.yaml || "";

    // Trade log
    var tbody = byId("lab-trades-body");
    var trades = data.trades || [];
    var attribution = renderAttribution(data), held = attribution && attribution.open_position;
    if (tbody) {
      if (!trades.length && !held) {
        tbody.innerHTML = '<tr><td colspan="10" class="center muted">No completed trades in this window — adjust fast/slow windows or range.</td></tr>';
      } else {
        var openRow = !held ? "" : (function (o) {
          var cls = o.round_trip_net_pnl > 0 ? "pos" : (o.round_trip_net_pnl < 0 ? "neg" : "");
          return '<tr class="lab-open-row">' +
            '<td class="num small">' + escapeHtml(o.entry_date) + "</td>" +
            '<td class="num small">Open · marked ' + escapeHtml(o.mark_date) + "</td>" +
            '<td class="r num">—</td>' +
            '<td class="r num">' + fmtNum(o.qty, cur === "INR" ? 0 : 4, cur === "INR") + "</td>" +
            '<td class="r num">' + fmtMoney(o.avg_entry_price, cur, 2) + "</td>" +
            '<td class="r num">' + fmtMoney(o.mark_price, cur, 2) + " (close)</td>" +
            '<td class="r num muted">' + fmtMoney(o.fees_paid, cur, 2) + "</td>" +
            '<td class="r num ' + cls + '">' + (o.round_trip_net_pnl > 0 ? "+" : "") + fmtMoney(o.round_trip_net_pnl, cur, 2) + "</td>" +
            '<td class="r num muted">—</td>' +
            '<td><span class="chip chip-info">' + (o.resized ? "open · incl. partial sells" : "open · unrealized") + "</span></td>" +
            "</tr>";
        })(held);
        tbody.innerHTML = openRow + trades.map(function (t) {
          var cls = t.net_pnl > 0 ? "pos" : (t.net_pnl < 0 ? "neg" : "");
          return "<tr>" +
            '<td class="num small">' + escapeHtml(t.entry_date) + "</td>" +
            '<td class="num small">' + escapeHtml(t.exit_date) + "</td>" +
            '<td class="r num">' + escapeHtml(t.hold_days) + "d</td>" +
            '<td class="r num">' + fmtNum(t.qty, cur === "INR" ? 0 : 2, cur === "INR") + "</td>" +
            '<td class="r num">' + fmtMoney(t.entry_price, cur, 2) + "</td>" +
            '<td class="r num">' + fmtMoney(t.exit_price, cur, 2) + "</td>" +
            '<td class="r num muted">' + fmtMoney(t.fees, cur, 2) + "</td>" +
            '<td class="r num ' + cls + '">' + (t.net_pnl > 0 ? "+" : "") + fmtMoney(t.net_pnl, cur, 2) + "</td>" +
            '<td class="r num ' + cls + '">' + fmtPct(t.return_pct, true) + "</td>" +
            '<td><span class="chip chip-' + (t.reason === "stop_loss" ? "bad" : (t.reason === "take_profit" ? "good" : "info")) + '">' + escapeHtml(String(t.reason).replace("_", " ")) + "</span></td>" +
            "</tr>";
        }).join("");
      }
    }

    // Highlight matching quick-pick chip
    root.querySelectorAll(".qp-chip").forEach(function (chip) {
      chip.classList.toggle("active", chip.getAttribute("data-symbol") === data.symbol);
    });

    disposeLabCharts();
    renderEquityChart(data);
    renderDrawdownChart(data);
    renderMonteCarloChart(data);
    renderHeatmapChart(data);
  }

  // ------------------------------------------------------------------ Browser-local saved snapshots
  function storageStatus(message) {
    byId("lab-storage-status").textContent = message;
    byId("lab-save-next").textContent = message;
  }
  function updateSaveButtons() {
    ["lab-save-btn", "lab-summary-save"].forEach(function (id) {
      if (byId(id)) byId(id).disabled = busy || !saveable;
    });
  }
  function resultContext(message) {
    byId("lab-result-context").textContent = message;
    updateSaveButtons();
  }
  function focusResult() {
    var title = byId("lab-explanation-title");
    title.focus({ preventScroll: true });
    title.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  }
  // Replay end date: only a saved offline run (or an explicit offline URL) sets it; every other form load clears it.
  function syncReplay() {
    var input = byId("lab-end-date");
    if (!byId("lab-offline").checked) input.value = "";
    input.disabled = !byId("lab-offline").checked;
  }
  function syncForm(params, offline, endDate) {
    Object.keys(params).forEach(function (key) {
      if (key === "end_date") return;
      var field = byId("lab-form").elements.namedItem(key);
      if (field) {
        if (field.tagName === "SELECT" && !Array.from(field.options).some(function (o) { return o.value === String(params[key]); })) {
          field.add(new Option(String(params[key]), String(params[key])));
        }
        field.value = params[key];
      }
    });
    byId("lab-offline").checked = offline;
    byId("lab-end-date").value = offline && typeof endDate === "string" ? endDate : "";
    syncReplay();
    updateStrategyDescription();
  }
  function savedReplayDate(r) { return r.data_source === "offline_fallback" ? r.end_date : null; }
  function updateStrategyDescription() {
    var strategy = (catalog.strategies || []).find(function (s) { return s.id === byId("lab-strategy").value; });
    if (!strategy) return;
    byId("lab-strategy-name").textContent = strategy.name;
    byId("lab-strategy-desc").textContent = strategy.description;
  }
  function runLabel(run) {
    var r = run.result;
    return r.symbol + " / " + (r.strategy.name || r.strategy.short) + " / " + r.data_badge + " / " + r.engine_version +
      (r.replay_end_date ? " / replay to " + r.replay_end_date : "") + " / saved " + new Date(run.saved_at).toLocaleString();
  }
  // ------------------------------------------------------------------ Result basis (period, data, engine, costs)
  function engineIsCurrent(r) { return !catalog.engine_version || r.engine_version === catalog.engine_version; }
  // Same identity rules a live run must pass; a blank or malformed basis can never prove two snapshots match.
  function basisProblems(r) {
    var hash = /^[0-9a-f]{64}$/, day = /^\d{4}-\d{2}-\d{2}$/, problems = [];
    if (typeof r.engine_version !== "string" || !r.engine_version.trim()) problems.push("engine version not recorded");
    else if (catalog.engine_version &&
        (catalog.known_engine_versions || [catalog.engine_version]).indexOf(r.engine_version) < 0) {
      problems.push("engine version " + r.engine_version.slice(0, 20) + " not recognized");
    }
    if (typeof r.data_fingerprint !== "string" || !hash.test(r.data_fingerprint)) {
      problems.push("price data SHA-256 not recorded or invalid");
    }
    if (r.benchmark && (typeof r.benchmark_fingerprint !== "string" || !hash.test(r.benchmark_fingerprint))) {
      problems.push("benchmark " + r.benchmark + " SHA-256 not recorded or invalid");
    }
    if (!day.test(r.start_date || "") || !day.test(r.end_date || "") || r.start_date >= r.end_date ||
        !Number.isInteger(r.sessions) || r.sessions < 2) problems.push("tested period not recorded or invalid");
    return problems;
  }
  function shortHash(value) { return typeof value === "string" && value ? value.slice(0, 12) : "not recorded"; }
  function costBasis(r) {
    var c = r.cost_model || {}, slip = r.params && Number.isFinite(r.params.slippage_bps) ? r.params.slippage_bps : c.slippage_bps;
    return (c.label || "Cost model not recorded") + " · " + (Number.isFinite(slip) ? fmtNum(slip, 1) + " bps slippage" : "slippage not recorded") +
      " · fee rates as of " + (c.rates_as_of || "not recorded");
  }
  function basisRows(r) {
    var rows = [
      ["Tested period", r.start_date + " to " + r.end_date + " (" + r.sessions + " daily sessions)"],
      ["Price data", (r.data_badge || r.data_source) + " · SHA-256 " + shortHash(r.data_fingerprint) +
        (r.benchmark ? " · benchmark " + r.benchmark + " SHA-256 " + shortHash(r.benchmark_fingerprint) : "")],
      ["Engine", ((typeof r.engine_version === "string" && r.engine_version.trim()) || "not recorded") + (engineIsCurrent(r) ? "" :
        " · older than this site's " + catalog.engine_version + "; rules differ, so recalculate before comparing")],
      ["Costs", costBasis(r)],
      ["Starting capital", fmtMoney(r.metrics.initial_capital, r.currency, 2)]
    ];
    if (r.replay_end_date) {
      rows.push(["Replay", "Synthetic window pinned to " + r.replay_end_date + " and recalculated by " + r.engine_version +
        "; a new result, not the saved snapshot"]);
    }
    if (r.release_commit) rows.push(["Release", shortHash(r.release_commit)]);
    return rows;
  }
  // Same rows in the same order whichever run is A; a basis item only one run recorded reads "not recorded" for the other.
  function pairedBasisRows(x, y) {
    var rx = basisRows(x), ry = basisRows(y), labels = [];
    rx.concat(ry).forEach(function (row) { if (labels.indexOf(row[0]) < 0) labels.push(row[0]); });
    function value(rows, label) {
      var row = rows.find(function (r) { return r[0] === label; });
      return row ? row[1] : "not recorded";
    }
    return labels.map(function (label) { return [label, value(rx, label), value(ry, label)]; });
  }
  function renderBasis(list, r) {
    if (!list) return;
    list.replaceChildren();
    basisRows(r).forEach(function (row) {
      var dt = document.createElement("dt"), dd = document.createElement("dd");
      dt.textContent = row[0];
      dd.textContent = row[1];
      if (row[0] === "Engine" && !engineIsCurrent(r)) dd.className = "lab-basis-warn";
      list.append(dt, dd);
    });
  }
  function makeTable(headers, rows) {
    var table = document.createElement("table");
    table.className = "tbl lab-comparison-table";
    table.setAttribute("role", "table");
    var head = table.createTHead().insertRow();
    table.tHead.setAttribute("role", "rowgroup");
    head.setAttribute("role", "row");
    headers.forEach(function (text) {
      var th = document.createElement("th");
      th.textContent = text;
      th.scope = "col";
      th.setAttribute("role", "columnheader");
      head.appendChild(th);
    });
    var body = table.createTBody();
    body.setAttribute("role", "rowgroup");
    rows.forEach(function (row) {
      var tr = body.insertRow();
      tr.setAttribute("role", "row");
      row.forEach(function (value, index) {
        if (!index) {
          var heading = document.createElement("th");
          heading.scope = "row"; heading.setAttribute("role", "rowheader");
          heading.textContent = value; tr.appendChild(heading);
        } else {
          var cell = tr.insertCell(), label = document.createElement("span"), text = document.createElement("span");
          cell.setAttribute("role", "cell");
          label.className = "comparison-value-label";
          label.setAttribute("aria-hidden", "true"); label.textContent = headers[index];
          text.className = "comparison-value"; text.textContent = value;
          cell.append(label, text);
        }
      });
    });
    var wrap = document.createElement("div");
    wrap.className = "tbl-wrap lab-comparison-wrap";
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", "Backtest comparison: " + headers[0]);
    wrap.appendChild(table);
    return wrap;
  }
  function renderComparison(runs) {
    var box = byId("lab-comparison");
    box.replaceChildren();
    var a = runs.find(function (r) { return r.id === byId("lab-compare-a").value; });
    var b = runs.find(function (r) { return r.id === byId("lab-compare-b").value; });
    [a, b].forEach(function (run, index) {
      byId("lab-compare-" + (index ? "b" : "a") + "-description").textContent = run ?
        "Saved run " + (runs.indexOf(run) + 1) + ": " + runLabel(run) : "Choose a saved run to see its full details.";
    });
    if (!a || !b || a.id === b.id) {
      box.textContent = "Choose two different saved runs to compare.";
      return;
    }
    var x = a.result, y = b.result, differences = window.LabStorage.differences(x, y);
    var note = document.createElement("p");
    var invalid = [[a, "A"], [b, "B"]].map(function (pair) { return [pair, basisProblems(pair[0].result)]; })
      .filter(function (entry) { return entry[1].length; });
    if (invalid.length || x.engine_version !== y.engine_version) {
      // Different engine rules (warm-up, sizing, fees) or an unknown basis: never show results side by side or ranked.
      note.className = "lab-comparison-blocked";
      note.textContent = invalid.length ?
        "Not comparable: " + invalid.map(function (entry) {
          return "Run " + entry[0][1] + " has an incomplete basis (" + entry[1].join("; ") + ")";
        }).join(". ") + ". Without a recorded engine and valid price data snapshot, matching inputs and data cannot be " +
          "verified. No performance figures or ranking are shown. Both saved snapshots are kept unchanged." :
        "Not comparable: Run A was calculated by " + x.engine_version + " and Run B by " + y.engine_version +
        ". Engine rules changed, so identical settings can produce different trades, costs and returns. No performance " +
        "figures or ranking are shown. Both saved snapshots are kept unchanged.";
      box.appendChild(note);
      box.appendChild(makeTable(["Basis", "Run A", "Run B"], pairedBasisRows(x, y)));
      var stale = [[a, "A"], [b, "B"]].filter(function (pair) {
        return !engineIsCurrent(pair[0].result) || basisProblems(pair[0].result).length;
      });
      var help = document.createElement("p");
      help.className = "small";
      help.textContent = stale.length ?
        "To compare, load the run's settings, choose Run Simulation to recalculate with " + catalog.engine_version +
          ", save it, then compare two complete current-engine snapshots." :
        "Recalculate both runs with the same engine before comparing.";
      box.appendChild(help);
      var actions = document.createElement("div");
      actions.className = "lab-recovery-actions";
      stale.forEach(function (pair) {
        var load = document.createElement("button");
        load.type = "button"; load.className = "btn btn-ghost";
        load.textContent = "Load Run " + pair[1] + " settings to recalculate";
        load.addEventListener("click", function () {
          if (busy) { storageStatus("Wait for the running simulation before loading saved settings."); return; }
          var replay = savedReplayDate(pair[0].result);
          syncForm(pair[0].result.params, pair[0].result.data_source === "offline_fallback", replay);
          previewPlan();
          storageStatus("Run " + pair[1] + " settings loaded. Choose Run Simulation to recalculate with " + catalog.engine_version +
            (byId("lab-end-date").value ? " on the same synthetic window ending " + byId("lab-end-date").value : "") +
            "; the saved " + ((pair[0].result.engine_version || "").trim() || "unrecorded-engine") + " snapshot is unchanged.");
          byId("lab-submit-btn").focus();
        });
        actions.appendChild(load);
      });
      if (stale.length) box.appendChild(actions);
      return;
    }
    note.textContent = differences.length ?
      "Not like-for-like: data or settings differ below. These are descriptive results, not a ranking. Currency amounts must not be subtracted across currencies." :
      "Matching inputs and data snapshots. Historical simulations are not predictions.";
    box.appendChild(note);
    box.appendChild(metricTable(x, y, "Run A", "Run B"));
    if (differences.length) box.appendChild(makeTable(["Different input / data", "Run A", "Run B"], differences));
  }
  function metricTable(x, y, first, second, includeBenchmark = true) {
    var bx = basisRows(x), by = basisRows(y);
    return makeTable(["Metric", first + " (" + x.currency + ")", second + " (" + y.currency + ")"],
      [["Source", x.data_badge, y.data_badge],
        ["Period", x.start_date + " to " + x.end_date, y.start_date + " to " + y.end_date],
        ...bx.filter(function (row) { return ["Price data", "Engine", "Costs"].indexOf(row[0]) >= 0; }).map(function (row) {
          return [row[0], row[1], by.find(function (other) { return other[0] === row[0]; })[1]];
        }),
        ["Net return", fmtPct(x.metrics.net_return_pct, true), fmtPct(y.metrics.net_return_pct, true)],
        ...(includeBenchmark ? [
          ["Benchmark (before costs)", fmtPct(x.metrics.benchmark_return_pct, true), fmtPct(y.metrics.benchmark_return_pct, true)],
          ["Net minus benchmark (percentage points)", fmtNum(x.metrics.excess_return_pct, 2), fmtNum(y.metrics.excess_return_pct, 2)]
        ] : []),
        ["Gross return", fmtPct(x.metrics.gross_return_pct, true), fmtPct(y.metrics.gross_return_pct, true)],
        ["Final net equity", fmtMoney(x.metrics.final_equity_net, x.currency, 2), fmtMoney(y.metrics.final_equity_net, y.currency, 2)],
        ["Gross minus net effect", fmtMoney(x.metrics.cost_drag_amount, x.currency, 2), fmtMoney(y.metrics.cost_drag_amount, y.currency, 2)],
        ["Fees", fmtMoney(x.metrics.statutory_fees_total, x.currency, 2), fmtMoney(y.metrics.statutory_fees_total, y.currency, 2)],
        ["Slippage", fmtMoney(x.metrics.slippage_total, x.currency, 2), fmtMoney(y.metrics.slippage_total, y.currency, 2)],
        ["Path effect", fmtMoney(x.metrics.path_effect_amount, x.currency, 2), fmtMoney(y.metrics.path_effect_amount, y.currency, 2)],
        ["Max drawdown", fmtPct(x.metrics.max_drawdown_pct), fmtPct(y.metrics.max_drawdown_pct)],
        ["Sharpe", fmtNum(x.metrics.sharpe, 2), fmtNum(y.metrics.sharpe, 2)],
        ["Completed trades", x.metrics.trade_count, y.metrics.trade_count]]);
  }
  function renderSaved() {
    try {
      var state = window.LabStorage.inspect(window.localStorage), runs = state.runs;
      var list = byId("lab-saved-list");
      list.replaceChildren();
      if (!runs.length && !state.unsupported.length) list.textContent = "No saved runs yet.";
      runs.forEach(function (run, index) {
        var row = document.createElement("p"), label = document.createElement("span");
        label.textContent = "Saved run " + (index + 1) + ": " + runLabel(run);
        row.appendChild(label);
        var open = document.createElement("button");
        open.type = "button"; open.className = "btn btn-ghost"; open.textContent = "Open";
        open.setAttribute("aria-label", "Open " + runLabel(run));
        open.addEventListener("click", function () {
          if (busy) { storageStatus("Wait for the running simulation before opening a saved run."); return; }
          syncForm(run.result.params, run.result.data_source === "offline_fallback", savedReplayDate(run.result));
          renderResult(run.result);
          saveable = true;
          announceResult(run.result);
          resultContext("Viewing saved snapshot: " + runLabel(run) + ". No market data was fetched." +
            (engineIsCurrent(run.result) ? "" : " Calculated by " + run.result.engine_version + "; this site now uses " +
              catalog.engine_version + ", whose rules can give different results. Choose Run Simulation to recalculate " +
              "these settings; the saved snapshot stays unchanged."));
          byId("lab-save-next").textContent = "Saved snapshot opened. Compare saved runs, or change settings to run another simulation.";
          showError("");
          focusResult();
        });
        row.appendChild(open);
        var remove = document.createElement("button");
        remove.type = "button"; remove.className = "btn btn-ghost"; remove.textContent = "Remove";
        remove.setAttribute("aria-label", "Remove " + runLabel(run));
        remove.addEventListener("click", function () {
          if (!window.confirm("Remove this saved backtest from this browser?")) return;
          try {
            window.LabStorage.remove(window.localStorage, run.id);
            renderSaved();
            storageStatus("Saved run removed from this browser.");
          } catch (e) { renderSaved(); storageStatus(e.message); }
        });
        row.appendChild(remove);
        list.appendChild(row);
      });
      if (state.unsupported.length) {
        var kept = document.createElement("p");
        kept.className = "small lab-basis-warn";
        kept.textContent = state.unsupported.length + (state.unsupported.length === 1 ? " saved item" : " saved items") +
          " from an older or incompatible Lab version cannot be opened or compared. " +
          (state.unsupported.length === 1 ? "It is" : "They are") + " kept unchanged in this browser until you remove " +
          (state.unsupported.length === 1 ? "it." : "them.");
        list.appendChild(kept);
      }
      state.unsupported.forEach(function (item, n) {
        var raw = item.run && item.run.result, row = document.createElement("p"), label = document.createElement("span");
        var described = raw && typeof raw.symbol === "string" ? raw.symbol.slice(0, 20) +
          (typeof raw.engine_version === "string" ? " / " + raw.engine_version.slice(0, 20) : " / engine not recorded") : "unlabelled item";
        label.textContent = "Unsupported saved item " + (n + 1) + ": " + described;
        row.appendChild(label);
        var drop = document.createElement("button");
        drop.type = "button"; drop.className = "btn btn-ghost"; drop.textContent = "Remove";
        drop.setAttribute("aria-label", "Remove unsupported saved item " + (n + 1));
        drop.addEventListener("click", function () {
          if (!window.confirm("Remove this unsupported saved item from this browser? It cannot be recovered.")) return;
          try {
            window.LabStorage.removeUnsupported(window.localStorage, item.index, item.snapshot);
            renderSaved();
            storageStatus("Unsupported saved item removed from this browser.");
          } catch (e) { renderSaved(); storageStatus(e.message); }
        });
        row.appendChild(drop);
        list.appendChild(row);
      });
      ["lab-compare-a", "lab-compare-b"].forEach(function (id, index) {
        var select = byId(id), previous = select.value;
        select.replaceChildren(new Option("Choose a saved run", ""));
        runs.forEach(function (run, index) { select.add(new Option("Saved run " + (index + 1), run.id)); });
        select.value = runs.some(function (r) { return r.id === previous; }) ? previous :
          (runs.length >= 2 ? runs[index].id : "");
        select.onchange = function () { renderComparison(runs); };
      });
      renderComparison(runs);
    } catch (e) { storageStatus(e.message); }
  }
  function saveCurrent() {
    if (!saveable || busy || !currentResult) return;
    try {
      var runs = window.LabStorage.save(window.localStorage, currentResult);
      renderSaved();
      storageStatus("Full result saved in this browser, including settings, charts and data provenance.");
      byId("lab-save-next").textContent = runs.length >= 2 ?
        "Saved. Choose Compare saved runs to review two snapshots side by side." :
        "Saved. Change a setting and run another simulation, then save it and choose Compare saved runs.";
    } catch (e) { storageStatus(e.message); }
  }
  byId("lab-save-btn").addEventListener("click", saveCurrent);
  byId("lab-summary-save").addEventListener("click", saveCurrent);
  byId("lab-retry-btn").addEventListener("click", function () {
    byId("lab-offline").checked = false;
    syncReplay();
    runBacktest();
  });
  byId("lab-sample-btn").addEventListener("click", function () {
    byId("lab-offline").checked = true;
    syncReplay();
    runBacktest();
  });
  byId("lab-offline").addEventListener("change", syncReplay);
  window.addEventListener("storage", function () { renderSaved(); });

  // ------------------------------------------------------------------ Query execution (GET only)
  function collectQuery() {
    var form = byId("lab-form");
    var fd = new FormData(form);
    var qs = new URLSearchParams();
    fd.forEach(function (val, key) {
      var s = String(val || "").trim();
      if (s !== "") qs.set(key, s);
    });
    return qs;
  }

  async function requestRun(qs, signal) {
    var response = await fetch("/api/lab/run?" + qs, { headers: { "Accept": "application/json" }, signal: signal });
    var data = await response.json();
    if (response.status !== 200 || !data || !data.ok) {
      var error = new Error((data && data.error) || ("HTTP " + response.status));
      error.code = data && data.code;
      throw error;
    }
    return data;
  }

  function runBacktest() {
    if (busy) return;
    previewPlan();
    showError("");
    if (isStaticDemo()) {
      showError("Static HTML export shows the pre-computed snapshot. Open the live Trading Desk container to run custom tickers.");
      return;
    }
    if (!byId("lab-form").reportValidity()) return;
    var qs = collectQuery();
    try {
      window.history.replaceState(null, "", "/lab?" + qs.toString());
    } catch (e) { /* navigation can be restricted in embedded previews */ }
    setBusy(true);
    requestRun(qs)
      .then(function (data) {
        renderResult(data);
        saveable = true;
        announceResult(data);
        resultContext(data.replay_end_date ?
          "Completed replay: " + data.symbol + " synthetic window ending " + data.replay_end_date + " recalculated by " +
            data.engine_version + ". This is a new result; saved snapshots are unchanged. Save it to compare with other " +
            data.engine_version + " runs." :
          "Completed user run: " + data.symbol + " / " + data.data_badge +
          " / " + new Date().toLocaleString() + ". Save to revisit after reload; form edits do not change this result.");
        focusResult();
      })
      .catch(function (err) {
        showError(err.message || "Backtest failed");
        announceResult(null);
        byId("lab-recovery").hidden = !(err.code === "market_data_unavailable" || err.name === "TypeError");
        saveable = false;
        resultContext(currentResult ?
          "Latest attempt failed. Showing the previous completed result below, not a result for the latest attempt." :
          "No completed backtest yet. Retry or explicitly select a synthetic sample.");
        if (currentResult) byId("lab-explanation-title").textContent = "Previous completed backtest — latest attempt failed";
      })
      .finally(function () {
        setBusy(false);
      });
  }

  // The comparison has its own result; never replace the single-run save/export target.
  var second = byId("research-second"), status = byId("research-status");
  var report = byId("research-report"), cancel = byId("research-cancel");
  var controller, record, reviewedQuery;
  var withoutBenchmark = byId("research-no-benchmark");
  var goal = byId("research-goal"), feedback = byId("research-feedback");
  var draft = byId("research-draft"), stopDraft = byId("research-stop"), planning;
  var setup, setupPanel = byId("research-setup-panel"), setupStatus = byId("research-setup-status");
  var setupButton = byId("research-setup"), setupCancel = byId("research-setup-cancel"), progress = byId("research-progress");

  function describeAvailability(state) {
    setupPanel.hidden = state !== "downloadable";
    if (state === "downloadable") return "Model not installed. No download started. Set up below or use manual settings.";
    if (state === "downloading") return "Browser model already downloading. Try Draft again when ready or use manual settings.";
    return "On-device model unavailable. No download started. Use the manual Lab settings.";
  }
  function finishSetup(message) {
    setup = null;
    setupStatus.textContent = message;
    setupCancel.hidden = progress.hidden = true;
    setupButton.hidden = false;
    setupButton.disabled = draft.disabled = busy;
    if (serverDraft) serverDraft.disabled = busy;
  }
  setupCancel.onclick = function () {
    if (!setup) return;
    setup.abort();
    finishSetup("Setup request cancelled. The browser may continue a shared download. Use Draft to check again.");
    setupPanel.hidden = true;
  };
  window.addEventListener("pagehide", setupCancel.onclick);
  setupButton.onclick = async function () {
    if (setup || busy || setupPanel.hidden) return;
    setup = new AbortController();
    var signal = setup.signal, api = globalThis.LanguageModel;
    setupButton.hidden = draft.disabled = true;
    if (serverDraft) serverDraft.disabled = true;
    setupCancel.hidden = progress.hidden = false;
    progress.removeAttribute("value");
    feedback.textContent = "";
    setupStatus.textContent = "Checking browser setup…";
    try {
      var state = await api.availability();
      if (signal.aborted) return;
      if (state === "downloadable") {
        setupStatus.textContent = "Waiting for the browser to prepare the model…";
        var model = await api.create({
          signal,
          monitor: function (monitor) {
            monitor.addEventListener("downloadprogress", function (event) {
              if (signal.aborted || !setup || setup.signal !== signal || !Number.isFinite(event.loaded)) return;
              progress.value = event.loaded;
              setupStatus.textContent = event.loaded >= 1 ? "Download complete. Preparing model…" :
                "Downloading browser model: " + Math.floor(progress.value * 100) + "%";
            }, { signal });
          }
        });
        model.destroy();
        if (signal.aborted) return;
        state = await api.availability();
      }
      if (signal.aborted) return;
      setupPanel.hidden = true;
      finishSetup(state === "available" ? "Model ready. Choose Draft on device separately to use your goal." :
        state === "downloadable" ? "Setup did not finish. Try Draft to check again or use manual settings." :
          describeAvailability(state));
    } catch (error) {
      if (signal.aborted) return;
      setupPanel.hidden = true;
      var reason = { NotAllowedError: "Browser permission denied.", QuotaExceededError: "Insufficient browser quota.",
        AbortError: "Browser interrupted setup.", NotSupportedError: "Setup is not supported in this browser." };
      finishSetup((reason[error.name] || "Browser setup failed.") + " Check browser settings, storage and network or continue manually.");
    }
  };

  // The model proposes identifiers only. Require independent, unambiguous evidence in the goal.
  var strategyNames = {
    dual_ema: /\bdual[- ]ema(?: trend)?\b/gi,
    rsi_reversion: /\brsi(?: mean)?(?: reversion)?\b/gi,
    mtf_regime_momentum: /\b(?:mtf(?: sma \+ ema)?|multi[- ]timeframe momentum)\b/gi,
    bollinger_breakout: /\bbollinger(?: band)?(?: breakout)?\b/gi,
    vol_target_trend: /\bvol(?:atility)?[- ]target(?:ed)?(?: trend)?\b/gi
  };
  var costNames = {
    india_delivery: /\b(?:india(?:n)? )?(?:nse )?delivery\b/gi,
    india_intraday: /\b(?:india(?:n)? )?(?:nse )?intraday\b/gi,
    us_zero: /\b(?:us )?zero[- ]commission\b/gi
  };
  function planSchema() {
    var strategy = { type: "string", enum: catalog.strategies.map(function (s) { return s.id; }) };
    var properties = {
      clear: { type: "boolean" }, symbol: { type: "string" }, first: strategy, second: strategy,
      range: { type: "string", enum: ["1y", "2y", "5y"] },
      benchmark: { type: "string", enum: ["^NSEI", "NIFTYBEES.NS", "SPY", "QQQ", "NONE"] },
      cost_mode: { type: "string", enum: Object.keys(costNames) }, slippage_bps: { type: "number" }
    };
    return { type: "object", properties: properties, required: Object.keys(properties), additionalProperties: false };
  }
  function validProposal(p, schema, text) {
    if (!p || p.clear !== true || Object.keys(p).length !== schema.required.length ||
        !schema.required.every(function (key) {
          var rule = schema.properties[key];
          return typeof p[key] === rule.type && (!rule.enum || rule.enum.includes(p[key]));
        }) || !/^[A-Z0-9][A-Z0-9-]*(\.(NS|BO))?$/.test(p.symbol) || p.symbol.length > 20 ||
        p.first === p.second || p.symbol === p.benchmark || p.slippage_bps < 0 || p.slippage_bps > 200) return false;
    var india = indiaTicker(p.symbol);
    if ((p.benchmark !== "NONE" && indiaTicker(p.benchmark) !== india) ||
        !catalog.cost_modes.some(function (m) { return m.id === p.cost_mode && m.market === (india ? "IN" : "US"); })) return false;
    var rest = text.trim().replace(/[.?]$/, "");
    function take(pattern, expected) {
      var matches = Array.from(rest.matchAll(pattern));
      if (matches.length !== 1 || !expected(matches[0])) return false;
      rest = rest.replace(pattern, " ");
      return true;
    }
    // Bind units and modifiers before removing other clauses can join unrelated words.
    var slippage = /\b(?:(\d+(?:\.\d+)?)\s*(?:bps|basis points?)\s+(?:of\s+)?slippage|slippage\s+(?:(?:of|at)\s+)?(\d+(?:\.\d+)?)\s*(?:bps|basis points?))\b/gi;
    var period = /\b(?:over\s+(?:the\s+)?(?:last\s+)?)?([125])\s*(?:y|years?|yrs?)\b/gi;
    if (!take(slippage, function (m) { return Number(m[1] || m[2]) === p.slippage_bps; })) return false;
    if (!take(/\b(?:on|for|ticker)\s+(?![125]\s*(?:y|years?|yrs?)\b)([a-z0-9][a-z0-9.-]*)(?=\s|,|$)/gi, function (m) {
      return m[1].toUpperCase() === p.symbol;
    })) return false;
    if (!take(/\b(?:against|benchmark(?:ed)?(?: to)?)\s+(\^NSEI|NIFTYBEES\.NS|SPY|QQQ)\b|\b(?:no|without(?: a)?)\s+benchmark\b/gi,
      function (m) { return (m[1] || "NONE").toUpperCase() === p.benchmark; })) return false;
    if (!take(period, function (m) { return m[1] + "y" === p.range && text.includes(m[0]); }) ||
        !take(costNames[p.cost_mode], function () { return true; })) return false;
    var first = rest.search(strategyNames[p.first]), secondIndex = rest.search(strategyNames[p.second]);
    if (first < 0 || secondIndex <= first || rest.match(strategyNames[p.first]).length !== 1 ||
        rest.match(strategyNames[p.second]).length !== 1 ||
        !/\b(?:and|versus|vs)\b|,/i.test(rest.slice(first, secondIndex))) return false;
    rest = rest.replace(strategyNames[p.first], " ").replace(strategyNames[p.second], " ");
    return !rest.replace(/\b(compare|please|test|backtest|versus|vs|and|with|using|for|the|last|at|of|after|costs?)\b|[\s,]/gi, "");
  }
  function cancelPlanning(message) {
    if (!planning) return;
    feedback.textContent = message;
    planning.abort();
  }
  stopDraft.onclick = function () { cancelPlanning("Draft cancelled. Settings unchanged."); };
  window.addEventListener("pagehide", stopDraft.onclick);
  function invalidateDraft() { cancelPlanning("Inputs changed. Draft discarded."); }
  goal.addEventListener("input", function () {
    if (planning) invalidateDraft();
    else feedback.textContent = "Goal not applied. Draft on device or edit the plan manually. Run uses only the settings shown.";
  });
  var serverDraft = byId("research-server-draft");
  draft.onclick = function () { draftPlan(false); };
  if (serverDraft) serverDraft.onclick = function () { draftPlan(true); };
  async function draftPlan(useServer) {
    if (busy || planning || setup) return;
    var text = goal.value.trim(), api = globalThis.LanguageModel;
    setupPanel.hidden = true;
    setupStatus.textContent = "";
    if (isStaticDemo() || (!useServer && (!api || !api.availability || !api.create))) {
      feedback.textContent = describeAvailability("unavailable");
      return;
    }
    planning = new AbortController();
    var signal = planning.signal, session, schema = planSchema();
    var snapshot = researchQuery().toString() + "&second=" + second.value;
    var timer = setTimeout(function () { cancelPlanning("Draft timed out. Use manual settings or try again."); }, 15000);
    var aborted = new Promise(function (_, reject) {
      signal.addEventListener("abort", function () { reject(signal.reason); }, { once: true });
    });
    setBusy(true);
    stopDraft.hidden = false;
    try {
      if (!useServer) {
        feedback.textContent = "Checking the local model…";
        var state = await Promise.race([api.availability(), aborted]);
        signal.throwIfAborted();
        if (state !== "available") {
          feedback.textContent = describeAvailability(state);
          return;
        }
      }
      if (!text || text.length > 360) { feedback.textContent = "Enter a goal of 1 to 360 characters."; return; }
      var p;
      if (useServer) {
        feedback.textContent = "Requesting a draft from the configured planner…";
        var response = await Promise.race([fetch("/api/lab/ai/draft", {
          method: "POST", headers: { "Content-Type": "application/json" }, signal,
          body: JSON.stringify({ goal: text })
        }), aborted]);
        var envelope = await Promise.race([response.json(), aborted]);
        if (!response.ok || envelope.ok !== true) {
          feedback.textContent = envelope.error || "Configured draft failed. Settings unchanged.";
          return;
        }
        p = envelope.proposal;
      } else {
        feedback.textContent = "Drafting on this device…";
        var creating = api.create({ signal }).then(function (model) {
          if (signal.aborted) { model.destroy(); signal.throwIfAborted(); }
          session = model;
          return model;
        });
        await Promise.race([creating, aborted]);
        signal.throwIfAborted();
        var prompt = "Extract an English backtest comparison as JSON. Use only explicit settings. " +
          "Set clear=false for ambiguous, missing, unsupported or additional instructions. Preserve strategy order. " +
          "Use uppercase ticker and benchmark, NONE for no benchmark. Never predict performance. Goal: " + JSON.stringify(text);
        var raw = await Promise.race([session.prompt(prompt, { signal, responseConstraint: schema }), aborted]);
        // Flat scalar schema: additional separators mean duplicate keys or nested values.
        p = typeof raw === "string" && raw.length <= 1024 && raw.split(":").length === schema.required.length + 1 ?
          JSON.parse(raw) : null;
      }
      signal.throwIfAborted();
      if (text !== goal.value.trim() || snapshot !== researchQuery().toString() + "&second=" + second.value) {
        invalidateDraft();
        return;
      }
      if (!validProposal(p, schema, text)) {
        feedback.textContent = "Could not verify one clear plan. Follow the example or edit settings manually.";
        return;
      }
      syncForm({ symbol: p.symbol, strategy: p.first, range: p.range, benchmark: p.benchmark,
        cost_mode: p.cost_mode, slippage_bps: p.slippage_bps }, byId("lab-offline").checked);
      second.value = p.second;
      planning = null;
      previewPlan();
      feedback.textContent = "Draft applied. Review capital, risk and source (unchanged), then choose Run comparison.";
    } catch (error) {
      if (!signal.aborted) feedback.textContent = (useServer ? "Configured" : "Local") +
        " draft failed. Settings unchanged. Use manual settings or try again.";
    } finally {
      clearTimeout(timer);
      planning = null;
      stopDraft.hidden = true;
      setBusy(false);
      if (session) session.destroy();
    }
  }

  function indiaTicker(symbol) {
    return /(\.NS|\.BO)$|^\^(NSEI|BSESN|NSEBANK|CNXIT)$|^NIFTY/i.test(symbol);
  }
  function researchQuery() {
    var query = collectQuery();
    var symbol = query.get("symbol") || "";
    if (/^[a-z0-9^.-]+$/i.test(symbol)) query.set("symbol", symbol.toUpperCase());
    if (query.get("benchmark") === "AUTO") {
      query.set("benchmark", indiaTicker(query.get("symbol")) ? "^NSEI" : "SPY");
    }
    return query;
  }
  function previewPlan() {
    invalidateDraft();
    withoutBenchmark.hidden = true;
    var q = researchQuery();
    var cost = (catalog.cost_modes || []).find(function (m) { return m.id === q.get("cost_mode"); });
    if (cost) byId("lab-cost-summary").textContent = cost.summary;
    reviewedQuery = q.toString() + "&second=" + second.value;
    byId("research-preview").textContent = [
      q.has("offline") ? "Synthetic prices (not market data)" + (q.has("end_date") ? " ending " + q.get("end_date") : "") :
        "Yahoo market data",
      q.get("symbol") + " / " + q.get("range"),
      byId("lab-strategy").selectedOptions[0].text + " vs " + second.selectedOptions[0].text,
      q.get("benchmark") === "NONE" ? "No benchmark · all ticker rows retained" : "Benchmark: " + q.get("benchmark") + " before costs",
      "Capital " + q.get("capital") + (indiaTicker(q.get("symbol")) ? " INR" : " USD") + " / " +
        (cost ? cost.label : q.get("cost_mode")) + " / " + q.get("slippage_bps") + " bps slippage",
      "Fast/slow " + q.get("fast_window") + "/" + q.get("slow_window") + " / RSI(" + q.get("rsi_period") +
        ") " + q.get("rsi_oversold") + "/" + q.get("rsi_overbought"),
      "Position " + q.get("position_size_pct") + "% / stop " + q.get("stop_loss_pct") + "% / target " + q.get("take_profit_pct") + "%"
    ].join(" · ");
    if (!controller) status.textContent = report.hidden ? "" : "The completed report keeps its original settings. Run again to update it.";
  }

  function checkMetrics(data) {
    var m = data.metrics, capital = data.params.capital;
    var fields = ["net_return_pct", "gross_return_pct",
      "max_drawdown_pct", "sharpe", "trade_count", "initial_capital", "final_equity_net", "final_equity_gross",
      "statutory_fees_total", "slippage_total", "direct_costs_total", "path_effect_amount", "cost_drag_amount", "cost_drag_pct"];
    if (data.benchmark) fields.push("benchmark_return_pct", "excess_return_pct");
    if (!m || !fields.every(function (key) { return Number.isFinite(m[key]); }) ||
        (!data.benchmark && (m.benchmark_return_pct !== null || m.excess_return_pct !== null)) ||
        !Number.isInteger(m.trade_count) || m.trade_count < 0 || m.trade_count >= data.sessions ||
        m.statutory_fees_total < 0 || m.slippage_total < 0 || m.max_drawdown_pct > 0 || m.max_drawdown_pct < -100) {
      throw new Error("Incomplete or invalid performance metrics.");
    }
    var e = data.entries;
    if (!e || !["attempted", "filled", "unaffordable", "rounded_to_zero"].every(function (key) {
      return Number.isInteger(e[key]) && e[key] >= 0;
    }) || e.attempted > data.sessions - data.strategy.required_sessions + 1 ||
        e.attempted !== e.filled + e.unaffordable + e.rounded_to_zero ||
        e.filled < m.trade_count || e.filled > m.trade_count + 1 ||
        (!e.filled && (m.net_return_pct || m.direct_costs_total || m.max_drawdown_pct))) {
      throw new Error("Missing or inconsistent buy execution counts.");
    }
    // Allow one last digit for independently rounded differences, plus floating-point noise.
    function matches(actual, expected, tolerance) {
      return Math.abs(actual - expected) <= tolerance + 1e-7;
    }
    // Equity is rounded to cents and returns to hundredths of a percentage point.
    var returnTolerance = 0.005 + 0.5 / capital;
    var costs = data.cost_model.breakdown;
    if (!Array.isArray(costs) || !costs.every(function (row) {
      return typeof row.key === "string" && Number.isFinite(row.amount) && row.amount >= 0;
    })) throw new Error("Invalid cost breakdown.");
    var slip = 0, fees = 0;
    costs.forEach(function (row) {
      if (row.key === "slippage") slip += row.amount;
      else fees += row.amount;
    });
    if (!matches(m.initial_capital, capital, 0.005) ||
        !matches(m.net_return_pct, (m.final_equity_net / capital - 1) * 100, returnTolerance) ||
        !matches(m.gross_return_pct, (m.final_equity_gross / capital - 1) * 100, returnTolerance) ||
        (data.benchmark && !matches(m.excess_return_pct, m.net_return_pct - m.benchmark_return_pct, 0.01)) ||
        !matches(m.cost_drag_pct, m.gross_return_pct - m.net_return_pct, 0.01) ||
        !matches(m.cost_drag_amount, m.final_equity_gross - m.final_equity_net, 0.01) ||
        !matches(m.statutory_fees_total, fees, 0) || !matches(m.slippage_total, slip, 0) ||
        !matches(m.direct_costs_total, fees + slip, 0) ||
        !matches(m.path_effect_amount, m.cost_drag_amount - m.direct_costs_total, 0)) {
      throw new Error("Returns, equity or cost totals do not reconcile.");
    }
    var series = data.charts["lab-equity"].series;
    var history = series[data.benchmark ? 2 : 0].data;
    var drawdown = data.charts["lab-drawdown"].series[0].data;
    if (series.length !== (data.benchmark ? 3 : 2) || history.length !== data.sessions || drawdown.length !== data.sessions ||
        history[0][0] !== data.start_date || history[history.length - 1][0] !== data.end_date ||
        history[0][1] !== 100 || !history.every(function (point, i) {
          return Number.isFinite(point[1]) && point[0] === drawdown[i][0] && Number.isFinite(drawdown[i][1]) &&
            (!i || point[0] > history[i - 1][0]);
        }) || !matches(history[history.length - 1][1] - 100, data.benchmark ? m.benchmark_return_pct : m.net_return_pct, 0.01) ||
        Math.min.apply(null, drawdown.map(function (point) { return point[1]; })) !== m.max_drawdown_pct) {
      throw new Error("Benchmark or drawdown history does not match the report.");
    }
  }

  var sourceBadges = { offline_fallback: "Offline Synthetic Preview", live_yahoo: "Live Market Data",
    cached_yahoo: "Live Market Data · 15m Cache" };
  function benchmarkSourceLabel(source) {
    return source === "offline_fallback" ? "Synthetic Preview" : sourceBadges[source];
  }

  function checkRun(data, q) {
    var sources = q.has("offline") ? ["offline_fallback"] : ["live_yahoo", "cached_yahoo"];
    var market = indiaTicker(q.get("symbol")) ? "IN" : "US";
    var currency = market === "IN" ? "INR" : "USD";
    function identity(meta, symbol) {
      return q.has("offline") ? meta === null : meta && meta.symbol === symbol && meta.currency === currency &&
        catalog.yahoo_exchanges[market].includes(meta.exchange);
    }
    var hasBenchmark = q.get("benchmark") !== "NONE";
    if (!sources.includes(data.data_source) || !identity(data.instrument, q.get("symbol")) ||
        data.benchmark !== (hasBenchmark ? q.get("benchmark") : null) ||
        (hasBenchmark ? !sources.includes(data.benchmark_source) || !identity(data.benchmark_instrument, data.benchmark) :
          data.benchmark_source !== null || data.benchmark_instrument !== null || data.benchmark_fingerprint !== null ||
          data.benchmark_covers_sessions !== false || data.benchmark_missing_dates !== null || data.benchmark_provisional_date !== null) ||
        data.currency !== currency || data.market !== market || data.params.market !== market ||
        data.data_badge !== sourceBadges[data.data_source]) {
      throw new Error("Unexpected ticker or benchmark source.");
    }
    function validDate(value) {
      return typeof value === "string" && /^\d{4}-\d\d-\d\d$/.test(value) && Number.isFinite(Date.parse(value)) &&
        new Date(value).toISOString().slice(0, 10) === value;
    }
    var fingerprint = /^[0-9a-f]{64}$/;
    var missing = data.benchmark_missing_dates;
    var flagged = data.flat_zero_volume_dates;
    if (!Array.isArray(flagged) || !flagged.every(validDate)) throw new Error("Missing ticker price quality evidence.");
    if (flagged.length) {
      throw new Error(data.symbol + " has unresolved flat, zero-volume prices on " + flagged.join(", ") +
        ". Try a lookback or ticker with valid prices, or use Offline for a synthetic preview.");
    }
    if (hasBenchmark && Array.isArray(missing) && missing.length && missing.every(validDate)) {
      withoutBenchmark.hidden = false;
      throw new Error(data.benchmark + " lacks valid prices for " + missing.join(", ") +
        ". Choose a benchmark covering every session or review a new plan without one.");
    }
    if ((hasBenchmark && (data.benchmark_covers_sessions !== true || !Array.isArray(missing) || missing.length ||
          typeof data.benchmark_fingerprint !== "string" || !fingerprint.test(data.benchmark_fingerprint))) ||
        ![data.provisional_date, data.benchmark_provisional_date].every(function (d) { return d === null || validDate(d); }) ||
        typeof data.data_fingerprint !== "string" ||
        !fingerprint.test(data.data_fingerprint) || !validDate(data.start_date) || !validDate(data.end_date) ||
        data.start_date >= data.end_date || !Number.isInteger(data.sessions) || data.sessions < 2 ||
        typeof data.engine_version !== "string" || !data.engine_version.trim()) {
      throw new Error("Missing data identity or benchmark coverage. Choose a benchmark covering every session.");
    }
    for (var [key, value] of q) {
      if (key === "offline") continue;
      if (key === "end_date") {
        if (data.replay_end_date !== value || data.end_date !== value) throw new Error("Run settings changed: end_date.");
        continue;
      }
      var actual = data.params[key];
      var textual = ["symbol", "strategy", "range", "benchmark", "cost_mode"].includes(key);
      if (actual !== (textual ? value : Number(value))) {
        throw new Error("Run settings changed: " + key + ".");
      }
    }
    var model = catalog.cost_modes.find(function (c) { return c.id === q.get("cost_mode"); });
    var cost = data.cost_model;
    if (!cost || cost.id !== model.id || cost.label !== model.label || cost.summary !== model.summary ||
        cost.slippage_bps !== data.params.slippage_bps || !validDate(cost.rates_as_of)) {
      throw new Error("The applied costs differ from the plan or lack a rates date.");
    }
    var strategy = catalog.strategies.find(function (s) { return s.id === q.get("strategy"); });
    var s = data.strategy;
    if (!strategy || !s || s.id !== strategy.id || s.name !== strategy.name || s.short !== strategy.short ||
        typeof s.rule !== "string" || !s.rule.trim() || data.symbol !== q.get("symbol") || data.range !== q.get("range") ||
        !Number.isInteger(s.required_sessions) || s.required_sessions < 2) {
      throw new Error("Unexpected strategy, ticker or missing history requirement.");
    }
    if (data.sessions < s.required_sessions) {
      throw new Error(s.short + " needs " + s.required_sessions + " sessions for warm-up and a next-open fill; got " +
        data.sessions + ". Increase the lookback or shorten the window.");
    }
    checkMetrics(data);
  }

  function returnExplorer(runs) {
    var box = document.createElement("div"), toggle = document.createElement("button"), values = document.createElement("div");
    box.className = "research-returns";
    toggle.type = "button";
    toggle.className = "btn btn-ghost";
    values.setAttribute("aria-live", "polite");
    var gross = false;
    var scale = Math.max(1, ...runs.map(function (r) {
      return Math.max(r.metrics.final_equity_net, r.metrics.final_equity_gross, r.params.capital);
    }));
    function display() {
      toggle.textContent = gross ? "Show net after costs" : "Show gross without costs";
      values.replaceChildren();
      runs.forEach(function (r) {
        var m = r.metrics, row = document.createElement("p"), meter = document.createElement("meter");
        var amount = gross ? m.final_equity_gross : m.final_equity_net;
        row.textContent = r.strategy.short + (gross ? " gross " : " net ") +
          fmtPct(gross ? m.gross_return_pct : m.net_return_pct, true) + " · " + fmtMoney(amount, r.currency, 2) + " ending equity";
        meter.max = scale;
        meter.value = amount;
        meter.setAttribute("aria-label", row.textContent);
        row.appendChild(meter);
        values.appendChild(row);
      });
    }
    toggle.onclick = function () { gross = !gross; display(); };
    display();
    box.append(toggle, values);
    return box;
  }
  function showResearch(a, b, plan) {
    var differences = window.LabStorage.differences(a, b).filter(function (row) { return row[0] !== "strategy"; });
    if (a.metrics.benchmark_return_pct !== b.metrics.benchmark_return_pct) differences.push(["benchmark return"]);
    if (a.instrument && (a.instrument.exchange !== b.instrument.exchange ||
        (a.benchmark && a.benchmark_instrument.exchange !== b.benchmark_instrument.exchange))) differences.push(["exchange"]);
    if (a.provisional_date !== b.provisional_date || a.benchmark_provisional_date !== b.benchmark_provisional_date) {
      differences.push(["price warnings"]);
    }
    if (differences.length) {
      throw new Error("Not like-for-like: " + differences.map(function (row) { return row[0]; }).join(", ") + ".");
    }
    var output = byId("research-output");
    var summary = document.createElement("p"), context = document.createElement("p");
    var gap = a.metrics.net_return_pct - b.metrics.net_return_pct;
    var blocked = [a, b].some(function (r) { return r.entries.attempted && !r.entries.filled; });
    var execution = [a, b].map(function (r) {
      var e = r.entries;
      return r.strategy.short + ": " + (!e.attempted ? "no eligible next-open buy signals." :
        e.filled + " of " + e.attempted + " buys filled; " + e.unaffordable +
        " unaffordable after costs, " + e.rounded_to_zero + " rounded to zero.");
    }).join(" ");
    summary.textContent = (a.data_source === "offline_fallback" ? "Synthetic sample, not market data. " : "Yahoo daily prices. ") +
      a.symbol + " · " + a.start_date + " to " + a.end_date + " (" + a.sessions + " daily rows). " +
      (blocked ? "Warning: no buys could execute for at least one strategy. Not ranked. Review sizing, cash and costs." :
        gap === 0 ? "Net returns tied at displayed precision." :
        (gap > 0 ? a : b).strategy.short + " returned " + Math.abs(gap).toFixed(2) +
        " percentage points more after costs than " + (gap > 0 ? b : a).strategy.short + ".") +
      " " + execution + (a.benchmark ? " Buying and holding " + a.benchmark + " returned " +
        fmtPct(a.metrics.benchmark_return_pct, true) + " before costs." : " No benchmark.");
    if (a.provisional_date) summary.textContent += " Provisional ticker prices: " + a.provisional_date + ".";
    if (a.benchmark_provisional_date) summary.textContent += " Provisional benchmark prices: " + a.benchmark_provisional_date + ".";
    context.textContent = "Max drawdown is the largest fall from a prior peak. Gross minus net includes fees, slippage and changes to later trades. " +
      "Starting capital: " + fmtMoney(a.params.capital, a.currency, 2) + " · " + a.cost_model.label +
      " · " + a.params.slippage_bps + " bps slippage." +
      (a.benchmark ? " Benchmark sources: " + benchmarkSourceLabel(a.benchmark_source) +
        " / " + benchmarkSourceLabel(b.benchmark_source) + "." : "");
    var explanation = document.createElement("p");
    explanation.textContent = [a, b].map(function (r) {
      var m = r.metrics;
      return r.strategy.short + " returned " + fmtPct(m.net_return_pct, true) + " after costs; its worst peak-to-trough fall was " +
        fmtPct(Math.abs(m.max_drawdown_pct)) + ". Gross minus net was " + fmtMoney(m.cost_drag_amount, r.currency, 2) + ".";
    }).join(" ") + " A deeper fall means a larger loss from a previous peak. Daily bars and next-open fills are estimates; " +
      "other periods, prices and execution costs can change the result. This simulation is not a forecast or a trade recommendation.";
    record = { plan: plan, completed_at: new Date().toISOString(), summary: summary.textContent, explanation: explanation.textContent,
      runs: [a, b].map(function (r) {
        return { params: r.params, metrics: r.metrics, entries: r.entries, strategy: r.strategy, currency: r.currency, market: r.market,
          instrument: r.instrument, benchmark_instrument: r.benchmark_instrument, cost_model: r.cost_model,
          benchmark: r.benchmark, benchmark_missing_dates: r.benchmark_missing_dates,
          benchmark_covers_sessions: r.benchmark ? r.benchmark_covers_sessions : null, data_badge: r.data_badge,
          flat_zero_volume_dates: r.flat_zero_volume_dates, provisional_date: r.provisional_date,
          benchmark_provisional_date: r.benchmark_provisional_date,
          start_date: r.start_date, end_date: r.end_date, sessions: r.sessions, engine_version: r.engine_version,
          release_commit: r.release_commit || null,
          rates_as_of: r.cost_model.rates_as_of, data_source: r.data_source, data_fingerprint: r.data_fingerprint,
          benchmark_source: r.benchmark_source, benchmark_fingerprint: r.benchmark_fingerprint };
      }) };
    var details = document.createElement("details"), label = document.createElement("summary"), text = document.createElement("pre");
    label.textContent = "Run settings, rules and source fingerprints";
    text.textContent = JSON.stringify(record, null, 2);
    details.append(label, text);
    output.replaceChildren(summary, explanation, returnExplorer([a, b]), context,
      metricTable(a, b, a.strategy.short, b.strategy.short, !!a.benchmark), details);
    report.hidden = false;
    if (!currentResult) byId("lab-data-badge").textContent = "Comparison ready · No single run";
    byId("research-title").focus();
    report.scrollIntoView({ block: "start" });
  }

  async function compareStrategies() {
    if (busy) return;
    withoutBenchmark.hidden = true;
    report.hidden = true;
    record = null;
    status.textContent = "";
    byId("research-output").replaceChildren();
    if (!currentResult) byId("lab-data-badge").textContent = "No user run yet";
    if (isStaticDemo()) { status.textContent = "Open the running app to compare strategies."; return; }
    if (!form.reportValidity()) {
      status.textContent = "Correct the highlighted settings before running the comparison.";
      return;
    }
    var q = researchQuery(), strategies = [q.get("strategy"), second.value];
    if (reviewedQuery !== q.toString() + "&second=" + second.value) {
      previewPlan();
      status.textContent = "Settings changed. Review the updated plan and run again.";
      return;
    }
    var india = indiaTicker(q.get("symbol"));
    if (strategies[0] === strategies[1]) { status.textContent = "Choose two different strategies."; return; }
    if (q.get("benchmark") !== "NONE" && india !== indiaTicker(q.get("benchmark"))) {
      status.textContent = "Select a benchmark in the ticker's market under Signal, Risk & Benchmark Controls."; return;
    }
    if (!(catalog.cost_modes || []).some(function (mode) {
      return mode.id === q.get("cost_mode") && mode.market === (india ? "IN" : "US");
    })) { status.textContent = "Choose a non-zero-friction cost model for the ticker's market."; return; }
    if (Array.from(form.elements).some(function (field) {
      return field.name && !q.has(field.name) && field.name !== "offline" && field.name !== "end_date";
    }) ||
        !q.get("symbol") || Number(q.get("fast_window")) >= Number(q.get("slow_window"))) {
      status.textContent = "Fill all settings and keep the fast window below the slow window."; return;
    }
    controller = new AbortController();
    cancel.hidden = false;
    form.inert = second.disabled = true;
    setBusy(true);
    var runs = [], plan = byId("research-preview").textContent;
    try {
      for (var strategy of strategies) {
        q.set("strategy", strategy);
        status.textContent = "Running " + (runs.length + 1) + " of 2: " + strategy + "…";
        var result = await requestRun(q, controller.signal);
        controller.signal.throwIfAborted();
        checkRun(result, q);
        runs.push(result);
      }
      showResearch(runs[0], runs[1], plan);
      status.textContent = "2 of 2 complete. The report reflects the settings at run time.";
    } catch (error) {
      status.textContent = (controller.signal.aborted ? "Cancelled." : error.message) +
        " " + runs.length + " of 2 verified. No comparison produced. Run again to retry both.";
    } finally {
      controller = null;
      cancel.hidden = true;
      form.inert = second.disabled = false;
      setBusy(false);
    }
  }

  byId("research-open").onclick = function () {
    byId("research-plan").open = true;
    goal.focus();
    byId("research-plan").scrollIntoView({ block: "center" });
  };
  byId("research-run").onclick = compareStrategies;
  withoutBenchmark.onclick = function () {
    byId("lab-bench").value = "NONE";
    previewPlan();
    status.textContent = "No benchmark. Review the new plan, then run both strategies again.";
    byId("research-run").focus();
  };
  cancel.onclick = function () { controller.abort(); };
  byId("research-download").onclick = function () {
    if (!record || report.hidden) return;
    var link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([JSON.stringify(record, null, 2)], { type: "application/json" }));
    link.download = "research-comparison.json";
    link.click();
    setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
  };
  second.onchange = previewPlan;

  // ------------------------------------------------------------------ 1-Click PNG Tearsheet Card
  function downloadTearsheetPng() {
    if (!currentResult) return;
    var data = currentResult, m = data.metrics || {}, mc = data.monte_carlo || {}, cur = data.currency || "INR";
    var W = 1200, H = 675;
    var canvas = document.createElement("canvas");
    canvas.width = W;
    canvas.height = H;
    var ctx = canvas.getContext("2d");
    var dark = theme() === "dark";

    ctx.fillStyle = dark ? "#060a12" : "#f4f7fb";
    ctx.fillRect(0, 0, W, H);
    ctx.fillStyle = "#ffab1a";
    ctx.fillRect(0, 0, W, 5);

    ctx.strokeStyle = dark ? "#1c2a3f" : "#cbd5e1";
    ctx.lineWidth = 1.5;
    ctx.strokeRect(24, 24, W - 48, H - 48);

    // Header
    ctx.fillStyle = "#ffab1a";
    ctx.font = "800 18px monospace";
    ctx.fillText("◆ TRADING DESK · BACKTEST LAB · " + (data.engine_version || "engine not recorded"), 48, 62);
    ctx.fillStyle = dark ? "#9fb0c7" : "#475569";
    ctx.font = "600 13px monospace";
    ctx.textAlign = "right";
    ctx.fillText(data.data_badge + " · " + data.start_date + " → " + data.end_date, W - 48, 62);
    ctx.textAlign = "left";

    ctx.fillStyle = dark ? "#f3f7fc" : "#0f172a";
    ctx.font = "700 30px system-ui, -apple-system, sans-serif";
    ctx.fillText(data.symbol + " — " + (data.strategy ? data.strategy.name : ""), 48, 104);
    ctx.fillStyle = dark ? "#8fa2bc" : "#475569";
    ctx.font = "500 14px monospace";
    ctx.fillText(data.cost_model.label + " · " + data.strategy.rule, 48, 128);

    // 4 Hero cards
    var cards = [
      { label: "NET RETURN", val: fmtPct(m.net_return_pct, true), sub: "Final " + fmtMoney(m.final_equity_net, cur, 0), col: m.net_return_pct >= 0 ? "#20d07a" : "#ff4d5e" },
      { label: "GROSS RETURN", val: fmtPct(m.gross_return_pct, true), sub: "Zero friction", col: "#3ec7ff" },
      { label: "GROSS - NET EFFECT", val: Number(m.cost_drag_pct || 0).toFixed(2) + " pp", sub: fmtMoney(m.cost_drag_amount, cur, 0) + " incl. path effects", col: "#ff4d5e" },
      { label: "MC P95 WORST DD", val: fmtPct(mc.p95_drawdown_pct, false), sub: (mc.paths || 500) + " bootstrap paths", col: "#ffab1a" }
    ];
    cards.forEach(function (c, i) {
      var x = 48 + i * 280, y = 148, w = 264, h = 92;
      ctx.fillStyle = dark ? "#0d1523" : "#ffffff";
      ctx.fillRect(x, y, w, h);
      ctx.strokeStyle = dark ? "#22324a" : "#cbd5e1";
      ctx.strokeRect(x, y, w, h);
      ctx.fillStyle = dark ? "#7c8da6" : "#64748b";
      ctx.font = "700 11px monospace";
      ctx.fillText(c.label, x + 14, y + 24);
      ctx.fillStyle = c.col;
      ctx.font = "800 28px monospace";
      ctx.fillText(c.val, x + 14, y + 58);
      ctx.fillStyle = dark ? "#9fb0c7" : "#475569";
      ctx.font = "500 11px monospace";
      ctx.fillText(c.sub, x + 14, y + 79);
    });

    // Secondary KPI ribbon
    var strip = "CAGR " + fmtPct(m.cagr_pct, true) +
      "   |   SHARPE " + fmtNum(m.sharpe, 2) +
      "   |   SORTINO " + fmtNum(m.sortino, 2) +
      "   |   CALMAR " + fmtNum(m.calmar, 2) +
      "   |   MAX DD " + fmtPct(m.max_drawdown_pct, false) +
      "   |   WIN RATE " + fmtPct(m.win_rate_pct, false) +
      "   |   TRADES " + (m.trade_count || 0);
    ctx.fillStyle = dark ? "#d8e2f0" : "#1e293b";
    ctx.font = "700 13px monospace";
    ctx.fillText(strip, 48, 270);

    // Draw live ECharts snapshots (Equity + Monte Carlo)
    var imgs = [];
    if (labCharts.equity) imgs.push({ url: labCharts.equity.getDataURL({ type: "png", pixelRatio: 2, backgroundColor: dark ? "#0d1523" : "#ffffff" }), x: 48, y: 288, w: 540, h: 318, title: "EQUITY CURVE (NET vs GROSS vs BENCHMARK)" });
    if (labCharts.mc) imgs.push({ url: labCharts.mc.getDataURL({ type: "png", pixelRatio: 2, backgroundColor: dark ? "#0d1523" : "#ffffff" }), x: 612, y: 288, w: 540, h: 318, title: "MONTE CARLO CONES (500 PATHS)" });

    var loaded = 0;
    function finish() {
      ctx.fillStyle = dark ? "#9fb0c7" : "#475569";
      ctx.font = "500 12px monospace";
      ctx.fillText("Price SHA-256 " + shortHash(data.data_fingerprint) + " · " + data.sessions + " sessions · " + costBasis(data) +
        (data.release_commit ? " · release " + shortHash(data.release_commit) : ""), 48, H - 58, W - 96);
      ctx.fillStyle = dark ? "#6c7a90" : "#64748b";
      ctx.font = "600 12px monospace";
      ctx.fillText("github.com/hkedia08/trading-desk · Paper-Only Simulation · Not Investment Advice", 48, H - 38);
      var a = document.createElement("a");
      a.download = "trading-desk-" + data.symbol.replace(/[^A-Z0-9.-]/gi, "_") + "-tearsheet.png";
      a.href = canvas.toDataURL("image/png");
      a.click();
    }
    if (!imgs.length) { finish(); return; }
    imgs.forEach(function (spec) {
      var im = new Image();
      im.onload = function () {
        ctx.fillStyle = dark ? "#0d1523" : "#ffffff";
        ctx.fillRect(spec.x, spec.y, spec.w, spec.h);
        ctx.strokeStyle = dark ? "#22324a" : "#cbd5e1";
        ctx.strokeRect(spec.x, spec.y, spec.w, spec.h);
        ctx.fillStyle = "#ffab1a";
        ctx.font = "700 11px monospace";
        ctx.fillText(spec.title, spec.x + 12, spec.y + 20);
        ctx.drawImage(im, spec.x + 8, spec.y + 28, spec.w - 16, spec.h - 36);
        loaded += 1;
        if (loaded === imgs.length) finish();
      };
      im.onerror = function () {
        loaded += 1;
        if (loaded === imgs.length) finish();
      };
      im.src = spec.url;
    });
  }

  // ------------------------------------------------------------------ TradeGate Policy Export
  function recordPolicyExport(cb) {
    cb(currentResult && currentResult.tradegate_policy);
  }

  function copyPolicy() {
    var btn = byId("tg-copy-btn");
    recordPolicyExport(function (pol) {
      if (!pol || !pol.yaml) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(pol.yaml).then(function () {
          if (btn) { btn.textContent = "✓ Copied!"; setTimeout(function () { btn.textContent = "Copy policy.yaml"; }, 1800); }
        }).catch(function () { showError("Could not copy policy. Allow clipboard access or use Download YAML instead."); });
      } else showError("Clipboard is unavailable. Use Download YAML or select the policy text instead.");
    });
  }

  function downloadPolicy() {
    recordPolicyExport(function (pol) {
      if (!pol || !pol.yaml) return;
      var url;
      try {
        var blob = new Blob([pol.yaml], { type: "text/yaml;charset=utf-8" });
        url = URL.createObjectURL(blob);
        var a = document.createElement("a");
        a.href = url;
        a.download = pol.filename || "policy.yaml";
        a.click();
      } catch (e) {
        showError("Policy download failed. Copy or select the policy text instead. " + e.message);
      } finally {
        if (url) setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      }
    });
  }

  // ------------------------------------------------------------------ Wire events
  var form = byId("lab-form");
  if (form) {
    form.addEventListener("input", previewPlan);
    form.addEventListener("change", previewPlan);
    form.addEventListener("submit", function (e) { e.preventDefault(); runBacktest(); });
  }
  byId("lab-strategy").addEventListener("change", updateStrategyDescription);
  if (byId("lab-run-btn")) byId("lab-run-btn").addEventListener("click", runBacktest);
  if (byId("lab-export-png")) byId("lab-export-png").addEventListener("click", downloadTearsheetPng);
  if (byId("lab-jump-policy")) {
    byId("lab-jump-policy").addEventListener("click", function () {
      var el = byId("tradegate-section");
      if (el) el.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
    });
  }
  if (byId("tg-copy-btn")) byId("tg-copy-btn").addEventListener("click", copyPolicy);
  if (byId("tg-download-btn")) byId("tg-download-btn").addEventListener("click", downloadPolicy);

  root.querySelectorAll(".qp-chip").forEach(function (chip) {
    chip.addEventListener("click", function () {
      if (busy) return;
      var sym = chip.getAttribute("data-symbol");
      var mkt = chip.getAttribute("data-market");
      if (byId("lab-symbol")) byId("lab-symbol").value = sym;
      if (byId("lab-cost-mode")) byId("lab-cost-mode").value = mkt === "IN" ? "india_delivery" : "us_zero";
      if (byId("lab-capital")) byId("lab-capital").value = mkt === "IN" ? "1000000" : "100000";
      if (byId("lab-slippage")) byId("lab-slippage").value = mkt === "IN" ? "15" : "5";
      if (byId("lab-bench")) byId("lab-bench").value = "AUTO";
      runBacktest();
    });
  });

  if (byId("lab-cost-mode")) {
    byId("lab-cost-mode").addEventListener("change", function (e) {
      var val = e.target.value;
      if (byId("lab-slippage")) {
        byId("lab-slippage").value = val.indexOf("india") === 0 ? "15" : (val === "us_zero" ? "5" : "0");
      }
    });
  }
  // A typed ticker from the other market would otherwise keep a fee model the server rejects; switch it.
  if (byId("lab-symbol") && byId("lab-cost-mode")) {
    byId("lab-symbol").addEventListener("change", function (e) {
      var market = indiaTicker(e.target.value.trim()) ? "IN" : "US";
      var select = byId("lab-cost-mode");
      var mode = ((catalog && catalog.cost_modes) || []).find(function (m) { return m.id === select.value; });
      if (!mode || mode.market === "ANY" || mode.market === market) return;
      select.value = market === "IN" ? "india_delivery" : "us_zero";
      select.dispatchEvent(new Event("change"));
    });
  }

  // Re-render / resize charts cleanly on viewport resize, layout shifts, density, or theme switch
  function resizeLabCharts() {
    Object.keys(labCharts).forEach(function (k) { try { labCharts[k].resize(); } catch (e) {} });
  }
  var resizeTimer = null;
  function scheduleResize() {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(resizeLabCharts, 80);
  }
  window.addEventListener("resize", scheduleResize);
  if (typeof window.ResizeObserver === "function") {
    var labMain = root.querySelector(".lab-main");
    if (labMain) {
      new window.ResizeObserver(scheduleResize).observe(labMain);
    }
  }
  var densityBtn = document.getElementById("density-toggle");
  if (densityBtn) {
    densityBtn.addEventListener("click", function () { setTimeout(resizeLabCharts, 40); });
  }
  var themeBtn = document.getElementById("theme-toggle");
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      setTimeout(function () { if (currentResult) renderResult(currentResult); }, 30);
    });
  }
  document.addEventListener("keydown", function (e) {
    if ((e.key === "t" || e.key === "T") && !/^(INPUT|SELECT|TEXTAREA)$/.test((e.target && e.target.tagName) || "")) {
      setTimeout(function () { if (currentResult) renderResult(currentResult); }, 30);
    }
  });

  // Initial hydration (always runs after echarts.min.js is loaded)
  function hydrate() {
    catalog = readJson("lab-catalog-data") || {};
    updateStrategyDescription();
    previewPlan();
    var initial = readJson("lab-initial-data");
    if (initial && isStaticDemo()) {
      renderResult(initial);
      byId("lab-explanation-title").textContent = "Static synthetic example — not your run";
      resultContext("Static synthetic example only. Open the running app to run and save your own simulations.");
    }
    renderSaved();

    var handoff = /^#research=([A-Z0-9][A-Z0-9-]*(?:\.(?:NS|BO))?)$/.exec(window.location.hash);
    if (handoff && handoff[1].length <= 20 && !window.location.search && !isStaticDemo()) {
      var ticker = handoff[1], indian = indiaTicker(ticker);
      history.replaceState(null, "", location.pathname);
      syncForm({ symbol: ticker, benchmark: "AUTO", cost_mode: indian ? "india_delivery" : "us_zero",
        capital: indian ? 1000000 : 100000, slippage_bps: indian ? 15 : 5 }, byId("lab-offline").checked);
      previewPlan();
      byId("research-open").click();
      feedback.textContent = "Public ticker: " + ticker + ". Check the listing. No prices requested. Choose Run comparison when ready.";
      return;
    }
    // If user opened /lab?symbol=... directly on live server, trigger a live fetch for their chosen symbol!
    if (!isStaticDemo() && window.location.search && window.location.search.indexOf("symbol=") >= 0) {
      var urlParams = new URLSearchParams(window.location.search);
      var queryParams = {};
      urlParams.forEach(function (value, key) { if (key !== "offline") queryParams[key] = value; });
      syncForm(queryParams, ["1", "true", "yes"].indexOf(urlParams.get("offline")) >= 0, urlParams.get("end_date"));
      var reqSym = urlParams.get("symbol");
      if (reqSym && byId("lab-symbol")) {
        byId("lab-symbol").value = reqSym.toUpperCase();
        var isIn = indiaTicker(reqSym);
        if (!urlParams.get("cost_mode") && byId("lab-cost-mode")) byId("lab-cost-mode").value = isIn ? "india_delivery" : "us_zero";
        if (!urlParams.get("capital") && byId("lab-capital")) byId("lab-capital").value = isIn ? "1000000" : "100000";
        if (!urlParams.get("slippage_bps") && byId("lab-slippage")) byId("lab-slippage").value = isIn ? "15" : "5";
        runBacktest();
      }
    } else if (!window.location.search && !window.location.hash) {
      applyAccountDefaults();
    }
  }

  // Signed-in customers: start a fresh Lab plan from their usual market and lookback. Never applied over a shared
  // link, handoff, opened snapshot, completed run or any manual edit, and never starts a simulation.
  function applyAccountDefaults() {
    var acct = window.TDAccount, form = byId("lab-form");
    if (!acct || !acct.ready || !form || isStaticDemo()) return;
    var touched = false;
    function mark() { touched = true; }
    form.addEventListener("input", mark);
    form.addEventListener("change", mark);
    acct.ready.then(function (state) {
      form.removeEventListener("input", mark);
      form.removeEventListener("change", mark);
      var prefs = state && state.authenticated && state.preferences;
      if (!prefs || touched || busy || currentResult || window.location.search) return;
      var applied = [], symbol = byId("lab-symbol").value.trim().toUpperCase();
      var markets = { IN: { symbol: "RELIANCE.NS", cost_mode: "india_delivery", capital: 1000000, slippage_bps: 15, label: "India (NSE)" },
        US: { symbol: "SPY", cost_mode: "us_zero", capital: 100000, slippage_bps: 5, label: "United States" } };
      var market = markets[prefs.default_market];
      var params = {};
      if (market && indiaTicker(symbol) !== (prefs.default_market === "IN")) {
        params = { symbol: market.symbol, cost_mode: market.cost_mode, capital: market.capital,
          slippage_bps: market.slippage_bps, benchmark: "AUTO" };
        applied.push(market.label + " (" + market.symbol + ")");
      } else if (market) {
        applied.push(market.label);
      }
      var range = byId("lab-range");
      if (range && Array.from(range.options).some(function (o) { return o.value === prefs.default_range; })) {
        if (range.value !== prefs.default_range) params.range = prefs.default_range;
        applied.push(prefs.default_range + " lookback");
      }
      if (!applied.length || (!Object.keys(params).length && !prefs.onboarded)) return;
      syncForm(params, byId("lab-offline").checked);
      previewPlan();
      var note = byId("lab-pref-note");
      if (!note) {
        note = document.createElement("p");
        note.id = "lab-pref-note";
        note.className = "small lab-pref-note";
        note.setAttribute("role", "status");
        byId("lab-submit-btn").insertAdjacentElement("beforebegin", note);
      }
      note.textContent = "Started from your workspace preferences: " + applied.join(", ") +
        ". Nothing has run yet. Change any setting, then choose Run Simulation.";
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", hydrate);
  } else {
    hydrate();
  }
})();
