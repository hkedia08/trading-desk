/* Paper trading dashboard - client behaviour. Read-only: only GET requests are ever made. */
(function () {
  "use strict";

  var IST = "Asia/Kolkata";
  var charts = [];
  var state = { paused: false, timer: null, next: 0, loading: false };

  // ------------------------------------------------------------------ formatting
  function groupIndian(intStr) {
    if (intStr.length <= 3) return intStr;
    var head = intStr.slice(0, -3), tail = intStr.slice(-3);
    return head.replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + tail;
  }
  function fmtNum(v, digits, indian) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var neg = v < 0, s = Math.abs(v).toFixed(digits === undefined ? 2 : digits), parts = s.split(".");
    var i = indian ? groupIndian(parts[0]) : parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return (neg ? "-" : "") + i + (parts[1] ? "." + parts[1] : "");
  }
  function fmtMoney(v, cur, digits) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var sym = cur === "INR" ? "₹" : cur === "USD" ? "$" : "";
    return (v < 0 ? "-" : "") + sym + fmtNum(Math.abs(v), digits === undefined ? 0 : digits, cur === "INR");
  }
  function fmtCompact(v, cur) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var a = Math.abs(v), s = v < 0 ? "-" : "", sym = cur === "INR" ? "₹" : cur === "USD" ? "$" : "";
    if (cur === "INR") {
      if (a >= 1e7) return s + sym + (a / 1e7).toFixed(2) + " Cr";
      if (a >= 1e5) return s + sym + (a / 1e5).toFixed(2) + " L";
      return s + sym + fmtNum(a, 0, true);
    }
    if (a >= 1e9) return s + sym + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return s + sym + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e4) return s + sym + (a / 1e3).toFixed(1) + "K";
    return s + sym + fmtNum(a, 0, false);
  }
  function fmtDate(d) {
    var dt = typeof d === "number" ? new Date(d) : new Date(String(d).length === 10 ? d + "T00:00:00Z" : d);
    if (isNaN(dt)) return String(d);
    return dt.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric", timeZone: String(d).length === 10 || typeof d === "number" ? "UTC" : IST });
  }
  function nowIST() {
    return new Date().toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: IST });
  }

  // ------------------------------------------------------------------ theme
  function theme() { return document.documentElement.getAttribute("data-theme") || "dark"; }
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function palette() {
    return theme() === "dark"
      ? ["#5b8cff", "#f5a524", "#22c55e", "#f472b6", "#a78bfa", "#22d3ee", "#fb7185", "#a3e635"]
      : ["#3b6cf6", "#d97706", "#16a34a", "#db2777", "#7c3aed", "#0891b2", "#e11d48", "#65a30d"];
  }
  var STATUS_COLORS = {
    succeeded: "--good", FILLED: "--good", failed: "--bad", REJECTED: "--bad", abandoned: "--bad",
    blocked: "--warn", EXPIRED: "--warn", PARTIALLY_FILLED: "--warn", running: "--info", SUBMITTED: "--info",
    NEW: "--accent", skipped: "--muted", CANCELLED: "--muted"
  };
  function statusColor(s) { return css(STATUS_COLORS[s] || "--accent"); }

  function baseOption() {
    var text = css("--text-2"), muted = css("--muted"), grid = css("--chart-grid");
    return {
      color: palette(), backgroundColor: "transparent",
      textStyle: { fontFamily: "Segoe UI, Inter, system-ui, sans-serif", color: text },
      grid: { left: 8, right: 16, top: 34, bottom: 8, containLabel: true },
      tooltip: { trigger: "axis", backgroundColor: css("--panel"), borderColor: css("--border"), textStyle: { color: css("--text"), fontSize: 12 },
                 axisPointer: { type: "line", lineStyle: { color: muted } } },
      legend: { top: 0, left: 0, textStyle: { color: text, fontSize: 11.5 }, icon: "roundRect", itemWidth: 12, itemHeight: 4, type: "scroll" },
      _axis: { axisLine: { lineStyle: { color: grid } }, axisLabel: { color: muted, fontSize: 11 }, splitLine: { lineStyle: { color: grid } } }
    };
  }
  function timeAxis(base) {
    return axis(base, { type: "time", minInterval: 86400000, splitLine: { show: false },
                        axisLabel: { color: css("--muted"), fontSize: 11, hideOverlap: true,
                                     formatter: { year: "{yyyy}", month: "{MMM} {yy}", day: "{dd} {MMM}", hour: "{dd} {MMM}", minute: "{dd} {MMM}" } } });
  }
  function axis(base, extra) {
    var a = JSON.parse(JSON.stringify(base._axis));
    for (var k in extra) a[k] = extra[k];
    return a;
  }

  // ------------------------------------------------------------------ chart builders
  function yFormatter(spec) {
    if (spec.y === "pct") return function (v) { return v.toFixed(1) + "%"; };
    if (spec.y === "money") return function (v) { return fmtCompact(v, spec.currency); };
    return function (v) { return fmtNum(v, Math.abs(v - Math.round(v)) > 1e-9 ? 1 : 0); };
  }
  function lineOption(spec) {
    var o = baseOption(), yf = yFormatter(spec);
    var series = (spec.series || []).filter(function (s) { return s.data && s.data.length; });
    if (!series.length) return null;
    var maxLen = Math.max.apply(null, series.map(function (s) { return s.data.length; }));
    o.xAxis = timeAxis(o);
    var all = [];
    series.forEach(function (s) { s.data.forEach(function (p) { if (p[1] !== null && p[1] !== undefined) all.push(p[1]); }); });
    var lo = Math.min.apply(null, all), hi = Math.max.apply(null, all);
    var yExtra = hi - lo < 1e-9
      ? { min: Math.floor(lo - (spec.y === "pct" ? 1 : 2)), max: spec.y === "pct" && hi <= 0 ? 0 : Math.ceil(hi + (spec.y === "pct" ? 1 : 2)) }
      : { scale: true, boundaryGap: ["6%", "6%"] };
    if (spec.y === "pct" && hi <= 0 && hi - lo >= 1e-9) yExtra.max = 0;
    o.yAxis = axis(o, Object.assign({ type: "value", axisLabel: { color: css("--muted"), fontSize: 11, formatter: yf } }, yExtra));
    o.tooltip.valueFormatter = function (v) { return v === null || v === undefined ? "—" : (spec.y === "pct" ? v.toFixed(2) + "%" : spec.y === "money" ? fmtMoney(v, spec.currency) : fmtNum(v, 2)); };
    o.series = series.map(function (s, i) {
      var isBench = /benchmark|buy & hold|^SPY$/i.test(s.name) || (spec.highlight && s.name === spec.highlight);
      return {
        name: s.name, type: "line", data: s.data, showSymbol: maxLen < 25, symbolSize: 7, smooth: false, sampling: "lttb",
        lineStyle: { width: isBench ? 2.2 : 1.8, type: isBench && series.length > 1 ? "dashed" : "solid" },
        areaStyle: spec.area ? { opacity: 0.18 } : (i === 0 && !spec.backtest && series.length <= 2 ? { opacity: 0.08 } : undefined),
        emphasis: { focus: "series" }
      };
    });
    if (spec.markLineX && o.series.length) {
      o.series[0].markLine = { symbol: "none", silent: true, label: { formatter: "holdout →", color: css("--muted"), position: "insideEndTop" },
                               lineStyle: { color: css("--warn"), type: "dashed" }, data: [{ xAxis: spec.markLineX }] };
    }
    if (spec.y === "index" && o.series.length) {
      var ml = o.series[0].markLine || { symbol: "none", silent: true, data: [] };
      ml.data = (ml.data || []).concat([{ yAxis: 100, lineStyle: { color: css("--muted"), type: "dotted", opacity: 0.5 }, label: { show: false } }]);
      ml.symbol = "none"; ml.silent = true;
      o.series[0].markLine = ml;
    }
    if (spec.compact) { o.grid.top = 28; o.legend.textStyle.fontSize = 11; }
    if (spec.backtest) {
      o.graphic = [{ type: "text", left: "center", top: "middle", silent: true,
                     style: { text: "BACKTEST", fontSize: 46, fontWeight: 800, fill: css("--muted"), opacity: 0.08 } }];
      o.dataZoom = [{ type: "inside" }];
    }
    return o;
  }
  function barOption(spec) {
    var o = baseOption();
    o.xAxis = axis(o, { type: "category", data: spec.categories, axisLabel: { color: css("--muted"), fontSize: 11, interval: 0, rotate: spec.categories.length > 6 ? 30 : 0 } });
    o.yAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 11, formatter: spec.currency ? function (v) { return fmtCompact(v, spec.currency); } : null } });
    o.tooltip.trigger = "axis";
    if (spec.currency) o.tooltip.valueFormatter = function (v) { return fmtMoney(v, spec.currency); };
    if ((spec.series || []).length < 2) o.legend.show = false;
    o.series = (spec.series || []).map(function (s) {
      return {
        name: s.name, type: "bar", stack: spec.stack ? "total" : undefined, barMaxWidth: 46, data: s.data.map(function (v, i) {
          return spec.colorByCategory ? { value: v, itemStyle: { color: statusColor(spec.categories[i]), borderRadius: [6, 6, 0, 0] } } : v;
        }), itemStyle: { borderRadius: spec.stack ? 0 : [6, 6, 0, 0] }, label: spec.colorByCategory ? { show: true, position: "top", color: css("--text-2") } : undefined
      };
    });
    return o;
  }
  function pnlBarsOption(spec) {
    if (!spec.data || !spec.data.length) return null;
    var o = baseOption(), good = css("--good"), bad = css("--bad");
    o.legend.show = false;
    o.xAxis = timeAxis(o);
    o.yAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 11, formatter: function (v) { return fmtCompact(v, spec.currency); } } });
    o.tooltip.valueFormatter = function (v) { return fmtMoney(v, spec.currency); };
    o.series = [{ name: "Daily P&L", type: "bar", barMaxWidth: 18, data: spec.data.map(function (p) {
      return { value: p, itemStyle: { color: p[1] >= 0 ? good : bad, borderRadius: 3 } };
    }) }];
    return o;
  }
  function heatmapOption(spec) {
    if (!spec.data || !spec.data.length) return null;
    var o = baseOption();
    var vals = spec.data.map(function (d) { return Math.abs(d[2]); });
    var m = Math.max(1, Math.max.apply(null, vals));
    o.legend.show = false;
    o.grid = { left: 8, right: 8, top: 8, bottom: 40, containLabel: true };
    o.tooltip = { position: "top", backgroundColor: css("--panel"), borderColor: css("--border"), textStyle: { color: css("--text") },
                  formatter: function (p) { return spec.months[p.data[0]] + " " + spec.years[p.data[1]] + ": <b>" + (p.data[2] > 0 ? "+" : "") + p.data[2].toFixed(2) + "%</b>"; } };
    o.xAxis = axis(o, { type: "category", data: spec.months, splitArea: { show: false }, splitLine: { show: false } });
    o.yAxis = axis(o, { type: "category", data: spec.years, splitLine: { show: false } });
    o.visualMap = { min: -m, max: m, calculable: false, orient: "horizontal", left: "center", bottom: 0, itemHeight: 120, itemWidth: 10,
                    textStyle: { color: css("--muted"), fontSize: 10 }, inRange: { color: [css("--bad"), css("--panel-3"), css("--good")] }, formatter: function (v) { return v.toFixed(1) + "%"; } };
    o.series = [{ type: "heatmap", data: spec.data, label: { show: true, color: css("--text"), fontSize: 11, formatter: function (p) { return (p.data[2] > 0 ? "+" : "") + p.data[2].toFixed(1) + "%"; } },
                  itemStyle: { borderColor: css("--panel"), borderWidth: 3, borderRadius: 6 } }];
    return o;
  }
  function donutOption(spec) {
    if (!spec.data || !spec.data.length) return null;
    var o = baseOption();
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--border"), textStyle: { color: css("--text") },
                  formatter: function (p) { return p.name + "<br><b>" + fmtMoney(p.value, spec.currency) + "</b> (" + p.percent.toFixed(1) + "%)"; } };
    o.legend = { type: "scroll", orient: "vertical", right: 0, top: "middle", textStyle: { color: css("--text-2"), fontSize: 11.5 }, icon: "circle", itemWidth: 8 };
    o.series = [{ type: "pie", radius: ["52%", "78%"], center: ["35%", "50%"], avoidLabelOverlap: true, padAngle: 1.5,
                  itemStyle: { borderColor: css("--panel"), borderWidth: 2, borderRadius: 6 }, label: { show: false }, data: spec.data }];
    return o;
  }
  function ganttOption(spec) {
    var steps = spec.steps || [];
    if (!steps.length) return null;
    var o = baseOption();
    var names = steps.map(function (s) { return s.name; }).reverse();
    o.legend.show = false;
    o.grid.top = 8;
    o.tooltip = { trigger: "axis", axisPointer: { type: "shadow" }, backgroundColor: css("--panel"), borderColor: css("--border"), textStyle: { color: css("--text") },
                  formatter: function (ps) { var p = ps[1] || ps[0], s = steps[steps.length - 1 - p.dataIndex]; return "<b>" + s.name + "</b><br>" + s.status + " · " + s.duration.toFixed(2) + " s<br>+" + s.start.toFixed(1) + " s"; } };
    o.xAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 11, formatter: function (v) { return v + " s"; } } });
    o.yAxis = axis(o, { type: "category", data: names, splitLine: { show: false } });
    var rev = steps.slice().reverse();
    o.series = [
      { type: "bar", stack: "g", itemStyle: { color: "transparent" }, emphasis: { disabled: true }, data: rev.map(function (s) { return s.start; }) },
      { type: "bar", stack: "g", barMaxWidth: 16, data: rev.map(function (s) {
        return { value: Math.max(s.duration, 0.05), itemStyle: { color: statusColor(s.status), borderRadius: 4 } };
      }) }
    ];
    return o;
  }
  function runBarsOption(spec) {
    var d = spec.data || [];
    if (!d.length) return null;
    var o = baseOption();
    o.legend.show = false;
    o.xAxis = axis(o, { type: "category", data: d.map(function (r) { return r.label; }), axisLabel: { color: css("--muted"), fontSize: 10, rotate: 30 } });
    o.yAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 11, formatter: function (v) { return v + " s"; } } });
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--border"), textStyle: { color: css("--text") },
                  formatter: function (p) { var r = d[p.dataIndex]; return "<b>" + r.label + "</b><br>" + r.status + " · " + r.value + " s"; } };
    o.series = [{ type: "bar", barMaxWidth: 26, data: d.map(function (r) { return { value: r.value, itemStyle: { color: statusColor(r.status), borderRadius: [5, 5, 0, 0] } }; }) }];
    return o;
  }
  var BUILDERS = { line: lineOption, bar: barOption, bars: pnlBarsOption, heatmap: heatmapOption, donut: donutOption, gantt: ganttOption, runbars: runBarsOption };
  var EMPTY_TEXT = { line: "Not enough data yet — the curve fills in as daily runs record equity.",
                     heatmap: "Monthly returns appear after the first month-end.", bars: "Daily P&L appears after two recorded sessions.",
                     donut: "Nothing to allocate yet.", gantt: "No steps recorded.", runbars: "No completed runs yet." };

  function disposeCharts() {
    charts.forEach(function (c) { try { c.dispose(); } catch (e) { /* ignore */ } });
    charts = [];
  }
  function renderCharts() {
    disposeCharts();
    var el = document.getElementById("charts-data");
    var specs = {};
    try { specs = el ? JSON.parse(el.textContent || "{}") : {}; } catch (e) { specs = {}; }
    document.querySelectorAll("[data-chart]").forEach(function (div) {
      var spec = specs[div.getAttribute("data-chart")];
      var opt = null;
      if (spec && BUILDERS[spec.type] && window.echarts) {
        try { opt = BUILDERS[spec.type](spec); } catch (e) { console.error(e); opt = null; }
      }
      if (!opt) {
        div.innerHTML = "";
        var empty = document.createElement("div");
        empty.className = "chart-empty";
        empty.textContent = window.echarts ? (spec && EMPTY_TEXT[spec.type]) || "No data yet" : "Charts unavailable";
        div.appendChild(empty);
        return;
      }
      div.innerHTML = "";
      var chart = window.echarts.init(div, null, { renderer: "canvas" });
      chart.setOption(opt);
      charts.push(chart);
    });
  }
  window.addEventListener("resize", function () { charts.forEach(function (c) { c.resize(); }); });

  // ------------------------------------------------------------------ tables
  function cellValue(td) {
    var v = td.getAttribute("data-sort");
    if (v === null) v = td.textContent.trim();
    var cleaned = String(v).replace(/[₹$,%+\s]/g, "");
    return /^-?\d+(\.\d+)?(e-?\d+)?$/i.test(cleaned) ? parseFloat(cleaned) : String(v).toLowerCase();
  }
  function initTables(root) {
    root.querySelectorAll("table.expandable tr.row-toggle").forEach(function (tr) {
      function toggle() { tr.classList.toggle("open"); var d = tr.nextElementSibling; if (d && d.classList.contains("row-detail")) d.classList.toggle("open"); }
      tr.addEventListener("click", function (e) { if (e.target.closest("a")) return; toggle(); });
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } });
    });
    root.querySelectorAll("table.sortable").forEach(function (table) {
      table.querySelectorAll("thead th").forEach(function (th, idx) {
        th.addEventListener("click", function () {
          var asc = !th.classList.contains("sorted-asc");
          table.querySelectorAll("thead th").forEach(function (h) { h.classList.remove("sorted-asc", "sorted-desc"); });
          th.classList.add(asc ? "sorted-asc" : "sorted-desc");
          var body = table.tBodies[0], rows = Array.prototype.slice.call(body.rows), groups = [];
          for (var i = 0; i < rows.length; i++) {
            if (rows[i].classList.contains("row-detail")) continue;
            var next = rows[i + 1] && rows[i + 1].classList.contains("row-detail") ? rows[i + 1] : null;
            groups.push([rows[i], next]);
          }
          groups.sort(function (a, b) {
            var x = cellValue(a[0].cells[idx] || a[0]), y = cellValue(b[0].cells[idx] || b[0]);
            if (x === y) return 0;
            if (typeof x !== typeof y) return (typeof x === "number" ? -1 : 1) * (asc ? 1 : -1);
            return (x < y ? -1 : 1) * (asc ? 1 : -1);
          });
          groups.forEach(function (g) { body.appendChild(g[0]); if (g[1]) body.appendChild(g[1]); });
        });
      });
    });
    root.querySelectorAll("table[data-filterable]").forEach(function (table) {
      var host = table.closest(".tbl-wrap") || table;
      if (host.previousElementSibling && host.previousElementSibling.classList.contains("tbl-filter")) return;
      if (table.tBodies[0] && table.tBodies[0].rows.length < 8) return;
      var wrap = document.createElement("div");
      wrap.className = "tbl-filter";
      var input = document.createElement("input");
      input.type = "search"; input.placeholder = "Filter rows…"; input.setAttribute("aria-label", "filter rows");
      wrap.appendChild(input);
      host.parentNode.insertBefore(wrap, host);
      input.addEventListener("input", function () {
        var q = input.value.trim().toLowerCase();
        Array.prototype.forEach.call(table.tBodies[0].rows, function (tr) {
          if (tr.classList.contains("row-detail")) { if (q) tr.classList.remove("open"); return; }
          tr.style.display = !q || tr.textContent.toLowerCase().indexOf(q) >= 0 ? "" : "none";
        });
      });
    });
    root.querySelectorAll("#order-filters select, #order-filters input[type=date], select[data-autosubmit]").forEach(function (el) {
      el.addEventListener("change", function () { el.form.submit(); });
    });
  }

  // ------------------------------------------------------------------ refresh (GET only)
  function setRefreshLabel(text, cls) {
    var box = document.getElementById("refresh-state"), label = document.getElementById("refresh-label");
    if (!box || !label) return;
    box.classList.remove("paused", "loading", "error");
    if (cls) box.classList.add(cls);
    label.textContent = text;
  }
  function snapshotUi(root) {
    return {
      open: Array.prototype.map.call(root.querySelectorAll("tr.row-toggle.open"), function (tr) { return tr.textContent.trim().slice(0, 120); }),
      details: Array.prototype.map.call(root.querySelectorAll("details[open] > summary"), function (s) { return s.textContent.trim(); }),
      filters: Array.prototype.map.call(root.querySelectorAll(".tbl-filter input"), function (i) { return i.value; })
    };
  }
  function restoreUi(root, snap) {
    root.querySelectorAll("tr.row-toggle").forEach(function (tr) {
      if (snap.open.indexOf(tr.textContent.trim().slice(0, 120)) >= 0) tr.click();
    });
    root.querySelectorAll("details > summary").forEach(function (s) {
      if (snap.details.indexOf(s.textContent.trim()) >= 0) s.parentNode.open = true;
    });
    root.querySelectorAll(".tbl-filter input").forEach(function (inp, i) {
      if (snap.filters[i]) { inp.value = snap.filters[i]; inp.dispatchEvent(new Event("input")); }
    });
  }
  function refresh() {
    if (state.loading) return;
    state.loading = true;
    setRefreshLabel("Refreshing…", "loading");
    fetch(window.location.href, { method: "GET", headers: { "X-Partial": "1" }, cache: "no-store", credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function (html) {
        var tpl = document.createElement("template");
        tpl.innerHTML = html;
        var content = tpl.content.getElementById("content-fragment"), status = tpl.content.getElementById("status-fragment");
        var main = document.getElementById("content");
        if (!content || !main) throw new Error("unexpected response");
        var snap = snapshotUi(main), y = window.scrollY;
        main.innerHTML = content.innerHTML;
        if (status) document.getElementById("status").innerHTML = status.innerHTML;
        initTables(main);
        renderCharts();
        restoreUi(main, snap);
        window.scrollTo(0, y);
        setRefreshLabel("Updated " + nowIST() + " IST");
      })
      .catch(function (e) { setRefreshLabel("Refresh failed (" + e.message + ") — retrying", "error"); })
      .then(function () { state.loading = false; schedule(); });
  }
  function schedule() {
    clearTimeout(state.timer);
    if (state.paused) { setRefreshLabel("Auto-refresh paused", "paused"); return; }
    var secs = parseInt(document.body.getAttribute("data-refresh"), 10) || 60;
    state.next = Date.now() + secs * 1000;
    state.timer = setTimeout(function () { if (document.hidden) { state.pendingWhileHidden = true; return; } refresh(); }, secs * 1000);
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && state.pendingWhileHidden && !state.paused) { state.pendingWhileHidden = false; refresh(); }
  });

  // ------------------------------------------------------------------ wiring
  function setPaused(p) {
    state.paused = p;
    try { localStorage.setItem("ts-paused", p ? "1" : "0"); } catch (e) { /* ignore */ }
    var btn = document.getElementById("refresh-toggle");
    if (btn) btn.innerHTML = p
      ? '<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="m7 4 13 8-13 8z"/></svg>'
      : '<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 5v14M15 5v14"/></svg>';
    schedule();
    if (!p) setRefreshLabel("Updated " + nowIST() + " IST");
  }
  document.addEventListener("DOMContentLoaded", function () {
    initTables(document);
    renderCharts();
    var t = document.getElementById("theme-toggle");
    if (t) t.addEventListener("click", function () {
      var next = theme() === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("ts-theme", next); } catch (e) { /* ignore */ }
      renderCharts();
    });
    var rt = document.getElementById("refresh-toggle");
    if (rt) rt.addEventListener("click", function () { setPaused(!state.paused); });
    var rn = document.getElementById("refresh-now");
    if (rn) rn.addEventListener("click", function () { refresh(); });
    var mb = document.getElementById("menu-btn"), sb = document.getElementById("sidebar");
    if (mb && sb) mb.addEventListener("click", function () { sb.classList.toggle("open"); });
    var paused = false;
    try { paused = localStorage.getItem("ts-paused") === "1"; } catch (e) { /* ignore */ }
    setPaused(paused);
  });

  window.__dashboard = { fmtMoney: fmtMoney, fmtCompact: fmtCompact, groupIndian: groupIndian, refresh: refresh };
})();
