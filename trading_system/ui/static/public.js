/* Public pages (/pricing, /privacy, /terms): theme toggle and live billing actions when enabled. */
(function () {
  "use strict";
  var root = document.documentElement;
  var toggle = document.getElementById("pub-theme-toggle");
  function syncThemeLabel() {
    if (!toggle) return;
    var dark = root.getAttribute("data-theme") !== "light";
    toggle.textContent = dark ? "Light theme" : "Dark theme";
    toggle.setAttribute("aria-pressed", String(!dark));
  }
  if (toggle) {
    syncThemeLabel();
    toggle.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      root.setAttribute("data-theme", next);
      try { localStorage.setItem("ts-theme", next); } catch (e) { /* storage disabled */ }
      syncThemeLabel();
    });
  }

  var banner = document.getElementById("pricing-banner");
  if (!banner || banner.getAttribute("data-billing-enabled") !== "1" || !window.TDAccount) return;

  var acct = window.TDAccount;
  var signinLink = document.getElementById("pricing-signin-upgrade");
  var upgradeBtn = document.getElementById("pricing-upgrade-btn");
  var portalBtn = document.getElementById("pricing-portal-btn");
  var cancelBtn = document.getElementById("pricing-cancel-btn");
  var liveNote = document.getElementById("pricing-live-note");
  var statusEl = document.getElementById("pricing-action-status");

  function setStatus(text) { if (statusEl) statusEl.textContent = text || ""; }

  function renderPricing(state) {
    if (!state || !state.enabled) return;
    var billing = state.billing || {};
    var authed = !!state.authenticated;
    var isPro = authed && billing.plan === "pro";
    if (signinLink) signinLink.hidden = authed;
    if (upgradeBtn) upgradeBtn.hidden = !authed || isPro;
    if (portalBtn) portalBtn.hidden = !isPro || !billing.portal_supported;
    if (cancelBtn) {
      cancelBtn.hidden = !isPro;
      cancelBtn.disabled = !!billing.cancel_at_period_end;
      cancelBtn.textContent = billing.cancel_at_period_end ? "Cancels at period end" : "Cancel at period end";
    }
    if (liveNote && authed) {
      liveNote.textContent = isPro
        ? (billing.cancel_at_period_end ? "Your Pro plan is active and set to cancel at period end." : "Your Pro subscription is active.")
        : "You are signed in on the Free tier. Upgrade below whenever you want higher limits.";
    }
  }

  async function runAction(btn, url, redirectKey, doneText) {
    if (btn) btn.disabled = true;
    setStatus("Contacting payment provider…");
    try {
      var data = await acct.post(url, {});
      if (redirectKey && data && data[redirectKey]) {
        window.location.assign(data[redirectKey]);
        return;
      }
      setStatus(doneText || "Updated.");
      await acct.refresh();
    } catch (e) {
      setStatus(e.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  if (upgradeBtn) upgradeBtn.addEventListener("click", function () { runAction(upgradeBtn, "/api/billing/checkout", "checkout_url"); });
  if (portalBtn) portalBtn.addEventListener("click", function () { runAction(portalBtn, "/api/billing/portal", "portal_url"); });
  if (cancelBtn) cancelBtn.addEventListener("click", function () {
    if (!window.confirm("Cancel Pro at the end of the current billing period?")) return;
    runAction(cancelBtn, "/api/billing/cancel", null, "Cancellation scheduled for the end of your current period.");
  });

  acct.onChange(renderPricing);
  if (acct.ready) acct.ready.then(renderPricing);
})();
