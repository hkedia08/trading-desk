/* Optional account controls. Loaded only when the deployment enables accounts.
   Sends only explicit account actions, never holdings. (Lab simulations go to /api/lab/run whether or not an
   account exists; they reach the account only when the customer chooses Save to workspace.) */
(function () {
  "use strict";
  var RETURN = ["/", "/lab", "/workspace", "/paper", "/research", "/pricing"];
  var state = { enabled: false, authenticated: false };
  var listeners = [];

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) { node.setAttribute(key, attrs[key]); });
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function loginHref() {
    var path = window.location.pathname;
    return "/auth/login?next=" + encodeURIComponent(RETURN.indexOf(path) >= 0 ? path : "/workspace");
  }
  async function readError(response) {
    try { var data = await response.json(); return data.error || "Request failed (" + response.status + ")."; }
    catch (e) { return "Request failed (" + response.status + ")."; }
  }
  async function post(url, body) {
    var response;
    try {
      response = await fetch(url, {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": state.csrf || "" },
        body: JSON.stringify(body || {})
      });
    } catch (e) { throw new Error("Network error. Check your connection and try again."); }
    if (response.status === 401) { state = { enabled: true, authenticated: false }; render(); }
    var data = null;
    try { data = await response.clone().json(); } catch (e) { data = null; }
    if (!response.ok && !(data && data.run)) throw new Error(await readError(response));
    return data;
  }
  async function refresh() {
    try {
      var response = await fetch("/api/account", { credentials: "same-origin", cache: "no-store" });
      state = response.ok ? await response.json() : { enabled: true, authenticated: false, error: true };
    } catch (e) {
      state = { enabled: true, authenticated: false, error: true };
    }
    render();
    listeners.forEach(function (fn) { fn(state); });
    return state;
  }
  // Private views are hidden at once, but "signed out" is only shown once the server confirms the session is gone.
  async function confirmLogout(csrf) {
    try {
      var response = await fetch("/auth/logout", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf || "" }, body: "{}"
      });
      if (response.ok) return true;
      var check = await fetch("/api/account", { credentials: "same-origin", cache: "no-store" });
      var data = check.ok ? await check.json() : null;
      if (data && data.authenticated === false) return true;
      // A stale page token: retry once with the session's current token.
      if (data && data.csrf && data.csrf !== csrf) return confirmLogout(data.csrf);
      return false;
    } catch (e) {
      return false;
    }
  }
  async function signOut() {
    var csrf = state.csrf;
    document.querySelectorAll("[data-private]").forEach(function (node) { node.replaceChildren(); node.hidden = true; });
    state = { enabled: true, authenticated: false, signingOut: true, csrf: csrf };
    render();
    listeners.forEach(function (fn) { fn(state); });
    if (!(await confirmLogout(csrf))) {
      state = { enabled: true, authenticated: false, signoutFailed: true, csrf: csrf };
      var page = document.getElementById("ws-status");
      if (page) page.textContent = "Sign-out was not confirmed, so you may still be signed in on this device. " +
        "Private data is hidden. Check your connection and choose Retry sign out.";
      render();
      listeners.forEach(function (fn) { fn(state); });
      var retry = document.getElementById("account-signout");
      if (retry) retry.focus();
      return;
    }
    state = { enabled: true, authenticated: false };
    if (window.location.pathname === "/workspace") { window.location.replace("/workspace"); return; }
    render();
    listeners.forEach(function (fn) { fn(state); });
  }
  function render() {
    var slot = document.getElementById("account-slot");
    if (!slot) return;
    slot.replaceChildren();
    if (!state.enabled) return;
    if (state.signingOut || state.signoutFailed) {
      if (state.signoutFailed) {
        slot.appendChild(el("span", { class: "account-name account-warn", role: "alert",
          title: "The server did not confirm sign-out. You may still be signed in." }, "Sign-out not confirmed"));
      }
      var again = el("button", { type: "button", class: "btn btn-ghost", id: "account-signout" },
        state.signingOut ? "Signing out…" : "Retry sign out");
      if (state.signingOut) again.disabled = true;
      again.addEventListener("click", signOut);
      slot.appendChild(again);
      return;
    }
    if (!state.authenticated) {
      if (state.error) slot.appendChild(el("span", { class: "account-name" }, "Account unavailable"));
      slot.appendChild(el("a", { class: "btn", href: loginHref() }, "Sign in"));
      return;
    }
    if (state.display_name) slot.appendChild(el("span", { class: "account-name", title: state.display_name }, state.display_name));
    if (window.location.pathname !== "/workspace") {
      var link = el("a", { class: "btn btn-ghost", href: "/workspace" }, "Workspace");
      if (state.unread) {
        link.appendChild(el("span", { class: "account-badge", "aria-label": state.unread + " unread results" }, String(state.unread)));
      }
      slot.appendChild(link);
    }
    var out = el("button", { type: "button", class: "btn btn-ghost", id: "account-signout" }, "Sign out");
    out.addEventListener("click", signOut);
    slot.appendChild(out);
  }

  // Backtest Lab: save the latest completed plan to the workspace (the server reruns it on verified data).
  function labSave() {
    var anchor = document.getElementById("lab-save-next");
    if (!anchor) return;
    var box = el("div", { class: "lab-account", id: "lab-account", hidden: "" });
    var button = el("button", { type: "button", class: "btn", id: "lab-account-save", disabled: "" }, "Save to workspace");
    var status = el("p", { class: "small", id: "lab-account-status", role: "status", "aria-live": "polite" });
    var signin = el("a", { class: "btn btn-ghost", id: "lab-account-signin", href: "/auth/login?next=/lab" }, "Sign in to save to a workspace");
    box.append(button, signin, status);
    anchor.insertAdjacentElement("afterend", box);
    var latest = null;
    function update() {
      box.hidden = !state.enabled || !latest || state.signingOut || state.signoutFailed;
      button.hidden = !state.authenticated;
      signin.hidden = state.authenticated;
      button.disabled = !latest;
    }
    document.addEventListener("lab:result", function (event) { latest = event.detail; status.textContent = ""; update(); });
    listeners.push(update);
    button.addEventListener("click", async function () {
      if (!latest) return;
      var plan = Object.assign({}, latest.params, { offline: !!latest.offline });
      var name = [latest.symbol, latest.strategy, plan.range].filter(Boolean).join(" · ");
      button.disabled = true;
      status.textContent = "Saving… the server reruns this plan on verified data first.";
      try {
        await post("/api/research", { name: name, plan: plan });
        status.replaceChildren(document.createTextNode("Saved to your workspace with its data provenance. "),
          el("a", { href: "/workspace" }, "Open workspace"));
      } catch (e) {
        status.textContent = e.message;
      } finally {
        button.disabled = !latest;
      }
    });
    update();
  }

  window.TDAccount = { refresh: refresh, post: post, signOut: signOut,
    state: function () { return state; }, onChange: function (fn) { listeners.push(fn); } };
  if (document.body && document.body.getAttribute("data-page") === "lab") labSave();
  window.addEventListener("pageshow", function (event) { if (event.persisted) refresh(); });
  window.TDAccount.ready = refresh();
})();
