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
    var btn1 = byId("lab-run-btn"), btn2 = byId("lab-submit-btn");
    if (btn1) { btn1.disabled = busy; btn1.textContent = busy ? "Running…" : "▶ Run Backtest"; }
    if (btn2) { btn2.disabled = busy; btn2.textContent = busy ? "Simulating…" : "▶ Run Simulation"; }
    updateSaveButtons();
    root.classList.toggle("is-loading", !!busy);
    root.setAttribute("aria-busy", busy ? "true" : "false");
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

    var badge = byId("lab-data-badge");
    if (badge) {
      badge.textContent = data.data_badge || "Unknown data source";
      badge.className = "badge " + (data.data_source === "offline_fallback" ? "badge-archived" : "badge-v2");
    }
    if (byId("lab-timing")) byId("lab-timing").textContent = (data.elapsed_ms || 0) + " ms";
    if (byId("lab-data-note")) byId("lab-data-note").textContent = (data.data_note || "") +
      (data.benchmark ? " Benchmark " + data.benchmark + ": " +
        (data.benchmark_source === "offline_fallback" ? "synthetic preview, not market data." : data.benchmark_source) : "");
    updateStrategyDescription();
    if (byId("lab-cost-summary")) byId("lab-cost-summary").textContent = (data.cost_model && data.cost_model.summary) || "";
    if (byId("lab-headline")) byId("lab-headline").textContent = data.symbol + " · " + (data.strategy ? data.strategy.short : "");
    if (byId("lab-meta-strip")) {
      byId("lab-meta-strip").innerHTML =
        '<span class="mono">' + escapeHtml(data.start_date) + " → " + escapeHtml(data.end_date) + " (" + escapeHtml(data.sessions) + ' sessions)</span>' +
        '<span class="badge">' + escapeHtml(cur) + "</span>";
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
    if (byId("lab-trades-meta")) byId("lab-trades-meta").textContent = trades.length + " simulated trades · zero SQLite writes";
    if (tbody) {
      if (!trades.length) {
        tbody.innerHTML = '<tr><td colspan="10" class="center muted">No completed trades in this window — adjust fast/slow windows or range.</td></tr>';
      } else {
        tbody.innerHTML = trades.map(function (t) {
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
  function syncForm(params, offline) {
    Object.keys(params).forEach(function (key) {
      var field = byId("lab-form").elements.namedItem(key);
      if (field) {
        if (field.tagName === "SELECT" && !Array.from(field.options).some(function (o) { return o.value === String(params[key]); })) {
          field.add(new Option(String(params[key]), String(params[key])));
        }
        field.value = params[key];
      }
    });
    byId("lab-offline").checked = offline;
    updateStrategyDescription();
  }
  function updateStrategyDescription() {
    var strategy = (catalog.strategies || []).find(function (s) { return s.id === byId("lab-strategy").value; });
    if (!strategy) return;
    byId("lab-strategy-name").textContent = strategy.name;
    byId("lab-strategy-desc").textContent = strategy.description;
  }
  function runLabel(run) {
    var r = run.result;
    return r.symbol + " / " + (r.strategy.name || r.strategy.short) + " / " + r.data_badge + " / saved " +
      new Date(run.saved_at).toLocaleString();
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
    wrap.setAttribute("aria-label", "Saved backtest comparison: " + headers[0]);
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
    note.textContent = differences.length ?
      "Not like-for-like: data or settings differ below. These are descriptive results, not a ranking. Currency amounts must not be subtracted across currencies." :
      "Matching inputs and data snapshots. Historical simulations are not predictions.";
    box.appendChild(note);
    box.appendChild(makeTable(["Metric", "Run A (" + x.currency + ")", "Run B (" + y.currency + ")"],
      [["Source", x.data_badge, y.data_badge],
        ["Period", x.start_date + " to " + x.end_date, y.start_date + " to " + y.end_date],
        ["Net return", fmtPct(x.metrics.net_return_pct, true), fmtPct(y.metrics.net_return_pct, true)],
        ["Gross return", fmtPct(x.metrics.gross_return_pct, true), fmtPct(y.metrics.gross_return_pct, true)],
        ["Final net equity", fmtMoney(x.metrics.final_equity_net, x.currency, 2), fmtMoney(y.metrics.final_equity_net, y.currency, 2)],
        ["Gross minus net effect", fmtMoney(x.metrics.cost_drag_amount, x.currency, 2), fmtMoney(y.metrics.cost_drag_amount, y.currency, 2)],
        ["Fees", fmtMoney(x.metrics.statutory_fees_total, x.currency, 2), fmtMoney(y.metrics.statutory_fees_total, y.currency, 2)],
        ["Slippage", fmtMoney(x.metrics.slippage_total, x.currency, 2), fmtMoney(y.metrics.slippage_total, y.currency, 2)],
        ["Path effect", fmtMoney(x.metrics.path_effect_amount, x.currency, 2), fmtMoney(y.metrics.path_effect_amount, y.currency, 2)],
        ["Max drawdown", fmtPct(x.metrics.max_drawdown_pct), fmtPct(y.metrics.max_drawdown_pct)],
        ["Sharpe", fmtNum(x.metrics.sharpe, 2), fmtNum(y.metrics.sharpe, 2)],
        ["Completed trades", x.metrics.trade_count, y.metrics.trade_count]]));
    if (differences.length) box.appendChild(makeTable(["Different input / data", "Run A", "Run B"], differences));
  }
  function renderSaved() {
    try {
      var runs = window.LabStorage.load(window.localStorage);
      var list = byId("lab-saved-list");
      list.replaceChildren();
      if (!runs.length) list.textContent = "No saved runs yet.";
      runs.forEach(function (run, index) {
        var row = document.createElement("p"), label = document.createElement("span");
        label.textContent = "Saved run " + (index + 1) + ": " + runLabel(run);
        row.appendChild(label);
        var open = document.createElement("button");
        open.type = "button"; open.className = "btn btn-ghost"; open.textContent = "Open";
        open.setAttribute("aria-label", "Open " + runLabel(run));
        open.addEventListener("click", function () {
          if (busy) { storageStatus("Wait for the running simulation before opening a saved run."); return; }
          renderResult(run.result);
          syncForm(run.result.params, run.result.data_source === "offline_fallback");
          saveable = true;
          resultContext("Viewing saved snapshot: " + runLabel(run) + ". No market data was fetched.");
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
          } catch (e) { storageStatus(e.message); }
        });
        row.appendChild(remove);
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
    runBacktest();
  });
  byId("lab-sample-btn").addEventListener("click", function () {
    byId("lab-offline").checked = true;
    runBacktest();
  });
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

  function runBacktest() {
    if (busy) return;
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
    fetch("/api/lab/run?" + qs.toString(), { method: "GET", headers: { "Accept": "application/json" } })
      .then(function (r) {
        return r.json().then(function (body) { return { status: r.status, body: body }; });
      })
      .then(function (res) {
        if (res.status !== 200 || !res.body || !res.body.ok) {
          var error = new Error((res.body && res.body.error) || ("HTTP " + res.status));
          error.code = res.body && res.body.code;
          throw error;
        }
        renderResult(res.body);
        saveable = true;
        resultContext("Completed user run: " + res.body.symbol + " / " + res.body.data_badge +
          " / " + new Date().toLocaleString() + ". Save to revisit after reload; form edits do not change this result.");
        focusResult();
      })
      .catch(function (err) {
        showError(err.message || "Backtest failed");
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
    ctx.fillText("◆ TRADING DESK · BACKTEST LAB v3", 48, 62);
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
    var initial = readJson("lab-initial-data");
    if (initial && isStaticDemo()) {
      renderResult(initial);
      byId("lab-explanation-title").textContent = "Static synthetic example — not your run";
      resultContext("Static synthetic example only. Open the running app to run and save your own simulations.");
    }
    renderSaved();

    // If user opened /lab?symbol=... directly on live server, trigger a live fetch for their chosen symbol!
    if (!isStaticDemo() && window.location.search && window.location.search.indexOf("symbol=") >= 0) {
      var urlParams = new URLSearchParams(window.location.search);
      var queryParams = {};
      urlParams.forEach(function (value, key) { if (key !== "offline") queryParams[key] = value; });
      syncForm(queryParams, ["1", "true", "yes"].indexOf(urlParams.get("offline")) >= 0);
      var reqSym = urlParams.get("symbol");
      if (reqSym && byId("lab-symbol")) {
        byId("lab-symbol").value = reqSym.toUpperCase();
        var isIn = /(\.NS|\.BO)$|^\^NSEI$|^NIFTY/i.test(reqSym);
        if (!urlParams.get("cost_mode") && byId("lab-cost-mode")) byId("lab-cost-mode").value = isIn ? "india_delivery" : "us_zero";
        if (!urlParams.get("capital") && byId("lab-capital")) byId("lab-capital").value = isIn ? "1000000" : "100000";
        if (!urlParams.get("slippage_bps") && byId("lab-slippage")) byId("lab-slippage").value = isIn ? "15" : "5";
        runBacktest();
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", hydrate);
  } else {
    hydrate();
  }
})();
