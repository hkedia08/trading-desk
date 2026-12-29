/* File contents live only in closures and DOM. No network, analytics or browser storage. */
(function () {
  "use strict";
  if (!document.getElementById("holdings-root")) return;
  var csv = window.HoldingsCSV, table = null, snapshot = null, generation = 0, downloads = new Set();
  var fields = ["symbol", "quantity", "average_price", "last_price"];
  function el(id) { return document.getElementById("holdings-" + id); }
  function error(message) { el("error").textContent = message; el("error").hidden = !message; }
  function revokeDownloads() { downloads.forEach(function (url) { URL.revokeObjectURL(url); }); downloads.clear(); }
  function updateTableHint() {
    var wrap = el("table-wrap");
    el("scroll-hint").hidden = !snapshot || wrap.scrollWidth <= wrap.clientWidth + 1;
  }
  function discardResult() {
    snapshot = null; revokeDownloads();
    el("results").hidden = true; el("empty").hidden = false; el("export").disabled = true;
    el("rows").replaceChildren();
    el("allocation").replaceChildren();
    el("ticker").replaceChildren();
    el("research").disabled = true;
    el("scroll-hint").hidden = true;
    ["invested", "value", "pnl", "pnl-percent", "largest", "provenance", "export-guidance", "allocation-note"].forEach(function (id) { el(id).textContent = ""; });
    error("");
  }
  function clear() {
    generation++; table = null; discardResult();
    el("form").reset();
    fields.forEach(function (field) { el(field).replaceChildren(); });
    el("mapping").hidden = true; el("review").disabled = true;
    el("clear").hidden = true;
    el("file-status").textContent = "File and results cleared from this tab. Choose a file to start again.";
  }
  el("clear").addEventListener("click", function () { clear(); el("file").focus(); });
  async function readFile(file) {
    var ticket = ++generation;
    table = null; discardResult(); el("confirm").checked = false;
    // A replacement file must never inherit the previous file's currency or broker date.
    el("currency").value = ""; el("asof").value = "";
    fields.forEach(function (field) { el(field).replaceChildren(); });
    el("mapping").hidden = true; el("review").disabled = true;
    el("file-status").textContent = "Reading file locally...";
    if (!file) { el("file-status").textContent = "No file selected."; return; }
    el("clear").hidden = false;
    try {
      if (!/\.csv$/i.test(file.name)) throw new Error("Choose a .csv file, not a spreadsheet, PDF or image.");
      if (file.size > 1048576) throw new Error("File exceeds the 1 MiB limit.");
      var bytes = await file.arrayBuffer();
      if (ticket !== generation) return;
      var text;
      try { text = new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
      catch (e) { throw new Error("Cannot decode this file. Export a UTF-8 comma-separated CSV."); }
      table = csv.parse(text);
      var suggestions = csv.suggest(table.headers);
      fields.forEach(function (field) {
        var select = el(field);
        select.add(new Option("Choose a column", ""));
        table.headers.forEach(function (header, i) { select.add(new Option(header, String(i))); });
        select.value = suggestions.mapping[field] === null ? "" : String(suggestions.mapping[field]);
      });
      el("mapping").hidden = false; el("review").disabled = false;
      el("file-status").textContent = table.rows.length + (table.rows.length === 1 ? " row" : " rows") + " read locally. Review and confirm all four column mappings." +
        (suggestions.ambiguous.length ? " Multiple matching columns: " + suggestions.ambiguous.join(", ") + ". Choose explicitly." : "");
      el("symbol").focus({ preventScroll: true });
      el("mapping").scrollIntoView({ behavior: "auto", block: "start" });
    } catch (e) {
      if (ticket !== generation) return;
      table = null; error(e.message); el("file-status").textContent = "File was not imported. No totals were produced.";
    }
  }
  el("file").addEventListener("change", function () { readFile(el("file").files[0]); });
  ["dragenter", "dragover"].forEach(function (name) {
    el("drop").addEventListener(name, function (event) {
      event.preventDefault(); el("drop").classList.add("is-dragging");
    });
  });
  el("drop").addEventListener("dragleave", function (event) {
    if (!el("drop").contains(event.relatedTarget)) el("drop").classList.remove("is-dragging");
  });
  el("drop").addEventListener("drop", function (event) {
    event.preventDefault(); el("drop").classList.remove("is-dragging");
    if (event.dataTransfer.files.length !== 1) {
      clear(); error("Choose one holdings CSV at a time. No totals were produced."); return;
    }
    el("file").files = event.dataTransfer.files;
    readFile(event.dataTransfer.files[0]);
  });
  ["currency", "asof", "confirm"].concat(fields).forEach(function (id) {
    function invalidate() {
      var hadResult = !!snapshot;
      discardResult();
      if (hadResult) el("file-status").textContent = "Inputs changed. Review again to produce a new snapshot; the previous result was discarded.";
    }
    el(id).addEventListener("change", invalidate);
    if (id === "asof") el(id).addEventListener("input", invalidate);
  });
  el("form").addEventListener("submit", function (event) {
    event.preventDefault(); discardResult();
    if (!table) { error("Choose a valid holdings CSV first."); return; }
    try {
      var mapping = {};
      fields.forEach(function (field) { mapping[field] = el(field).value === "" ? null : Number(el(field).value); });
      snapshot = csv.review(table, mapping, el("currency").value, el("asof").value, el("confirm").checked);
      var cur = snapshot.currency;
      el("invested").textContent = csv.money(snapshot.invested, cur);
      el("value").textContent = csv.money(snapshot.value, cur);
      el("pnl").textContent = csv.money(snapshot.pnl, cur);
      el("pnl").className = snapshot.pnl > 0n ? "pos" : (snapshot.pnl < 0n ? "neg" : "");
      el("pnl-percent").textContent = (snapshot.pnl > 0n ? "+" : "") +
        (Number(snapshot.pnl) / Number(snapshot.invested) * 100).toFixed(2) + "% on invested cost";
      el("largest").textContent = "Largest exposure: " + snapshot.largest.symbol + " at " +
        snapshot.largest.weight.toFixed(2) + "% of imported holdings value. This is a measurement, not a buy/sell signal.";
      var count = snapshot.holdings.length, holdingCount = count + (count === 1 ? " holding" : " holdings");
      el("allocation-note").textContent = count <= 5 ? "All " + holdingCount + " by snapshot value." :
        "Largest 5 of " + holdingCount + " by snapshot value. Full list below.";
      el("allocation").setAttribute("aria-label", count <= 5 ? "All holdings by snapshot value" : "Five largest holdings by snapshot value");
      el("provenance").textContent = holdingCount + " · " + cur + " · broker snapshot date " +
        snapshot.asof + " (user supplied, not verified). All prices came from your CSV; no live quotes were fetched.";
      el("export-guidance").textContent = "Export this " + cur + " snapshot dated " + snapshot.asof +
        " only if these are the positions you intend to hand off. Symbols are trimmed and uppercased, never translated or combined.";
      snapshot.holdings.slice().sort(function (a, b) { return b.weight - a.weight; }).slice(0, 5).forEach(function (holding) {
        var item = document.createElement("div"), label = document.createElement("span");
        label.textContent = holding.symbol + " · " + holding.weight.toFixed(2) + "%";
        var meter = document.createElement("meter");
        meter.min = 0; meter.max = 100; meter.value = holding.weight;
        meter.setAttribute("aria-label", holding.symbol + " portfolio weight");
        item.append(label, meter); el("allocation").appendChild(item);
      });
      var fragment = document.createDocumentFragment();
      var choices = new Set();
      el("ticker").add(new Option("Choose a public listing", ""));
      snapshot.holdings.forEach(function (h) {
        var tickers = cur === "INR" && !/\.(NS|BO)$/.test(h.symbol) ? [h.symbol + ".NS", h.symbol + ".BO"] : [h.symbol];
        tickers.forEach(function (ticker) {
          if (/^[A-Z0-9][A-Z0-9-]*(\.(NS|BO))?$/.test(ticker) && ticker.length <= 20 &&
              (cur === "INR") === /\.(NS|BO)$/.test(ticker)) choices.add(ticker);
        });
        var row = document.createElement("tr");
        [h.symbol, h.quantity, h.average_price, h.last_price, csv.money(h.invested, cur), csv.money(h.value, cur),
          csv.money(h.pnl, cur), h.weight.toFixed(2) + "%"].forEach(function (text, i) {
          var cell = document.createElement("td");
          cell.textContent = text; cell.className = i ? "r num" : "sym"; row.appendChild(cell);
        });
        fragment.appendChild(row);
      });
      choices.forEach(function (ticker) { el("ticker").add(new Option(ticker, ticker)); });
      el("rows").appendChild(fragment);
      el("empty").hidden = true; el("results").hidden = false; el("export").disabled = false;
      updateTableHint();
      el("file-status").textContent = "All rows validated. Snapshot is ready; nothing has been uploaded or saved.";
      el("result-title").focus({ preventScroll: true });
      el("results").scrollIntoView({ behavior: "auto", block: "start" });
    } catch (e) { snapshot = null; error(e.message); }
  });
  el("ticker").onchange = function () { el("research").disabled = !el("ticker").value; };
  el("research").onclick = function () {
    if (!snapshot || !el("ticker").value) return;
    // Resolve via the page's own Lab link so a static export under a subpath stays inside its bundle.
    var lab = new URL(el("lab-link") ? el("lab-link").getAttribute("href") : "/lab", window.location.href);
    lab.hash = "research=" + encodeURIComponent(el("ticker").value);
    window.open(lab.href, "_blank", "noopener,noreferrer");
  };
  el("export").addEventListener("click", function () {
    if (!snapshot) return;
    try {
      var url = URL.createObjectURL(new Blob([csv.canonical(snapshot)], { type: "text/csv;charset=utf-8" }));
      downloads.add(url);
      var link = document.createElement("a");
      link.href = url; link.download = "holdings-" + snapshot.currency + "-" + snapshot.asof + ".csv";
      link.click();
      setTimeout(function () { URL.revokeObjectURL(url); downloads.delete(url); }, 1000);
    } catch (e) { error("Download failed. Your snapshot is still in this tab; retry or clear it. " + e.message); }
  });
  window.addEventListener("pagehide", clear);
  window.addEventListener("resize", updateTableHint);
  window.addEventListener("pageshow", function (event) { if (event.persisted) clear(); });
  clear();
  el("file-status").textContent = "No file selected. Nothing is imported or saved automatically.";
})();
