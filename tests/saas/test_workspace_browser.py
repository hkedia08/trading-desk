"""Browser workflows for opt-in accounts against real loopback servers (generated test users only).

The app and the development OIDC provider each run under uvicorn on 127.0.0.1 and are reached as
``desk.localhost`` / ``idp.localhost`` (RFC 6761 loopback names with separate cookie scopes), exactly like the
documented local setup. Covers sign-in, onboarding, saving a verified plan from the Lab, rerun, comparison,
refresh controls, feedback, logout clearing private views, a second isolated customer on mobile and deletion.
"""

from __future__ import annotations

import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from trading_system.saas import research

from .conftest import OFFLINE_PLAN, Desk, devidp, make_desk

playwright = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")
expect = playwright.expect


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _serve(app: Any, port: int) -> tuple[Any, threading.Thread]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    return server, thread


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:
    app_port, idp_port = _free_port(), _free_port()
    desk = make_desk(tmp_path, monkeypatch, origin=f"http://desk.localhost:{app_port}",
                     issuer=f"http://idp.localhost:{idp_port}")
    running = [_serve(desk.app, app_port), _serve(devidp.build_app(desk.provider), idp_port)]
    yield desk
    for server, thread in running:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def browser() -> Iterator[Any]:
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        yield browser
        browser.close()


def sign_in(page: Any, desk: Desk, user: str) -> None:
    page.goto(f"{desk.origin}/workspace")
    expect(page.locator("#ws-signed-out")).to_be_visible()
    page.locator("#ws-signin").click()
    page.get_by_role("button", name=f"Continue as {user}").click()
    page.wait_for_url(f"{desk.origin}/workspace")
    expect(page.locator("#ws-app")).to_be_visible()


