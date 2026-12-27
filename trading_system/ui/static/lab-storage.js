/* Browser-local snapshots. Never writes to the server or paper ledger. */
(function () {
  "use strict";
  var KEY = "trading-desk.lab.runs.v1";
  var LIMIT = 20;

  function validate(run) {
    var r = run && run.result;
    if (!run || typeof run.id !== "string" || !Number.isFinite(Date.parse(run.saved_at)) ||
        !r || r.ok !== true || !r.params || !r.metrics || !r.charts || !r.strategy ||
        !r.cost_model || !r.monte_carlo || !r.tradegate_policy || !Array.isArray(r.trades) ||
        typeof r.symbol !== "string" || typeof r.data_fingerprint !== "string" ||
        !Number.isFinite(r.metrics.net_return_pct)) {
      throw new Error("Saved backtests are damaged or unsupported. Existing browser data was not changed.");
    }
    function requireShape(ok) {
      if (!ok) throw new Error("Saved snapshot is incomplete or damaged. Existing browser data was not changed.");
    }
    function strings(object, keys) {
      requireShape(!!object && keys.every(function (key) { return typeof object[key] === "string"; }));
    }
    function numbers(object, keys) {
      requireShape(!!object && keys.every(function (key) { return Number.isFinite(object[key]); }));
    }
    strings(r, ["symbol", "currency", "start_date", "end_date", "data_source", "data_badge", "engine_version"]);
    strings(r.strategy, ["short", "rule"]);
    strings(r.cost_model, ["label", "summary", "rates_as_of"]);
    strings(r.tradegate_policy, ["yaml"]);
    strings(r.params, ["symbol", "strategy", "range", "market", "cost_mode", "benchmark"]);
    numbers(r.params, ["capital", "fast_window", "slow_window", "rsi_period", "rsi_oversold", "rsi_overbought",
      "stop_loss_pct", "take_profit_pct", "position_size_pct", "slippage_bps", "mc_paths", "seed"]);
    numbers(r.metrics, ["net_return_pct", "gross_return_pct", "cost_drag_amount", "cost_drag_pct",
      "direct_costs_total", "path_effect_amount", "statutory_fees_total", "slippage_total",
      "final_equity_net", "final_equity_gross", "initial_capital", "trade_count"]);
    requireShape(Array.isArray(r.cost_model.breakdown));
    r.cost_model.breakdown.forEach(function (row) { strings(row, ["label"]); numbers(row, ["amount"]); });
    r.trades.forEach(function (t) {
      strings(t, ["entry_date", "exit_date", "reason"]);
      numbers(t, ["hold_days", "qty", "entry_price", "exit_price", "fees", "net_pnl", "return_pct"]);
    });
    ["lab-equity", "lab-drawdown"].forEach(function (key) {
      var chart = r.charts[key];
      requireShape(!!chart && Array.isArray(chart.series));
      chart.series.forEach(function (s) {
        strings(s, ["name"]);
        requireShape(Array.isArray(s.data) && s.data.every(function (point) {
          return Array.isArray(point) && typeof point[0] === "string" && Number.isFinite(point[1]);
        }));
      });
    });
    var heat = r.charts["lab-heatmap"], bands = r.monte_carlo.bands;
    requireShape(!!heat && Array.isArray(heat.data) && Array.isArray(heat.months) && Array.isArray(heat.years));
    requireShape(heat.data.every(function (point) {
      return Array.isArray(point) && point.length === 3 && point.every(Number.isFinite);
    }));
    requireShape(!!bands && Array.isArray(bands.dates) && bands.dates.every(function (s) { return typeof s === "string"; }));
    ["p5", "p25", "p50", "p75", "p95", "actual"].forEach(function (key) {
      requireShape(Array.isArray(bands[key]) && bands[key].length === bands.dates.length && bands[key].every(Number.isFinite));
    });
    return run;
  }
  // Container-level damage blocks all access (nothing is safe to rewrite). Individual runs that no longer validate,
  // e.g. saved by an older Lab with a different shape, are reported and preserved verbatim through later writes.
  function read(storage) {
    var text = storage.getItem(KEY);
    if (text === null) return { all: [], runs: [], unsupported: [] };
    var data;
    try { data = JSON.parse(text); }
    catch (e) { throw new Error("Saved backtests cannot be read. Existing browser data was not changed."); }
    if (!data || data.version !== 1 || !Array.isArray(data.runs) || data.runs.length > LIMIT) {
      throw new Error("Unsupported saved-backtest format. Existing browser data was not changed.");
    }
    var ids = new Set(), runs = [], unsupported = [];
    data.runs.forEach(function (run, index) {
      try { validate(run); }
      catch (e) {
        unsupported.push({ index: index, run: run, reason: e.message, snapshot: JSON.stringify(run) });
        return;
      }
      if (ids.has(run.id)) throw new Error("Duplicate saved-backtest IDs. Existing browser data was not changed.");
      ids.add(run.id);
      runs.push(run);
    });
    return { all: data.runs, runs: runs, unsupported: unsupported };
  }
  function load(storage) { return read(storage).runs; }
  function inspect(storage) {
    var state = read(storage);
    return { runs: state.runs, unsupported: state.unsupported };
  }
  function write(storage, runs) {
    try { storage.setItem(KEY, JSON.stringify({ version: 1, runs: runs })); }
    catch (e) { throw new Error("Could not save browser data (storage blocked or full). No changes were saved."); }
    return runs;
  }
  function save(storage, result) {
    var state = read(storage);
    if (state.all.length >= LIMIT) throw new Error("20 runs saved. Remove a saved run before saving another.");
    var run = validate({
      id: crypto.randomUUID(), saved_at: new Date().toISOString(),
      result: JSON.parse(JSON.stringify(result))
    });
    write(storage, [run].concat(state.all));
    return [run].concat(state.runs);
  }
  var CHANGED = "Saved data changed in another tab. Nothing was removed; review the list again.";
  // Removes only the readable run with this ID; unsupported entries are never matched by ID.
  function remove(storage, id) {
    var state = read(storage);
    var target = state.runs.find(function (run) { return run.id === id; });
    if (!target) throw new Error(CHANGED);
    write(storage, state.all.filter(function (run) { return run !== target; }));
    return state.runs.filter(function (run) { return run !== target; });
  }
  // Removes exactly the unsupported entry the user reviewed, identified by its serialized snapshot. The reviewed
  // position is preferred; if other tabs shifted entries, a single identical unsupported entry elsewhere is used.
  // Anything else (edited, removed, or ambiguous) aborts without writing.
  function removeUnsupported(storage, index, snapshot) {
    if (typeof snapshot !== "string") throw new Error(CHANGED);
    var state = read(storage);
    var matches = state.unsupported.filter(function (item) { return item.snapshot === snapshot; });
    var target = matches.find(function (item) { return item.index === index; }) ||
      (matches.length === 1 ? matches[0] : null);
    if (!target) throw new Error(CHANGED);
    write(storage, state.all.filter(function (_, i) { return i !== target.index; }));
    return { runs: state.runs, unsupported: state.unsupported.filter(function (item) { return item !== target; }) };
  }
  function differences(a, b) {
    var rows = [];
    function check(label, x, y) {
      if (x !== y) rows.push([label, x === null || x === undefined ? "None" : String(x),
        y === null || y === undefined ? "None" : String(y)]);
    }
    ["currency", "start_date", "end_date", "sessions", "engine_version", "data_fingerprint",
      "benchmark_fingerprint"].forEach(function (key) { check(key, a[key], b[key]); });
    function source(s) { return s === "cached_yahoo" ? "live_yahoo" : s; }
    check("data source", source(a.data_source), source(b.data_source));
    check("benchmark source", source(a.benchmark_source), source(b.benchmark_source));
    check("cost rates as of", a.cost_model.rates_as_of, b.cost_model.rates_as_of);
    Array.from(new Set(Object.keys(a.params).concat(Object.keys(b.params)))).forEach(function (key) {
      check(key, a.params[key], b.params[key]);
    });
    return rows;
  }
  var api = { load: load, inspect: inspect, save: save, remove: remove, removeUnsupported: removeUnsupported,
    differences: differences };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else window.LabStorage = api;
})();
