/* Paper trading desk - client behaviour. Read-only: only GET requests are ever made.
   Clocks and countdowns use the browser clock; exchange sessions and run times come from the server
   (exchange calendars / scheduler). No prices are simulated or interpolated client-side. */
(function () {
  "use strict";

  var IST = "Asia/Kolkata";
  var charts = [];
  var state = { paused: false, timer: null, loading: false, chrome: {} };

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
  function signedPct(v, digits) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var p = v * 100, d = digits === undefined ? 2 : digits;
    if (Math.abs(p) < 0.5 * Math.pow(10, -d)) return (0).toFixed(d) + "%";
    return (p > 0 ? "▲ +" : "▼ ") + p.toFixed(d) + "%";
  }
  function timeIn(tz, d) {
    return d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZone: tz });
  }
  function nowIST() { return timeIn(IST, new Date()); }
  function hhmmIST(d) { return d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: IST }); }
  function dayIST(d) { return d.toLocaleDateString("en-GB", { weekday: "short", day: "2-digit", month: "short", timeZone: IST }); }
  function dmIST(d) { return d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", timeZone: IST }); }
  function span(ms) {
    var s = Math.max(0, Math.floor(ms / 1000)), d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600),
        m = Math.floor(s % 3600 / 60), sec = s % 60;
    function p(n) { return (n < 10 ? "0" : "") + n; }
    return d >= 2 ? d + "d " + p(h) + "h" : p(h + d * 24) + ":" + p(m) + ":" + p(sec);
  }

  // ------------------------------------------------------------------ clocks, sessions, countdowns
  function readChrome(el) {
    try { return el ? JSON.parse(el.textContent || "{}") || {} : {}; } catch (e) { return {}; }
  }
  function marketStatus(cell, info, now) {
    var badge = cell.querySelector(".mkt-state"), when = cell.querySelector("[data-role=when]"), detail = cell.querySelector("[data-role=detail]");
    var sessions = (info && info.sessions) || [];
    badge.className = "mkt-state";
    if (!sessions.length) { badge.textContent = "—"; when.textContent = "—"; detail.textContent = "exchange calendar unavailable"; return; }
    var t = now.getTime();
    for (var i = 0; i < sessions.length; i++) {
      var s = sessions[i], o = Date.parse(s.open), c = Date.parse(s.close);
      if (t >= o && t < c) {
        var early = s.kind && s.kind !== "regular";
        badge.textContent = early ? (s.kind === "special" ? "SPECIAL" : "EARLY CLOSE") : "OPEN";
        badge.classList.add(early ? "early" : "open");
        when.textContent = "closes " + span(c - t);
        detail.textContent = "close " + hhmmIST(new Date(c)) + " IST" + (s.description ? " · " + s.description : "");
        return;
      }
      if (o > t) {
        badge.textContent = "CLOSED"; badge.classList.add("closed");
        when.textContent = "opens " + span(o - t);
        detail.textContent = dayIST(new Date(o)) + " " + hhmmIST(new Date(o)) + " IST" + (info.holiday ? " · today: " + info.holiday : "");
        return;
      }
    }
    badge.textContent = "CLOSED"; badge.classList.add("closed"); when.textContent = "—"; detail.textContent = "no session in the next 10 days";
  }
  function tick() {
    var now = new Date();
    document.querySelectorAll("[data-clock]").forEach(function (el) { el.textContent = timeIn(el.getAttribute("data-clock"), now); });
    document.querySelectorAll("[data-date]").forEach(function (el) {
      el.textContent = now.toLocaleDateString("en-GB", { weekday: "short", day: "2-digit", month: "short", timeZone: el.getAttribute("data-date") });
    });
    var sessions = state.chrome.sessions || {};
    document.querySelectorAll("[data-market-status]").forEach(function (cell) { marketStatus(cell, sessions[cell.getAttribute("data-market-status")], now); });
    document.querySelectorAll("[data-countdown]").forEach(function (el) {
      var at = Date.parse(el.getAttribute("data-countdown"));
      if (isNaN(at)) { el.textContent = "—"; return; }
      el.textContent = at > now.getTime() ? "T−" + span(at - now.getTime()) : "due · next tick";
    });
  }

  // ------------------------------------------------------------------ theme
  function theme() { return document.documentElement.getAttribute("data-theme") || "dark"; }
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function palette() {
    return theme() === "dark"
      ? ["#ffab1a", "#3ec7ff", "#c79bff", "#20d07a", "#ff7ab6", "#a3e635", "#fb923c", "#94a3b8"]
      : ["#b86e00", "#0369a1", "#7c3aed", "#0f8a4c", "#db2777", "#4d7c0f", "#c2410c", "#475569"];
  }
  var STATUS_COLORS = {
    succeeded: "--good", FILLED: "--good", failed: "--bad", REJECTED: "--bad", abandoned: "--bad",
    blocked: "--warn", EXPIRED: "--warn", PARTIALLY_FILLED: "--warn", running: "--info", SUBMITTED: "--info",
    NEW: "--accent", skipped: "--muted", CANCELLED: "--muted"
  };
  var STATUS_SYMBOL = { succeeded: "circle", failed: "triangle", abandoned: "triangle", blocked: "diamond", skipped: "rect", running: "pin" };
  function statusColor(s) { return css(STATUS_COLORS[s] || "--accent"); }
  function mono() { return css("--mono") || "monospace"; }

  function baseOption() {
    var text = css("--text-2"), muted = css("--muted"), grid = css("--chart-grid");
    return {
      color: palette(), backgroundColor: "transparent", animation: false,
      textStyle: { fontFamily: mono(), color: text, fontSize: 10.5 },
      grid: { left: 4, right: 10, top: 24, bottom: 4, containLabel: true },
      tooltip: { trigger: "axis", backgroundColor: css("--panel"), borderColor: css("--accent"), borderWidth: 1, textStyle: { color: css("--text"), fontSize: 11, fontFamily: mono() },
                 axisPointer: { type: "cross", lineStyle: { color: muted }, crossStyle: { color: muted }, label: { backgroundColor: css("--panel-3"), color: css("--text"), fontFamily: mono() } } },
      legend: { top: 0, left: 0, textStyle: { color: text, fontSize: 10 }, icon: "rect", itemWidth: 10, itemHeight: 3, type: "scroll" },
      _axis: { axisLine: { lineStyle: { color: grid } }, axisLabel: { color: muted, fontSize: 9.5 }, splitLine: { lineStyle: { color: grid } } }
    };
  }
  function axis(base, extra) {
    var a = JSON.parse(JSON.stringify(base._axis));
    for (var k in extra) a[k] = extra[k];
    return a;
  }
  function timeAxis(base) {
    return axis(base, { type: "time", minInterval: 86400000, splitLine: { show: false },
                        axisLabel: { color: css("--muted"), fontSize: 9.5, hideOverlap: true,
                                     formatter: { year: "{yyyy}", month: "{MMM} {yy}", day: "{dd} {MMM}", hour: "{dd} {MMM}", minute: "{dd} {MMM}" } } });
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
      : { scale: true, boundaryGap: ["8%", "8%"] };
    if (spec.y === "pct" && hi <= 0 && hi - lo >= 1e-9) yExtra.max = 0;
    o.yAxis = axis(o, Object.assign({ type: "value", position: "right", axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: yf } }, yExtra));
    o.tooltip.valueFormatter = function (v) { return v === null || v === undefined ? "—" : (spec.y === "pct" ? v.toFixed(2) + "%" : spec.y === "money" ? fmtMoney(v, spec.currency) : fmtNum(v, 2)); };
    var bad = css("--bad"), pal = palette();
    o.series = series.map(function (s, i) {
      var isBench = /benchmark|buy & hold|^SPY$|^NIFTYBEES$/i.test(s.name) || (spec.highlight && s.name === spec.highlight);
      var under = spec.area && spec.y === "pct";
      return {
        name: s.name, type: "line", data: s.data, showSymbol: maxLen < 25, symbolSize: spec.mini ? 4 : 6, smooth: false, sampling: "lttb",
        step: under ? false : undefined,
        lineStyle: { width: isBench ? 1.4 : 1.8, type: isBench && series.length > 1 ? "dashed" : "solid", color: under ? (i === 0 ? bad : pal[i % pal.length]) : undefined },
        itemStyle: under ? { color: i === 0 ? bad : pal[i % pal.length] } : undefined,
        areaStyle: under ? { opacity: i === 0 ? 0.25 : 0.06, color: i === 0 ? bad : undefined }
          : (i === 0 && !spec.backtest && series.length <= 3 ? { opacity: 0.07 } : undefined),
        emphasis: { focus: "series" }
      };
    });
    if (spec.markLineX && o.series.length) {
      o.series[0].markLine = { symbol: "none", silent: true, label: { formatter: "holdout →", color: css("--muted"), position: "insideEndTop" },
                               lineStyle: { color: css("--warn"), type: "dashed" }, data: [{ xAxis: spec.markLineX }] };
    }
    if (spec.y === "index" && o.series.length) {
      var ml = o.series[0].markLine || { symbol: "none", silent: true, data: [] };
      ml.data = (ml.data || []).concat([{ yAxis: 100, lineStyle: { color: css("--muted"), type: "dotted", opacity: 0.6 }, label: { show: false } }]);
      ml.symbol = "none"; ml.silent = true;
      o.series[0].markLine = ml;
    }
    if (spec.compact) { o.grid.top = 20; o.legend.textStyle.fontSize = 9.5; }
    if (spec.mini) { o.legend.show = series.length > 1; o.grid.top = series.length > 1 ? 20 : 6; }
    if (spec.backtest) {
      o.graphic = [{ type: "text", left: "center", top: "middle", silent: true,
                     style: { text: "BACKTEST", fontSize: 44, fontWeight: 800, fill: css("--muted"), opacity: 0.09 } }];
      o.dataZoom = [{ type: "inside" }];
    }
    return o;
  }
  function barOption(spec) {
    var o = baseOption();
    o.xAxis = axis(o, { type: "category", data: spec.categories, axisLabel: { color: css("--muted"), fontSize: 9.5, interval: 0, rotate: spec.categories.length > 6 ? 30 : 0 } });
    o.yAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: spec.currency ? function (v) { return fmtCompact(v, spec.currency); } : null } });
    o.tooltip.trigger = "axis"; o.tooltip.axisPointer = { type: "shadow" };
    if (spec.currency) o.tooltip.valueFormatter = function (v) { return fmtMoney(v, spec.currency); };
    if ((spec.series || []).length < 2) o.legend.show = false;
    o.series = (spec.series || []).map(function (s) {
      return {
        name: s.name, type: "bar", stack: spec.stack ? "total" : undefined, barMaxWidth: 36, data: s.data.map(function (v, i) {
          return spec.colorByCategory ? { value: v, itemStyle: { color: statusColor(spec.categories[i]) } } : v;
        }), label: spec.colorByCategory ? { show: true, position: "top", color: css("--text-2"), fontFamily: mono() } : undefined
      };
    });
    return o;
  }
  function pnlBarsOption(spec) {
    if (!spec.data || !spec.data.length) return null;
    var o = baseOption(), good = css("--good"), bad = css("--bad");
    o.legend.show = false;
    o.xAxis = timeAxis(o);
    o.yAxis = axis(o, { type: "value", position: "right", axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: function (v) { return fmtCompact(v, spec.currency); } } });
    o.tooltip.valueFormatter = function (v) { return (v > 0 ? "▲ +" : v < 0 ? "▼ " : "") + fmtMoney(v, spec.currency); };
    o.series = [{ name: "Daily P&L", type: "bar", barMaxWidth: 14, data: spec.data.map(function (p) {
      return { value: p, itemStyle: { color: p[1] >= 0 ? good : bad } };
    }) }];
    return o;
  }
  function heatmapOption(spec) {
    if (!spec.data || !spec.data.length) return null;
    var o = baseOption();
    var m = Math.max(1, Math.max.apply(null, spec.data.map(function (d) { return Math.abs(d[2]); })));
    o.legend.show = false;
    o.grid = { left: 4, right: 4, top: 6, bottom: 34, containLabel: true };
    o.tooltip = { position: "top", backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono() },
                  formatter: function (p) { return spec.months[p.data[0]] + " " + spec.years[p.data[1]] + ": <b>" + (p.data[2] > 0 ? "▲ +" : p.data[2] < 0 ? "▼ " : "") + p.data[2].toFixed(2) + "%</b>"; } };
    o.xAxis = axis(o, { type: "category", data: spec.months, splitLine: { show: false } });
    o.yAxis = axis(o, { type: "category", data: spec.years, splitLine: { show: false } });
    o.visualMap = { min: -m, max: m, calculable: false, orient: "horizontal", left: "center", bottom: 0, itemHeight: 110, itemWidth: 8,
                    textStyle: { color: css("--muted"), fontSize: 9.5 }, inRange: { color: [css("--bad"), css("--panel-3"), css("--good")] }, formatter: function (v) { return v.toFixed(1) + "%"; } };
    o.series = [{ type: "heatmap", data: spec.data, label: { show: true, color: css("--text"), fontSize: 10, fontFamily: mono(), formatter: function (p) { return (p.data[2] > 0 ? "+" : "") + p.data[2].toFixed(1) + "%"; } },
                  itemStyle: { borderColor: css("--panel"), borderWidth: 2 } }];
    return o;
  }
  function donutOption(spec) {
    if (!spec.data || !spec.data.length) return null;
    var o = baseOption();
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono() },
                  formatter: function (p) { return p.name + "<br><b>" + fmtMoney(p.value, spec.currency) + "</b> (" + p.percent.toFixed(1) + "%)"; } };
    o.legend = { type: "scroll", orient: "vertical", right: 0, top: "middle", textStyle: { color: css("--text-2"), fontSize: 10 }, icon: "rect", itemWidth: 8 };
    o.series = [{ type: "pie", radius: ["50%", "76%"], center: ["35%", "50%"], padAngle: 1, itemStyle: { borderColor: css("--panel"), borderWidth: 1 }, label: { show: false }, data: spec.data }];
    return o;
  }
  // Diverging P&L colour (clamped at +/-8%); the label always carries the sign and an arrow as well.
  function pnlColor(pct) {
    var neutral = theme() === "dark" ? [34, 43, 58] : [214, 221, 231];
    var end = (pct || 0) >= 0 ? (theme() === "dark" ? [20, 160, 92] : [22, 150, 84]) : (theme() === "dark" ? [214, 52, 70] : [210, 40, 60]);
    var k = Math.min(1, Math.abs(pct || 0) / 0.08);
    k = Math.sqrt(k);
    var c = neutral.map(function (n, i) { return Math.round(n + (end[i] - n) * k); });
    return "rgb(" + c.join(",") + ")";
  }
  function treemapOption(spec) {
    var d = (spec.data || []).filter(function (x) { return x.value > 0; });
    if (!d.length) return null;
    var o = baseOption();
    o.legend.show = false;
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono(), fontSize: 11 },
                  formatter: function (p) {
                    var x = p.data;
                    return "<b>" + x.name + "</b> · " + (x.group || "") + "<br>MV " + fmtMoney(x.value, spec.currency) + " · weight " + ((x.weight || 0) * 100).toFixed(2) +
                      "%<br>Unrealised " + (x.pnl >= 0 ? "▲ +" : "▼ ") + fmtMoney(x.pnl, spec.currency) + " (" + signedPct(x.pnl_pct) + ")";
                  } };
    o.series = [{
      type: "treemap", roam: false, nodeClick: false, breadcrumb: { show: false }, left: 0, right: 0, top: 0, bottom: 0, squareRatio: 0.9,
      itemStyle: { borderColor: css("--panel"), borderWidth: 1, gapWidth: 1 },
      label: { show: true, fontFamily: mono(), fontSize: 10, color: "#f4f7fb", overflow: "truncate", lineHeight: 12,
               formatter: function (p) { return (p.data.weight || 0) < (spec.labelMin || 0.012) ? "" : p.data.name + "\n" + signedPct(p.data.pnl_pct, 1); } },
      upperLabel: { show: false },
      data: d.map(function (x) { return { name: x.name, value: x.value, weight: x.weight, pnl: x.pnl, pnl_pct: x.pnl_pct, group: x.group,
                                          itemStyle: { color: pnlColor(x.pnl_pct) },
                                          label: { color: theme() === "dark" || Math.abs(x.pnl_pct || 0) > 0.03 ? "#f4f7fb" : "#0c1420" } }; })
    }];
    return o;
  }
  function hbarOption(spec) {
    var d = (spec.data || []).slice();
    if (!d.length) return null;
    var o = baseOption();
    o.legend.show = false;
    o.grid = { left: 14, right: 52, top: 6, bottom: 4, containLabel: true };
    var cats = d.map(function (x) { return x.name; }).reverse();
    var kindColor = { ETF: "#b26bff", Stock: css("--accent-2"), Cash: css("--muted") };
    o.xAxis = axis(o, { type: "value", max: function (v) { return Math.max(10, Math.ceil(v.max / 10) * 10); }, axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: "{value}%" } });
    o.yAxis = axis(o, { type: "category", data: cats, axisLabel: { color: css("--text-2"), fontSize: 10, width: 160, overflow: "truncate", margin: 6 }, splitLine: { show: false } });
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono(), fontSize: 11 },
                  formatter: function (p) { var x = d[d.length - 1 - p.dataIndex]; return "<b>" + x.name + "</b><br>" + x.value.toFixed(2) + "% of equity · " + fmtMoney(x.money, spec.currency) +
                    (x.kind === "Cash" ? "" : "<br>Unrealised " + (x.pnl >= 0 ? "▲ +" : "▼ ") + fmtMoney(x.pnl, spec.currency)); } };
    o.series = [{ type: "bar", barMaxWidth: 12, data: d.slice().reverse().map(function (x) { return { value: x.value, itemStyle: { color: kindColor[x.kind] || css("--accent") } }; }),
                  label: { show: true, position: "right", color: css("--text-2"), fontFamily: mono(), fontSize: 10, formatter: function (p) { return p.value.toFixed(1) + "%"; } } }];
    return o;
  }
  function timelineOption(spec) {
    var pts = spec.points || [];
    if (!pts.length) return null;
    var o = baseOption();
    o.legend.show = false;
    o.grid = { left: 4, right: 12, top: 8, bottom: 4, containLabel: true };
    o.xAxis = axis(o, { type: "time", splitLine: { show: true, lineStyle: { color: css("--chart-grid") } },
                        axisLabel: { color: css("--muted"), fontSize: 9.5, hideOverlap: true, formatter: function (v) { var d = new Date(v); return dmIST(d) + " " + hhmmIST(d); } } });
    o.yAxis = axis(o, { type: "category", data: spec.lanes, splitLine: { show: true, lineStyle: { color: css("--chart-grid") } } });
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono(), fontSize: 11 },
                  formatter: function (p) { var r = p.data.r; var d = new Date(r.t);
                    return "<b>" + r.label + "</b><br>" + r.status.toUpperCase() + (r.pending ? " · data pending" : "") + "<br>" + dayIST(d) + " " + hhmmIST(d) + " IST" + (r.dur !== null ? " · " + r.dur + " s" : ""); } };
    o.series = [{ type: "scatter", data: pts.map(function (r) {
      return { value: [r.t, r.lane], r: r, symbol: STATUS_SYMBOL[r.status] || "circle", symbolSize: r.status === "succeeded" ? 8 : 11,
               itemStyle: { color: statusColor(r.status), borderColor: r.pending ? css("--warn") : "transparent", borderWidth: 2 } };
    }) }];
    return o;
  }
  function ganttOption(spec) {
    var steps = spec.steps || [];
    if (!steps.length) return null;
    var o = baseOption();
    var names = steps.map(function (s) { return s.name; }).reverse();
    o.legend.show = false;
    o.grid.top = 6;
    o.tooltip = { trigger: "axis", axisPointer: { type: "shadow" }, backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono() },
                  formatter: function (ps) { var p = ps[1] || ps[0], s = steps[steps.length - 1 - p.dataIndex]; return "<b>" + s.name + "</b><br>" + s.status + " · " + s.duration.toFixed(2) + " s<br>+" + s.start.toFixed(1) + " s"; } };
    o.xAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: function (v) { return v + " s"; } } });
    o.yAxis = axis(o, { type: "category", data: names, splitLine: { show: false } });
    var rev = steps.slice().reverse();
    o.series = [
      { type: "bar", stack: "g", itemStyle: { color: "transparent" }, emphasis: { disabled: true }, data: rev.map(function (s) { return s.start; }) },
      { type: "bar", stack: "g", barMaxWidth: 12, data: rev.map(function (s) { return { value: Math.max(s.duration, 0.05), itemStyle: { color: statusColor(s.status) } }; }) }
    ];
    return o;
  }
  function runBarsOption(spec) {
    var d = spec.data || [];
    if (!d.length) return null;
    var o = baseOption();
    o.legend.show = false;
    o.xAxis = axis(o, { type: "category", data: d.map(function (r) { return r.label; }), axisLabel: { color: css("--muted"), fontSize: 9, rotate: 30 } });
    o.yAxis = axis(o, { type: "value", axisLabel: { color: css("--muted"), fontSize: 9.5, formatter: function (v) { return v + " s"; } } });
    o.tooltip = { trigger: "item", backgroundColor: css("--panel"), borderColor: css("--accent"), textStyle: { color: css("--text"), fontFamily: mono() },
                  formatter: function (p) { var r = d[p.dataIndex]; return "<b>" + r.label + "</b><br>" + r.status + " · " + r.value + " s"; } };
    o.series = [{ type: "bar", barMaxWidth: 20, data: d.map(function (r) { return { value: r.value, itemStyle: { color: statusColor(r.status) } }; }) }];
    return o;
  }
  var BUILDERS = { line: lineOption, bar: barOption, bars: pnlBarsOption, heatmap: heatmapOption, donut: donutOption, gantt: ganttOption,
                   runbars: runBarsOption, treemap: treemapOption, hbar: hbarOption, timeline: timelineOption };
  var EMPTY_TEXT = { line: "Not enough data yet — the curve fills in as daily runs record equity.",
                     heatmap: "Monthly returns appear after the first month-end.", bars: "Daily P&L appears after two recorded sessions.",
                     donut: "Nothing to allocate yet.", gantt: "No steps recorded.", runbars: "No completed runs yet.",
                     treemap: "No holdings.", hbar: "No exposure.", timeline: "No runs yet." };

  function disposeCharts() {
    charts.forEach(function (c) { try { c.dispose(); } catch (e) { /* ignore */ } });
    charts = [];
  }
  function renderCharts() {
    disposeCharts();
    var el = document.getElementById("charts-data");
    var specs = {};
    try { specs = el ? JSON.parse(el.textContent || "{}") || {} : {}; } catch (e) { specs = {}; }
    document.querySelectorAll("[data-chart]").forEach(function (div) {
      var spec = specs[div.getAttribute("data-chart")];
      var opt = null;
      if (spec && BUILDERS[spec.type] && window.echarts) {
        try { opt = BUILDERS[spec.type](spec); } catch (e) { console.error(e); opt = null; }
      }
      div.innerHTML = "";
      if (!opt) {
        var empty = document.createElement("div");
        empty.className = "chart-empty";
        empty.textContent = window.echarts ? (spec && EMPTY_TEXT[spec.type]) || "No data yet" : "Charts unavailable";
        div.appendChild(empty);
        return;
      }
      var chart = window.echarts.init(div, null, { renderer: "canvas" });
      chart.setOption(opt);
      if (spec.type === "timeline") {
        chart.on("click", function (p) {
          if (p.data && p.data.r && p.data.r.run_id) {
            var runsTab = document.querySelector('.tab[data-hotkey="6"]');
            var base = (runsTab && runsTab.getAttribute("href")) || "/runs";
            window.location.href = base + (base.indexOf("?") >= 0 ? "&" : "?") + "run=" + encodeURIComponent(p.data.r.run_id);
          }
        });
      }
      charts.push(chart);
    });
  }
  var resizeTimer = null;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () { charts.forEach(function (c) { c.resize(); }); }, 120);
  });

  // ------------------------------------------------------------------ tables
  function cellValue(td) {
    var v = td.getAttribute("data-sort");
    if (v === null) v = td.textContent.trim();
    var cleaned = String(v).replace(/[₹$,%+\s▲▼]/g, "");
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
      input.type = "search"; input.placeholder = "Filter rows…  ( / )"; input.setAttribute("aria-label", "filter rows");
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
  function isStaticDemo() { return document.body && document.body.getAttribute("data-static-demo") === "1"; }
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
    if (isStaticDemo()) { tick(); renderCharts(); setRefreshLabel("Static snapshot", "paused"); return; }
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
        var chrome = tpl.content.getElementById("chrome-fragment");
        if (chrome) state.chrome = readChrome(chrome);
        initTables(main);
        renderCharts();
        restoreUi(main, snap);
        tick();
        window.scrollTo(0, y);
        setRefreshLabel("Updated " + nowIST() + " IST");
      })
      .catch(function (e) { setRefreshLabel("Refresh failed (" + e.message + ") — retrying", "error"); })
      .then(function () { state.loading = false; schedule(); });
  }
  function schedule() {
    clearTimeout(state.timer);
    if (document.body && document.body.getAttribute("data-page") === "lab") {
      setRefreshLabel(isStaticDemo() ? "Static snapshot" : "Interactive Lab · On-Demand", "paused");
      return;
    }
    if (isStaticDemo()) { setRefreshLabel("Static snapshot", "paused"); return; }
    if (state.paused) { setRefreshLabel("Auto-refresh paused", "paused"); return; }
    var secs = parseInt(document.body.getAttribute("data-refresh"), 10) || 60;
    state.timer = setTimeout(function () { if (document.hidden) { state.pendingWhileHidden = true; return; } refresh(); }, secs * 1000);
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && state.pendingWhileHidden && !state.paused) { state.pendingWhileHidden = false; refresh(); }
  });

  // ------------------------------------------------------------------ toggles & keyboard
  function store(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* ignore */ } }
  function setPaused(p) {
    if (isStaticDemo()) { state.paused = true; setRefreshLabel("Static snapshot", "paused"); return; }
    state.paused = p;
    store("ts-paused", p ? "1" : "0");
    var btn = document.getElementById("refresh-toggle");
    if (btn) btn.textContent = p ? "▶" : "❚❚";
    schedule();
    if (!p) setRefreshLabel("Updated " + nowIST() + " IST");
  }
  function toggleTheme() {
    var next = theme() === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    store("ts-theme", next);
    renderCharts();
  }
  function toggleDensity() {
    var root = document.documentElement, next = root.getAttribute("data-density") === "expanded" ? "compact" : "expanded";
    root.setAttribute("data-density", next);
    store("ts-density", next);
    var b = document.getElementById("density-toggle");
    if (b) b.textContent = next === "expanded" ? "EXP" : "CMP";
    charts.forEach(function (c) { c.resize(); });
  }
  function toggleHelp(force) {
    var h = document.getElementById("help");
    if (h) h.classList.toggle("open", force === undefined ? !h.classList.contains("open") : force);
  }
  document.addEventListener("keydown", function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target, tag = t && t.tagName;
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || (t && t.isContentEditable)) {
      if (e.key === "Escape" && t.blur) t.blur();
      return;
    }
    var tab = document.querySelector('.tab[data-hotkey="' + e.key + '"]');
    if (tab) { e.preventDefault(); window.location.href = tab.getAttribute("href"); return; }
    var k = e.key.toLowerCase();
    if (k === "d") toggleDensity();
    else if (k === "t") toggleTheme();
    else if (k === "r") refresh();
    else if (k === "p") setPaused(!state.paused);
    else if (e.key === "?") toggleHelp();
    else if (e.key === "Escape") toggleHelp(false);
    else if (e.key === "/") {
      var f = document.querySelector(".tbl-filter input, #order-filters input[type=search]");
      if (f) { e.preventDefault(); f.focus(); }
    } else return;
  });

  document.addEventListener("DOMContentLoaded", function () {
    state.chrome = readChrome(document.getElementById("chrome-data"));
    initTables(document);
    renderCharts();
    tick();
    setInterval(tick, 1000);
    var bind = function (id, fn) { var el = document.getElementById(id); if (el) el.addEventListener("click", fn); };
    bind("theme-toggle", toggleTheme);
    bind("density-toggle", toggleDensity);
    bind("refresh-toggle", function () { setPaused(!state.paused); });
    bind("refresh-now", function () { refresh(); });
    bind("help-toggle", function () { toggleHelp(); });
    var help = document.getElementById("help");
    if (help) help.addEventListener("click", function (e) { if (e.target === help) toggleHelp(false); });
    var db = document.getElementById("density-toggle");
    if (db) db.textContent = document.documentElement.getAttribute("data-density") === "expanded" ? "EXP" : "CMP";
    var paused = false;
    try { paused = localStorage.getItem("ts-paused") === "1"; } catch (e) { /* ignore */ }
    setPaused(paused);
  });

  window.__dashboard = { fmtMoney: fmtMoney, fmtCompact: fmtCompact, groupIndian: groupIndian, refresh: refresh, signedPct: signedPct };
})();