def test_customer_saves_reruns_compares_and_signs_out(browser: Any, live: Desk) -> None:
    context = browser.new_context(viewport={"width": 1366, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    sent: list[Any] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: sent.append(request))

    sign_in(page, live, "Alice Example")
    cookie = next(c for c in context.cookies() if c["name"] == "__Host-td_session")
    assert cookie["httpOnly"] and cookie["secure"] and cookie["sameSite"] == "Lax"
    assert cookie["domain"] == "desk.localhost"
    expect(page.locator("#ws-onboarding-title")).to_be_focused()
    expect(page.locator("#account-slot")).to_contain_text("Alice Example")
    page.locator("#ws-ob-market").select_option("IN")
    page.locator("#ws-ob-metrics").check()
    page.get_by_role("button", name="Finish setup").click()
    expect(page.locator("#ws-onboarding")).to_be_hidden()
    expect(page.locator("#ws-records")).to_contain_text("No saved research yet")
    expect(page.locator("#ws-inbox")).to_contain_text("No results yet")

    # Lab: run an explicitly selected synthetic sample, then save it to the workspace.
    page.goto(f"{live.origin}/lab")
    expect(page.locator("#lab-account")).to_be_hidden()  # nothing to save before a completed run
    page.locator("#lab-offline").check()
    page.locator("#lab-submit-btn").click()
    expect(page.locator("#lab-account-save")).to_be_visible(timeout=30_000)
    page.locator("#lab-account-save").click()
    expect(page.locator("#lab-account-status")).to_contain_text("Saved to your workspace", timeout=30_000)

    page.locator("#lab-account-status a").click()
    page.wait_for_url(f"{live.origin}/workspace")
    card = page.locator(".ws-record").first
    expect(card).to_contain_text("RELIANCE.NS")
    expect(card).to_contain_text("Synthetic sample")
    # The default name already describes the plan: shown once, with the display label rather than the raw id.
    assert card.inner_text().count("MTF SMA + EMA") == 1 and "mtf_regime_momentum" not in card.inner_text()
    card.get_by_role("button").click()
    expect(page.locator("#ws-detail-title")).to_be_focused()
    expect(page.locator("#ws-detail-plan")).to_contain_text("MTF SMA + EMA")
    expect(page.locator("#ws-open-lab")).to_have_attribute("href", re.compile("symbol=RELIANCE.NS"))

    page.locator("#ws-rerun").click()
    expect(page.locator("#ws-detail-status")).to_contain_text("Rerun complete", timeout=30_000)
    expect(page.locator("#ws-runs tbody tr")).to_have_count(2)
    for box in page.locator("#ws-runs tbody input[type=checkbox]").all():
        box.check()
    page.locator("#ws-compare").click()
    expect(page.locator("#ws-comparison")).to_contain_text("Like-for-like")
    expect(page.locator("#ws-comparison th").first).to_have_text("Rank")

    page.locator("#ws-refresh-every").select_option("168")
    expect(page.locator("#ws-refresh-state")).to_contain_text("Next refresh")
    page.locator("#ws-refresh-pause").click()
    expect(page.locator("#ws-refresh-state")).to_contain_text("Paused")

    page.locator("#ws-feedback-message").fill("Weekly digest please")
    page.get_by_role("button", name="Send feedback").click()
    expect(page.locator("#ws-feedback-status")).to_contain_text("Thanks")

    # Every app write carried the exact Origin and CSRF header; nothing carried holdings.
    posts = [r for r in sent if r.method == "POST" and urlsplit(r.url).hostname == "desk.localhost"]
    headers = [r.all_headers() for r in posts]
    assert posts and all(h.get("x-csrf-token") and h.get("origin") == live.origin for h in headers)
    assert not any("holding" in (r.post_data or "").lower() for r in posts)

    # Sign out clears the private view and the server session; Back does not restore private data.
    page.locator("#account-signout").click()
    expect(page.locator("#ws-signed-out")).to_be_visible()
    expect(page.locator("#ws-app")).to_be_hidden()
    assert page.locator(".ws-record").count() == 0
    page.go_back()
    page.wait_for_load_state("networkidle")
    assert page.locator(".ws-record").count() == 0
    assert page.evaluate("fetch('/api/account').then(r => r.json())")["authenticated"] is False
    assert not any(c["name"] == "__Host-td_session" for c in context.cookies())
    assert not errors
    context.close()


def test_second_customer_isolated_mobile_layout_and_deletion(browser: Any, live: Desk) -> None:
    store = live.app.state.saas.store
    alice = store.upsert_account(live.issuer, "dev|alice")
    plan = research.parse_plan(OFFLINE_PLAN)[1]
    result, error = research.execute(plan)
    assert error is None and result is not None
    record = store.create_record(alice, "Alice private plan", plan)
    store.add_run(alice, record, trigger="save", summary=research.summarize(result), result=result, error=None)

    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page = context.new_page()
    sign_in(page, live, "Bob Example")
    expect(page.locator("#ws-records")).to_contain_text("No saved research yet")
    assert "Alice private plan" not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for target in page.locator("#ws-app .btn:visible, #account-slot .btn:visible").all():
        box = target.bounding_box()
        assert box["height"] >= 36 and box["x"] >= 0 and box["x"] + box["width"] <= 390
    # Stacked cards from adjacent grids keep the same gap as the rest of the page instead of touching.
    inbox = page.locator("section[aria-labelledby=ws-inbox-title]").bounding_box()
    settings = page.locator("section[aria-labelledby=ws-settings-title]").bounding_box()
    assert settings["y"] - (inbox["y"] + inbox["height"]) >= 16

    page.get_by_text("Delete all Trading Desk data").click()
    page.locator("#ws-delete-confirm").fill("delete")
    page.locator("#ws-delete-all").click()
    expect(page.locator("#ws-delete-status")).to_contain_text("Nothing was deleted")
    page.locator("#ws-delete-confirm").fill("DELETE")
    page.locator("#ws-delete-all").click()
    expect(page.locator("#ws-signed-out")).to_be_visible()
    context.close()
    assert [r["name"] for r in store.list_records(alice)] == ["Alice private plan"]

def test_lab_starts_new_plans_from_preferences_without_running(browser: Any, live: Desk) -> None:
    store = live.app.state.saas.store
    bob = store.upsert_account(live.issuer, "dev|bob")
    store.set_preferences(bob, {"onboarded": True, "default_market": "US", "default_range": "5y"})
    context = browser.new_context(viewport={"width": 1366, "height": 900})
    page = context.new_page()
    runs: list[str] = []
    page.on("request", lambda r: runs.append(r.url) if "/api/lab/run" in r.url else None)
    sign_in(page, live, "Bob Example")

    # A fresh Lab plan starts from the usual market and lookback, and nothing is simulated.
    page.goto(f"{live.origin}/lab")
    expect(page.locator("#lab-pref-note")).to_contain_text("United States (SPY), 5y lookback")
    expect(page.locator("#lab-pref-note")).to_contain_text("Nothing has run yet")
    assert page.locator("#lab-symbol").input_value() == "SPY"
    assert page.locator("#lab-range").input_value() == "5y"
    assert page.locator("#lab-cost-mode").input_value() == "us_zero"
    page.wait_for_load_state("networkidle")
    assert runs == [] and page.locator("#lab-results").is_hidden()

    # A shared or saved plan link keeps its own settings.
    page.goto(f"{live.origin}/lab?symbol=RELIANCE.NS&range=1y&offline=1")
    expect(page.locator("#lab-account-save")).to_be_visible(timeout=30_000)
    assert page.locator("#lab-range").input_value() == "1y"
    assert page.locator("#lab-symbol").input_value() == "RELIANCE.NS"
    assert page.locator("#lab-pref-note").count() == 0

    # A manual choice made before the preferences arrive is never overwritten.
    held: list[Any] = []
    page.route("**/api/account", lambda route: held.append(route))
    page.goto(f"{live.origin}/lab")
    page.wait_for_function("document.readyState === 'complete'")
    page.locator("#lab-range").select_option("1y")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    held[0].fulfill(response=held[0].fetch())
    page.unroute("**/api/account")
    expect(page.locator("#account-slot")).to_contain_text("Bob Example")
    assert page.locator("#lab-range").input_value() == "1y"
    assert page.locator("#lab-symbol").input_value() == "RELIANCE.NS"
    assert page.locator("#lab-pref-note").count() == 0
    context.close()


def test_unconfirmed_sign_out_is_reported_and_can_be_retried(browser: Any, live: Desk) -> None:
    context = browser.new_context(viewport={"width": 1366, "height": 900})
    page = context.new_page()
    sign_in(page, live, "Alice Example")
    page.goto(f"{live.origin}/lab")
    expect(page.locator("#account-signout")).to_be_visible()
    slot = page.locator("#account-slot")

    # Server error, then no connection: the session remains, so the page must not claim to be signed out.
    for failure in ("500", "offline"):
        page.route("**/auth/logout", (lambda route: route.fulfill(status=500, body="{}")) if failure == "500"
                   else (lambda route: route.abort("internetdisconnected")))
        page.locator("#account-signout").click()
        expect(slot).to_contain_text("Sign-out not confirmed")
        expect(page.locator("#account-signout")).to_have_text("Retry sign out")
        expect(page.locator("#account-signout")).to_be_focused()
        assert slot.get_by_role("link", name="Sign in").count() == 0
        expect(page.locator("#lab-account")).to_be_hidden()
        assert page.evaluate("fetch('/api/account').then(r => r.json())")["authenticated"] is True
        page.unroute("**/auth/logout")

    page.locator("#account-signout").click()
    expect(slot.get_by_role("link", name="Sign in")).to_be_visible()
    expect(slot).not_to_contain_text("not confirmed")
    assert page.evaluate("fetch('/api/account').then(r => r.json())")["authenticated"] is False

    # On the workspace, a failed sign-out hides private data and says so (the provider session signs in silently).
    page.goto(f"{live.origin}/workspace")
    page.locator("#ws-signin").click()
    page.wait_for_url(f"{live.origin}/workspace")
    expect(page.locator("#ws-app")).to_be_visible()
    page.route("**/auth/logout", lambda route: route.abort("internetdisconnected"))
    page.locator("#account-signout").click()
    expect(page.locator("#ws-status")).to_contain_text("not confirmed")
    expect(page.locator("#ws-app")).to_be_hidden()
    page.unroute("**/auth/logout")
    page.locator("#account-signout").click()
    expect(page.locator("#ws-signed-out")).to_be_visible()
    context.close()


def test_public_pricing_privacy_terms_themes_and_viewports(browser: Any, live: Desk) -> None:
    for viewport in ({"width": 390, "height": 844}, {"width": 1366, "height": 900}):
        context = browser.new_context(viewport=viewport)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err, bag=errors: bag.append(str(err)))
        for path in ("/pricing", "/privacy", "/terms"):
            page.goto(f"{live.origin}{path}")
            for theme in ("dark", "light"):
                page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), (path, viewport, theme)
            if path == "/pricing":
                expect(page.locator("#pricing-coming-soon")).to_be_visible()
        assert not errors
        context.close()

