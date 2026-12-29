/* Pure CSV validation and exact decimal snapshot arithmetic; no IO or persistence. */
(function () {
  "use strict";
  var FIELDS = ["symbol", "quantity", "average_price", "last_price"];
  var ALIASES = {
    symbol: ["symbol", "instrument", "tradingsymbol", "ticker", "stock"],
    quantity: ["quantity", "qty", "holdingquantity", "holdingsquantity", "shares"],
    average_price: ["averageprice", "avgprice", "avgcost", "averagecost", "costprice", "costpershare"],
    last_price: ["lastprice", "ltp", "currentprice", "marketprice", "price"]
  };
  var META = {
    currency: ["currency", "ccy"],
    asset: ["assettype", "instrumenttype", "securitytype", "type", "segment"],
    exchange: ["exchange"],
    product: ["product", "producttype"]
  };
  var EXCHANGE_CURRENCY = new Map([
    ["nse", "INR"], ["bse", "INR"],
    ["nyse", "USD"], ["nasdaq", "USD"], ["amex", "USD"], ["arca", "USD"],
    ["nysearca", "USD"], ["bats", "USD"], ["iex", "USD"]
  ]);
  var SCALE = 100000000n, VALUE_SCALE = SCALE * SCALE;
  var MAX_VALUE = 1000000000000n * VALUE_SCALE;

  function normalized(s) { return s.toLowerCase().replace(/[^a-z0-9]/g, ""); }
  function fail(message) { throw new Error(message); }

  function parse(text) {
    if (typeof text !== "string" || text.length > 1048576) fail("CSV exceeds the 1 MiB limit.");
    text = text.replace(/^\uFEFF/, "");
    if (text.indexOf("\uFFFD") >= 0 || /[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(text)) {
      fail("CSV contains invalid text. Export a UTF-8 comma-separated CSV.");
    }
    var rows = [], row = [], cell = "", quoted = false, closed = false, line = 1, startLine = 1;
    function pushCell() {
      if (cell.length > 512) fail("CSV cell exceeds 512 characters near line " + line + ".");
      row.push(cell.trim()); cell = ""; closed = false;
      if (row.length > 100) fail("CSV exceeds 100 columns.");
    }
    function pushRow() {
      pushCell();
      if (row.some(function (value) { return value !== ""; })) rows.push({ cells: row, line: startLine });
      row = [];
      if (rows.length > 5001) fail("CSV exceeds 5,000 holdings.");
    }
    for (var i = 0; i < text.length; i++) {
      var c = text[i];
      if (quoted) {
        if (c === '"') {
          if (text[i + 1] === '"') { cell += '"'; i++; }
          else { quoted = false; closed = true; }
        } else {
          cell += c;
          if (c === "\n") line++;
        }
      } else if (c === ",") { pushCell(); }
      else if (c === "\r" || c === "\n") {
        pushRow();
        if (c === "\r" && text[i + 1] === "\n") i++;
        line++; startLine = line;
      } else if (c === '"' && cell === "" && !closed) { quoted = true; }
      else {
        if (closed || c === '"') fail("Malformed CSV quoting near line " + line + ".");
        cell += c;
      }
    }
    if (quoted) fail("Unclosed quoted CSV field.");
    if (cell || row.length || closed) pushRow();
    if (rows.length < 2) fail("CSV needs a header row and at least one holding.");
    var headers = rows.shift().cells, names = headers.map(normalized);
    if (headers.some(function (h) { return !h; }) || new Set(names).size !== names.length) {
      fail("Blank or duplicate header names are ambiguous. Give every column a unique name.");
    }
    if (rows.some(function (r) { return r.cells.length !== headers.length; })) {
      fail("CSV rows have different column counts. Use comma-separated CSV and quote numbers containing commas.");
    }
    return { headers: headers, rows: rows };
  }

  function suggest(headers) {
    var mapping = {}, ambiguous = [];
    FIELDS.forEach(function (field) {
      var matches = [];
      headers.forEach(function (h, i) { if (ALIASES[field].indexOf(normalized(h)) >= 0) matches.push(i); });
      mapping[field] = matches.length === 1 ? matches[0] : null;
      if (matches.length > 1) ambiguous.push(field);
    });
    return { mapping: mapping, ambiguous: ambiguous };
  }

  function decimal(raw) {
    var value = raw.trim();
    if (value.indexOf(",") >= 0) {
      if (!/^(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})(?:\.\d{1,8})?$/.test(value)) {
        fail("invalid thousands grouping");
      }
      value = value.replace(/,/g, "");
    }
    if (!/^\d+(?:\.\d{1,8})?$/.test(value) || value.length > 30) fail("expected a positive decimal (up to 8 decimals)");
    var parts = value.split("."), whole = parts[0].replace(/^0+(?=\d)/, ""), fraction = (parts[1] || "").replace(/0+$/, "");
    var units = BigInt(whole) * SCALE + BigInt((fraction + "00000000").slice(0, 8));
    if (units <= 0n) fail("zero is unsupported; supply a valid positive value or remove closed holdings");
    if (units > 1000000000000n * SCALE) fail("value exceeds supported limit");
    return { units: units, text: whole + (fraction ? "." + fraction : "") };
  }

  function symbol(raw) {
    var trimmed = raw.trim(), value = trimmed.toUpperCase();
    if (!/^[A-Za-z][A-Za-z0-9._&-]{0,31}$/.test(trimmed) ||
        /(?:\d(?:CE|PE)|FUT|USDT)$/.test(value) ||
        /^(?:TOTAL|SUBTOTAL|CASH|NAN|NONE|NULL)$/.test(value)) {
      fail("unsupported or unsafe symbol; use the exact cash-equity ticker, not a formula, total, exchange prefix or derivative");
    }
    return value;
  }

  function review(table, mapping, currency, asof, confirmed) {
    if (["INR", "USD"].indexOf(currency) < 0) fail("Choose one currency, INR or USD. There is no conversion.");
    var date = new Date(asof + "T00:00:00Z");
    var now = new Date();
    var today = [now.getFullYear(), String(now.getMonth() + 1).padStart(2, "0"), String(now.getDate()).padStart(2, "0")].join("-");
    if (!/^\d{4}-\d{2}-\d{2}$/.test(asof) || !Number.isFinite(date.getTime()) ||
        date.toISOString().slice(0, 10) !== asof || asof > today) fail("Choose a valid, non-future snapshot date from your broker.");
    if (!confirmed) fail("Confirm the file contains only settled long-only cash equities in the selected currency.");
    var columns = FIELDS.map(function (field) { return mapping[field]; });
    if (columns.some(function (i) { return !Number.isInteger(i) || i < 0 || i >= table.headers.length; }) ||
        new Set(columns).size !== 4) fail("Map each required field to a different source column.");
    var metadata = [];
    table.headers.forEach(function (header, i) {
      Object.keys(META).forEach(function (kind) {
        if (META[kind].indexOf(normalized(header)) >= 0) metadata.push({ kind: kind, column: i });
      });
    });
    var errors = [], seen = new Set(), holdings = [], cost = 0n, value = 0n;
    table.rows.forEach(function (row) {
      try {
        var cells = row.cells;
        metadata.forEach(function (meta) {
          var v = normalized(cells[meta.column]);
          if (meta.kind === "currency" && v !== currency.toLowerCase()) fail("currency column conflicts with selected currency");
          if (meta.kind === "asset" && ["eq", "equity", "equities", "stock", "stocks", "share", "shares", "etf", "equityetf", "cash", "nseeq", "bseeq"].indexOf(v) < 0) {
            fail("unsupported or missing asset type/segment; cash equities only");
          }
          // Check explicit venues before the canonical export drops these columns. Never guess from the ticker.
          var expectedCurrency;
          if (meta.kind === "exchange") {
            expectedCurrency = EXCHANGE_CURRENCY.get(v);
            if (!expectedCurrency) fail("unsupported or missing exchange; derivatives and currency exchanges are not supported");
          } else if (meta.kind === "asset" && (v === "nseeq" || v === "bseeq")) {
            expectedCurrency = "INR";
          }
          if (expectedCurrency && expectedCurrency !== currency) {
            fail("exchange or segment requires " + expectedCurrency + " prices. Check the broker prices and selected currency; use separate CSVs for different currencies");
          }
          if (meta.kind === "product" && ["cnc", "delivery", "cash", "equity"].indexOf(v) < 0) {
            fail("unsupported or missing product; no intraday, margin or derivative positions");
          }
        });
        var ticker = symbol(cells[mapping.symbol]);
        if (seen.has(ticker)) fail("duplicate symbol; reconcile lots, exchanges and accounts at source, do not double count");
        seen.add(ticker);
        var qty, avg, last;
        try { qty = decimal(cells[mapping.quantity]); } catch (e) { fail("quantity: " + e.message); }
        try { avg = decimal(cells[mapping.average_price]); } catch (e) { fail("average price: " + e.message); }
        try { last = decimal(cells[mapping.last_price]); } catch (e) { fail("last price: " + e.message); }
        var invested = qty.units * avg.units, market = qty.units * last.units;
        cost += invested; value += market;
        holdings.push({
          symbol: ticker, quantity: qty.text, average_price: avg.text, last_price: last.text,
          invested: invested, value: market, pnl: market - invested
        });
      } catch (e) { errors.push("Row " + row.line + ": " + e.message + "."); }
    });
    if (errors.length) fail("No totals or export produced. Fix " + errors.length + " row(s):\n" +
      errors.slice(0, 20).join("\n") + (errors.length > 20 ? "\nOnly the first 20 errors are shown." : ""));
    if (!holdings.length || cost <= 0n || value <= 0n || cost > MAX_VALUE || value > MAX_VALUE) {
      fail("No totals produced: empty holdings or aggregate cost/value exceeds the supported 1 trillion currency-unit limit.");
    }
    holdings.forEach(function (holding) { holding.weight = Number(holding.value) / Number(value) * 100; });
    var largest = holdings.reduce(function (a, b) { return a.value >= b.value ? a : b; });
    return { currency: currency, asof: asof, holdings: holdings, invested: cost, value: value, pnl: value - cost, largest: largest };
  }

  function money(units, currency) {
    var negative = units < 0n, absolute = negative ? -units : units;
    var cents = (absolute * 100n + VALUE_SCALE / 2n) / VALUE_SCALE;
    return (negative && cents ? "-" : "") + new Intl.NumberFormat(currency === "INR" ? "en-IN" : "en-US", {
      style: "currency", currency: currency, minimumFractionDigits: 2, maximumFractionDigits: 2
    }).format(Number(cents) / 100);
  }
  function canonical(snapshot) {
    return FIELDS.join(",") + "\r\n" + snapshot.holdings.map(function (h) {
      return FIELDS.map(function (field) { return h[field]; }).join(",");
    }).join("\r\n") + "\r\n";
  }
  var api = { parse: parse, suggest: suggest, review: review, money: money, canonical: canonical };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else window.HoldingsCSV = api;
})();
