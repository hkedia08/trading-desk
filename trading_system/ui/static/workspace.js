/* Research workspace: saved plans, reruns, comparisons, refresh schedule, inbox, preferences, export, deletion. */
(function () {
  "use strict";
  var acct = window.TDAccount;
  var current = null;      // record being viewed
  var prefs = null;

  function byId(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function status(id, text) { byId(id).textContent = text || ""; }
  function pct(value, signed) {
    if (typeof value !== "number" || !isFinite(value)) return "n/a";
    return (signed && value > 0 ? "+" : "") + value.toFixed(2) + "%";
  }
  function money(value, currency) {
    if (typeof value !== "number" || !isFinite(value)) return "n/a";
    try { return new Intl.NumberFormat(undefined, { style: "currency", currency: currency || "USD", maximumFractionDigits: 0 }).format(value); }
    catch (e) { return value.toFixed(0) + " " + (currency || ""); }
  }
  function when(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    return isNaN(d) ? iso : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }
  function signClass(value) { return typeof value === "number" ? (value >= 0 ? "ws-pos" : "ws-neg") : ""; }
  async function getJson(url) {
    var response;
    try { response = await fetch(url, { credentials: "same-origin", cache: "no-store" }); }
    catch (e) { throw new Error("Network error. Check your connection and try again."); }
    var data = null;
    try { data = await response.json(); } catch (e) { data = null; }
    if (response.status === 401) { window.location.replace("/workspace"); throw new Error("Signed out."); }
    if (!response.ok || !data || data.ok === false) throw new Error((data && data.error) || "Request failed (" + response.status + ").");
    return data;
  }
  function execution(state, entries) {
    var e = entries || {};
    if (state === "no_signals") return "No buy signals";
    if (state === "all_rejected") return "All " + e.attempted + " buys rejected (" + e.unaffordable + " unaffordable, " + e.rounded_to_zero + " rounded to zero)";
    if (state === "filled") return e.filled + " of " + e.attempted + " filled";
    return "Not recorded";
  }
  function quality(summary) {
    var q = (summary && summary.data_quality) || {}, p = (summary && summary.provenance) || {};
    var span = el("span", "ws-pill" + (q.synthetic ? " warn" : ""), q.synthetic ? "Synthetic sample" : (p.data_badge || "Market data"));
    var notes = [];
    if (q.provisional_date) notes.push("provisional price " + q.provisional_date);
    if (q.benchmark_provisional_date) notes.push("provisional benchmark price " + q.benchmark_provisional_date);
    if (q.benchmark_missing_dates) notes.push(q.benchmark_missing_dates + " benchmark gaps");
    if (notes.length) span.title = notes.join("; ");
    return span;
  }

  var strategyLabels = {};
  try { strategyLabels = JSON.parse(byId("ws-strategy-labels").textContent) || {}; } catch (e) { strategyLabels = {}; }
  function strategyLabel(id) { return strategyLabels[id] || id; }
  function planLabel(plan) { return [plan.symbol, strategyLabel(plan.strategy), plan.range].join(" · "); }

  // ------------------------------------------------------------------ records list
  function recordCard(record) {
    var card = el("article", "ws-record");
    var title = el("h3", null, record.name);
    var plan = record.plan || {}, run = record.latest_run, summary = run && run.summary, m = (summary && summary.metrics) || {};
    var meta = el("p", "ws-meta");
    // A renamed record still shows what it tests; the default name already says it, so don't repeat it.
    if (planLabel(plan) !== record.name) meta.append(el("span", null, planLabel(plan)));
    if (run && run.status === "ok") {
      var net = el("span", null, "Net "); net.appendChild(el("b", signClass(m.net_return_pct), pct(m.net_return_pct, true)));
      var dd = el("span", null, "Max DD "); dd.appendChild(el("b", "ws-neg", pct(m.max_drawdown_pct)));
      var cost = el("span", null, "Cost drag "); cost.appendChild(el("b", null, pct(m.cost_drag_pct)));
      meta.append(net, dd, cost, quality(summary));
      if (summary.execution === "no_signals" || summary.execution === "all_rejected") {
        meta.appendChild(el("span", "ws-pill" + (summary.execution === "all_rejected" ? " bad" : " warn"), execution(summary.execution, summary.entries)));
      }
    } else if (run) {
      meta.appendChild(el("span", "ws-pill bad", "Latest run failed — no outcome recorded"));
    }
    var refresh = record.refresh || {};
    var sub = el("p", "ws-meta");
    sub.append(el("span", null, record.run_count + " run" + (record.run_count === 1 ? "" : "s") + " · updated " + when(record.updated_at)));
    if (refresh.enabled) {
      sub.appendChild(el("span", "ws-pill" + (refresh.paused ? " warn" : ""),
        (refresh.every_hours === 24 ? "Daily" : "Weekly") + " refresh" + (refresh.paused ? " paused" : "")));
    }
    var actions = el("div", "ws-actions ws-wrap");
    var view = el("button", "btn btn-ghost", "View");
    view.type = "button";
    view.setAttribute("aria-label", "View " + record.name);
    view.addEventListener("click", function () { openRecord(record.id); });
    actions.appendChild(view);
    card.append(title, actions, meta, sub);
    return card;
  }
  async function loadRecords() {
    var box = byId("ws-records");
    try {
      var data = await getJson("/api/research");
      box.replaceChildren();
      if (!data.records.length) {
        var empty = el("p", "ws-empty");
        empty.append(document.createTextNode("No saved research yet. Run a backtest in the "),
          Object.assign(el("a", null, "Backtest Lab"), { href: "/lab" }),
          document.createTextNode(" and choose Save to workspace."));
        box.appendChild(empty);
      }
      data.records.forEach(function (r) { box.appendChild(recordCard(r)); });
    } catch (e) { box.replaceChildren(el("p", "ws-empty", "Saved research could not be loaded: " + e.message)); }
  }

  // ------------------------------------------------------------------ record detail
  function describePlan(plan) {
    return [plan.symbol, strategyLabel(plan.strategy), plan.range + " lookback", "capital " + plan.capital, "cost " + plan.cost_mode,
      "slippage " + plan.slippage_bps + " bps", "benchmark " + plan.benchmark, plan.offline ? "synthetic sample" : "market data"].join(" · ");
  }
  function renderRefresh(record) {
    var r = record.refresh || {};
    byId("ws-refresh-every").value = r.enabled ? String(r.every_hours) : "";
    var pause = byId("ws-refresh-pause");
    pause.hidden = !r.enabled;
    pause.textContent = r.paused ? "Resume" : "Pause";
    var text = !r.enabled ? "Off. Turn on a daily or weekly refresh to get new results in your inbox." :
      r.paused ? "Paused. No refreshes will run until you resume." :
        "Next refresh around " + when(r.next_at) + ".";
    if (r.failures) text += " " + r.failures + " consecutive failure" + (r.failures === 1 ? "" : "s") + ": " + (r.last_error || "") + " Use Rerun now to retry.";
    byId("ws-refresh-state").textContent = text;
  }
  function renderRuns(record) {
    var body = byId("ws-runs").tBodies[0];
    body.replaceChildren();
    record.runs.forEach(function (run) {
      var tr = body.insertRow(), s = run.summary, m = (s && s.metrics) || {};
      var pick = tr.insertCell(), box = document.createElement("input");
      box.type = "checkbox"; box.value = run.id; box.disabled = run.status !== "ok";
      box.setAttribute("aria-label", "Select run from " + when(run.created_at) + " for comparison");
      pick.appendChild(box);
      tr.insertCell().textContent = when(run.created_at);
      tr.insertCell().textContent = run.trigger;
      if (run.status !== "ok") {
        var cell = tr.insertCell();
        cell.colSpan = 5;
        cell.appendChild(el("span", "ws-pill bad", "Failed"));
        cell.appendChild(document.createTextNode(" " + (run.error || "No outcome recorded.")));
        return;
      }
      tr.insertCell().textContent = s.start_date + " to " + s.end_date;
      var net = tr.insertCell(); net.textContent = pct(m.net_return_pct, true); net.className = signClass(m.net_return_pct);
      tr.insertCell().textContent = pct(m.max_drawdown_pct);
      tr.insertCell().textContent = pct(m.cost_drag_pct) + " (" + money(m.cost_drag_amount, s.currency) + ")";
      tr.insertCell().appendChild(quality(s));
    });
  }
  async function openRecord(id, keepStatus) {
    try {
      var data = await getJson("/api/research/" + encodeURIComponent(id));
      current = data.record;
      byId("ws-detail").hidden = false;
      byId("ws-detail-title").textContent = current.name;
      byId("ws-detail-plan").textContent = describePlan(current.plan);
      if (!keepStatus) status("ws-detail-status", "");
      byId("ws-comparison").replaceChildren();
      renderRefresh(current);
      renderRuns(current);
      try { byId("ws-open-lab").href = (await getJson("/api/lab/plan-link?id=" + encodeURIComponent(id))).href; }
      catch (e) { byId("ws-open-lab").href = "/lab"; }
      if (!keepStatus) byId("ws-detail-title").focus();
    } catch (e) { status("ws-status", e.message); }
  }
  async function act(fn, statusId) {
    try { await fn(); } catch (e) { status(statusId, e.message); }
  }
  byId("ws-detail-close").addEventListener("click", function () {
    byId("ws-detail").hidden = true; current = null; byId("ws-research-title").focus();
  });
  byId("ws-rerun").addEventListener("click", function () {
    if (!current) return;
    var button = byId("ws-rerun");
    button.disabled = true;
    status("ws-detail-status", "Rerunning on the latest verified data…");
    acct.post("/api/research/" + current.id + "/rerun", {}).then(function (data) {
      var run = data.run;
      status("ws-detail-status", run.status === "ok" ?
        "Rerun complete: net " + pct(run.summary.metrics.net_return_pct, true) + " after costs, data to " + run.summary.end_date + "." :
        "Rerun failed: " + run.error + " No outcome was recorded.");
      return Promise.all([openRecord(current.id, true), loadRecords()]);
    }).catch(function (e) { status("ws-detail-status", e.message); })
      .finally(function () { button.disabled = false; });
  });
  byId("ws-rename").addEventListener("click", function () {
    if (!current) return;
    var name = window.prompt("New name", current.name);
    if (name === null) return;
    act(async function () {
      await acct.post("/api/research/" + current.id + "/rename", { name: name });
      await Promise.all([openRecord(current.id, true), loadRecords()]);
      status("ws-detail-status", "Renamed.");
    }, "ws-detail-status");
  });
  byId("ws-delete").addEventListener("click", function () {
    if (!current || !window.confirm("Delete \"" + current.name + "\" and its run history? This cannot be undone.")) return;
    act(async function () {
      await acct.post("/api/research/" + current.id + "/delete", { confirm: true });
      byId("ws-detail").hidden = true; current = null;
      await loadRecords();
      status("ws-status", "Research record deleted.");
      byId("ws-research-title").focus();
    }, "ws-detail-status");
  });
  function saveSchedule(everyHours, paused) {
    act(async function () {
      var data = await acct.post("/api/research/" + current.id + "/schedule", { every_hours: everyHours, paused: paused });
      current.refresh = data.record.refresh;
      renderRefresh(current);
      await loadRecords();
      status("ws-detail-status", everyHours === null ? "Automatic refresh off." : paused ? "Refresh paused." : "Refresh schedule saved.");
    }, "ws-detail-status");
  }
  byId("ws-refresh-every").addEventListener("change", function () {
    if (!current) return;
    var value = byId("ws-refresh-every").value;
    saveSchedule(value ? Number(value) : null, false);
  });
  byId("ws-refresh-pause").addEventListener("click", function () {
    if (!current || !current.refresh.enabled) return;
    saveSchedule(current.refresh.every_hours, !current.refresh.paused);
  });
  byId("ws-compare").addEventListener("click", function () {
    var ids = Array.from(byId("ws-runs").querySelectorAll("input:checked")).map(function (b) { return b.value; });
    var box = byId("ws-comparison");
    if (ids.length < 2) { box.replaceChildren(el("p", "ws-comparison-note no", "Select at least two successful runs.")); return; }
    act(async function () {
      var data = await getJson("/api/research/compare?runs=" + ids.map(encodeURIComponent).join(","));
      var note = el("p", "ws-comparison-note " + (data.comparable ? "ok" : "no"), data.note);
      if (data.reasons.length) note.appendChild(el("span", null, " Why: " + data.reasons.join("; ") + "."));
      var ranks = {};
      (data.ranking || []).forEach(function (r) { ranks[r.run_id] = r; });
      var order = data.ranking ? data.ranking.map(function (r) { return r.run_id; }) : data.rows.map(function (r) { return r.run_id; });
      var table = el("table", "tbl ws-table"), head = table.createTHead().insertRow();
      ((data.ranking ? ["Rank"] : []).concat(["Run", "Period", "Net after costs", "Max drawdown", "Cost drag", "Sharpe", "Trades", "Buys", "Risk", "Data"]))
        .forEach(function (h) { var th = el("th", null, h); th.scope = "col"; head.appendChild(th); });
      var body = table.createTBody();
      order.forEach(function (id) {
        var row = data.rows.find(function (r) { return r.run_id === id; }), tr = body.insertRow();
        if (data.ranking) tr.insertCell().textContent = ranks[id].rank + (ranks[id].tied ? " (tie)" : "");
        tr.insertCell().textContent = when(row.created_at) + " · " + row.trigger;
        tr.insertCell().textContent = row.period;
        tr.insertCell().textContent = pct(row.net_return_pct, true);
        tr.insertCell().textContent = pct(row.max_drawdown_pct);
        tr.insertCell().textContent = pct(row.cost_drag_pct) + " (" + money(row.cost_drag_amount, row.currency) + ")";
        tr.insertCell().textContent = typeof row.sharpe === "number" ? row.sharpe.toFixed(2) : "n/a";
        tr.insertCell().textContent = String(row.trade_count);
        tr.insertCell().textContent = execution(row.execution, row.entries);
        var risk = row.risk || {};
        tr.insertCell().textContent = "stop " + pct(risk.stop_loss_pct) + " · take " + pct(risk.take_profit_pct) + " · size " + pct(risk.position_size_pct);
        tr.insertCell().textContent = (row.data_quality && row.data_quality.synthetic ? "Synthetic sample" : row.data_source) || "";
      });
      var wrap = el("div", "tbl-wrap");
      wrap.setAttribute("role", "region"); wrap.setAttribute("aria-label", "Run comparison"); wrap.tabIndex = 0;
      wrap.appendChild(table);
      box.replaceChildren(note, wrap);
    }, "ws-detail-status");
  });

  // ------------------------------------------------------------------ inbox
  async function loadInbox() {
    var list = byId("ws-inbox");
    try {
      var data = await getJson("/api/inbox");
      list.replaceChildren();
      var unread = data.items.filter(function (i) { return !i.read; }).length;
      byId("ws-unread").textContent = unread ? String(unread) : "";
      byId("ws-unread").setAttribute("aria-label", unread + " unread");
      byId("ws-inbox-read").hidden = !unread;
      if (!data.items.length) {
        list.appendChild(el("li", null, "No results yet. Turn on a daily or weekly refresh for a saved plan and new outcomes or failures will appear here."));
      }
      data.items.forEach(function (item) {
        var li = el("li", (item.read ? "" : "unread ") + "kind-" + item.kind);
        li.append(el("h3", null, item.title), el("p", null, item.body), el("time", null, when(item.created_at)));
        if (item.research_id) {
          var open = el("button", "btn btn-ghost", "Open");
          open.type = "button";
          open.setAttribute("aria-label", "Open " + item.title);
          open.addEventListener("click", function () {
            acct.post("/api/inbox/read", { id: item.id }).catch(function () { /* still open */ }).then(loadInbox);
            openRecord(item.research_id);
          });
          li.appendChild(open);
        }
        list.appendChild(li);
      });
    } catch (e) { list.replaceChildren(el("li", null, "Inbox could not be loaded: " + e.message)); }
  }
  byId("ws-inbox-read").addEventListener("click", function () {
    act(async function () { await acct.post("/api/inbox/read", { id: null }); await loadInbox(); }, "ws-status");
  });

  // ------------------------------------------------------------------ preferences, onboarding, data rights, feedback
  function applyPrefs(p) {
    prefs = p;
    byId("ws-pref-market").value = p.default_market;
    byId("ws-pref-range").value = p.default_range;
    byId("ws-pref-metrics").checked = !!p.metrics_opt_in;
    if (byId("ws-pref-email")) byId("ws-pref-email").value = p.notification_email || "";
    if (byId("ws-pref-digest")) byId("ws-pref-digest").checked = !!p.email_digest_enabled;
    byId("ws-onboarding").hidden = !!p.onboarded;
  }
  function renderBilling(state) {
    var b = (state && state.billing) || {};
    var e = (state && state.email) || {};
    var limits = b.limits || {};
    var isPro = b.enabled && b.plan === "pro";
    var badge = byId("ws-billing-plan");
    if (badge) {
      badge.textContent = isPro ? "Pro" : "Free";
      badge.className = "ws-pill" + (isPro ? "" : "");
    }
    var summary = byId("ws-billing-summary");
    if (summary) {
      if (!b.enabled) {
        summary.textContent = "Pro billing coming soon — Free tier is active.";
      } else if (isPro) {
        var period = b.current_period_end ? " Current period ends " + when(b.current_period_end) + "." : "";
        var cancelNote = b.cancel_at_period_end ? " Set to cancel at period end." : "";
        summary.textContent = "Pro active (" + b.status + " via " + b.provider + ")." + period + cancelNote;
      } else {
        summary.textContent = "Free plan active. Upgrade to Pro for higher limits and scheduled refresh email digests.";
      }
    }
    var lim = byId("ws-billing-limits");
    if (lim && limits.max_records) {
      lim.textContent = "Active limits: " + limits.max_records + " saved plans · " + limits.max_schedules +
        " active scheduled refresh" + (limits.max_schedules === 1 ? "" : "es") + " · " + limits.runs_per_hour +
        " simulations/hr" + (limits.email_digest ? " · refresh email digests" : "") + ".";
    }
    var up = byId("ws-billing-upgrade"), portal = byId("ws-billing-portal"), cancel = byId("ws-billing-cancel");
    if (up) up.hidden = !b.enabled || isPro;
    if (portal) portal.hidden = !b.enabled || !isPro || !b.portal_supported;
    if (cancel) {
      cancel.hidden = !b.enabled || !isPro;
      cancel.disabled = !!b.cancel_at_period_end;
      cancel.textContent = b.cancel_at_period_end ? "Cancels at period end" : "Cancel at period end";
    }
    var testBtn = byId("ws-email-test"), testStatus = byId("ws-email-test-status");
    if (testBtn) {
      var canEmail = !!e.enabled && (!b.enabled || !!limits.email_digest);
      testBtn.disabled = !canEmail;
      if (testStatus && !testStatus.textContent) {
        if (!e.enabled) testStatus.textContent = "Outbound email delivery is not configured on this server yet.";
        else if (b.enabled && !limits.email_digest) testStatus.textContent = "Scheduled refresh email digests are included with Pro.";
      }
    }
  }
  byId("ws-onboarding-form").addEventListener("submit", function (event) {
    event.preventDefault();
    act(async function () {
      var data = await acct.post("/api/account/preferences", {
        onboarded: true, default_market: byId("ws-ob-market").value, default_range: byId("ws-ob-range").value,
        metrics_opt_in: byId("ws-ob-metrics").checked });
      applyPrefs(data.preferences);
      status("ws-status", "Setup complete. Run a backtest in the Lab and choose Save to workspace.");
      byId("ws-research-title").focus();
    }, "ws-status");
  });
  byId("ws-prefs-form").addEventListener("submit", function (event) {
    event.preventDefault();
    act(async function () {
      var payload = {
        default_market: byId("ws-pref-market").value, default_range: byId("ws-pref-range").value,
        metrics_opt_in: byId("ws-pref-metrics").checked,
        notification_email: byId("ws-pref-email") ? byId("ws-pref-email").value.trim() : "",
        email_digest_enabled: byId("ws-pref-digest") ? byId("ws-pref-digest").checked : false };
      var data = await acct.post("/api/account/preferences", payload);
      applyPrefs(data.preferences);
      status("ws-prefs-status", "Preferences saved.");
    }, "ws-prefs-status");
  });
  if (byId("ws-email-test")) {
    byId("ws-email-test").addEventListener("click", function () {
      var btn = byId("ws-email-test");
      btn.disabled = true;
      status("ws-email-test-status", "Sending test email…");
      acct.post("/api/email/test", {}).then(function (data) {
        status("ws-email-test-status", "Test email sent to " + data.sent_to + ".");
      }).catch(function (e) { status("ws-email-test-status", e.message); })
        .finally(function () { btn.disabled = false; });
    });
  }
  function billingAction(btn, url, redirectKey, doneText) {
    if (btn) btn.disabled = true;
    status("ws-billing-status", "Contacting payment provider…");
    acct.post(url, {}).then(function (data) {
      if (redirectKey && data && data[redirectKey]) { window.location.assign(data[redirectKey]); return; }
      status("ws-billing-status", doneText || "Updated.");
      return acct.refresh().then(renderBilling);
    }).catch(function (e) { status("ws-billing-status", e.message); })
      .finally(function () { if (btn) btn.disabled = false; });
  }
  if (byId("ws-billing-upgrade")) byId("ws-billing-upgrade").addEventListener("click", function () {
    billingAction(byId("ws-billing-upgrade"), "/api/billing/checkout", "checkout_url");
  });
  if (byId("ws-billing-portal")) byId("ws-billing-portal").addEventListener("click", function () {
    billingAction(byId("ws-billing-portal"), "/api/billing/portal", "portal_url");
  });
  if (byId("ws-billing-cancel")) byId("ws-billing-cancel").addEventListener("click", function () {
    if (!window.confirm("Cancel Pro at the end of the current billing period?")) return;
    billingAction(byId("ws-billing-cancel"), "/api/billing/cancel", null, "Cancellation scheduled for the end of your current period.");
  });
  byId("ws-delete-all").addEventListener("click", function () {
    var typed = byId("ws-delete-confirm").value;
    if (typed !== "DELETE") { status("ws-delete-status", "Type DELETE exactly to confirm. Nothing was deleted."); return; }
    act(async function () {
      await acct.post("/api/account/delete", { confirm: "DELETE" });
      byId("ws-app").replaceChildren();
      window.location.replace("/workspace");
    }, "ws-delete-status");
  });
  byId("ws-feedback-form").addEventListener("submit", function (event) {
    event.preventDefault();
    var message = byId("ws-feedback-message").value.trim();
    if (!message) { status("ws-feedback-status", "Write a message first."); return; }
    act(async function () {
      await acct.post("/api/feedback", { category: byId("ws-feedback-category").value, message: message });
      byId("ws-feedback-message").value = "";
      status("ws-feedback-status", "Thanks — feedback sent.");
    }, "ws-feedback-status");
  });

  // ------------------------------------------------------------------ boot
  async function boot(state) {
    if (!state.enabled) { status("ws-status", "Accounts are not enabled on this deployment."); return; }
    if (!state.authenticated) {
      byId("ws-app").hidden = true;
      byId("ws-signed-out").hidden = false;
      status("ws-status", state.error ? "Your account could not be reached. Try again shortly." : "");
      return;
    }
    byId("ws-signed-out").hidden = true;
    byId("ws-app").hidden = false;
    status("ws-status", "");
    applyPrefs(state.preferences);
    renderBilling(state);
    await Promise.all([loadRecords(), loadInbox()]);
    if (!state.preferences.onboarded) byId("ws-onboarding-title").focus();
  }
  acct.ready.then(boot);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && acct.state().authenticated) loadInbox();
  });
})();
