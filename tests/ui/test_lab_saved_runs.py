"""Real Chromium coverage; optional locally: pip install playwright && playwright install chromium."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from trading_system.ui import backtest_lab as lab

playwright = pytest.importorskip("playwright.sync_api")

KEY = "trading-desk.lab.runs.v1"


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    return {
        str(path.relative_to(root)): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in root.rglob("*") if path.is_file()
    }


def assert_no_page_overflow(page: Any) -> None:
    overflow = page.evaluate("""() => Array.from(document.querySelectorAll('body *'))
        .filter(el => el.getBoundingClientRect().right > innerWidth + 1 &&
            !el.closest('.tabs, .lab-quickpicks, .tbl-wrap, .pre'))
        .map(el => [el.tagName, el.id, el.className, el.getBoundingClientRect().width]).slice(0, 15)""")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), overflow


@pytest.fixture
def page(client: Any):
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def serve(route: Any) -> None:
            request = route.request
            assert request.method == "GET"
            url = urlsplit(request.url)
            response = client.get(url.path + ("?" + url.query if url.query else ""))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("http://127.0.0.1/**", serve)
        page.goto("http://127.0.0.1/lab")
        yield page
        browser.close()
        assert not errors


def run_and_save(page: Any, strategy: str) -> dict[str, Any]:
    page.locator("#lab-offline").check()
    page.locator("#lab-strategy").select_option(strategy)
    page.locator("#lab-submit-btn").click()
    playwright.expect(page.locator("#lab-save-btn")).to_be_enabled()
    page.locator("#lab-save-btn").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("Full result saved")
    return page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs[0]")


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_populated_comparisons_and_selected_names_fit_without_sideways_scroll(page: Any, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 844 if width < 600 else 900})
    page.emulate_media(reduced_motion="reduce")
    first = run_and_save(page, "mtf_regime_momentum")
    second = run_and_save(page, "dual_ema")
    for run in (first, second):
        run["result"]["strategy"]["name"] += " / extended generated label for multi-timeframe strategy comparison"
        run["result"]["metrics"]["final_equity_net"] = 123456789012345.67
    second["result"]["data_fingerprint"] = "x" * 64
    second["result"]["currency"] = "USD"
    page.evaluate(
        "([key, runs]) => localStorage.setItem(key, JSON.stringify({version: 1, runs}))",
        [KEY, [first, second]],
    )
    page.reload()
    page.locator("#lab-compare-a").select_option(first["id"])
    page.locator("#lab-compare-b").select_option(second["id"])
    playwright.expect(page.locator("#lab-compare-a option:checked")).to_have_text("Saved run 1")
    playwright.expect(page.locator("#lab-compare-b option:checked")).to_have_text("Saved run 2")
    for key, run in (("a", first), ("b", second)):
        description = page.locator(f"#lab-compare-{key}-description")
        playwright.expect(description).to_contain_text(run["result"]["strategy"]["name"])
        assert page.locator(f"#lab-compare-{key}").get_attribute("aria-describedby") == description.get_attribute("id")
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("Not like-for-like")
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("Currency amounts must not be subtracted")
    playwright.expect(page.locator("#lab-comparison table")).to_have_count(2)
    for table in page.locator("#lab-comparison table").all():
        assert table.get_attribute("role") == "table"
        for row in table.locator("tbody tr").all():
            playwright.expect(row.locator("th[scope=row]")).to_have_count(1)
            playwright.expect(row.locator("td")).to_have_count(2)
            if width < 600:
                playwright.expect(row.locator(".comparison-value-label").nth(0)).to_contain_text("Run A")
                playwright.expect(row.locator(".comparison-value-label").nth(1)).to_contain_text("Run B")
        assert table.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert page.locator("#lab-comparison").evaluate("""root => {
        return Array.from(root.querySelectorAll('tbody th, td, .comparison-value')).every(el => {
            const r = el.getBoundingClientRect();
            return r.left >= 0 && r.right <= innerWidth && el.scrollWidth <= el.clientWidth + 1;
        });
    }""")
    for strategy in ("mtf_regime_momentum", "vol_target_trend"):
        page.locator("#lab-strategy").select_option(strategy)
        name = page.evaluate("""() => JSON.parse(document.querySelector('#lab-catalog-data').textContent)
            .strategies.find(s => s.id === document.querySelector('#lab-strategy').value).name""")
        playwright.expect(page.locator("#lab-strategy-name")).to_have_text(name)
    assert page.locator(".lab-selection").evaluate_all(
        "nodes => nodes.every(el => el.scrollWidth <= el.clientWidth + 1)",
    )
    assert_no_page_overflow(page)


def test_save_reload_compare_open_remove_without_ledger_writes(page: Any, env: dict[str, Any]) -> None:
    before = _snapshot(env["root"])
    assert page.locator("#lab-saved-title").evaluate("el => el.closest('#tradegate-section') === null")
    playwright.expect(page.locator("#lab-save-btn")).to_be_disabled()
    first = run_and_save(page, "mtf_regime_momentum")
    second = run_and_save(page, "dual_ema")
    assert first["result"]["data_source"] == second["result"]["data_source"] == "offline_fallback"
    assert first["result"]["params"]["strategy"] != second["result"]["params"]["strategy"]
    page.goto("http://127.0.0.1/lab")
    page.reload()
    playwright.expect(page.locator("#lab-saved-list button")).to_have_count(4)
    page.locator("#lab-compare-a").select_option(first["id"])
    page.locator("#lab-compare-b").select_option(second["id"])
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("Not like-for-like")
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("mtf_regime_momentum")
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("dual_ema")
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("Offline Synthetic Preview")

    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url))
    page.locator("#lab-saved-list button").nth(2).click()
    playwright.expect(page.locator("#lab-result-context")).to_contain_text("Viewing saved snapshot")
    playwright.expect(page.locator("#lab-strategy")).to_have_value("mtf_regime_momentum")
    playwright.expect(page.locator("#m-net-ret")).to_have_text(
        f"{first['result']['metrics']['net_return_pct']:+.2f}%".replace("+0.00", "0.00")
    )
    assert page.evaluate("document.querySelector('#chart-lab-equity canvas') !== null")
    page.locator("#lab-capital").fill("2000000")
    page.locator("#lab-save-btn").click()
    copied = page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs[0]")
    assert copied["result"] == first["result"]  # Unsaved composer edits must not alter snapshots.
    assert not requests  # Reopening/saving snapshots must not refetch or mutate the server.
    page.on("dialog", lambda dialog: dialog.accept())
    page.locator("#lab-saved-list button").nth(1).click()
    page.reload()
    playwright.expect(page.locator("#lab-saved-list button")).to_have_count(4)
    assert _snapshot(env["root"]) == before
    page.locator("#lab-compare-a").select_option(first["id"])
    page.locator("#lab-compare-b").select_option(second["id"])
    page.locator("section[aria-labelledby='lab-saved-title']").screenshot(
        path=str(env["root"] / "saved-comparison.png"),
    )


def test_storage_failures_capacity_and_provenance_warnings(page: Any) -> None:
    saved = run_and_save(page, "dual_ema")
    # Quota failures preserve existing snapshots and are visible, not success-shaped.
    page.evaluate("""() => {
        Storage.prototype.setItem = function () { throw new DOMException('full', 'QuotaExceededError'); };
    }""")
    page.locator("#lab-save-btn").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("No changes were saved")
    assert page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs.length") == 1
    page.reload()

    other = json.loads(json.dumps(saved))
    other["id"] = "other"
    differences = page.evaluate("([a, b]) => LabStorage.differences(a.result, b.result)", [saved, other])
    assert not differences
    other["result"].update(currency="USD", data_source="live_yahoo", data_badge="Live Market Data",
                           data_fingerprint="different", start_date="2025-01-01")
    page.evaluate(
        "([key, runs]) => localStorage.setItem(key, JSON.stringify({version: 1, runs}))", [KEY, [saved, other]],
    )
    page.reload()
    page.locator("#lab-compare-a").select_option(saved["id"])
    page.locator("#lab-compare-b").select_option(other["id"])
    text = page.locator("#lab-comparison").inner_text()
    assert all(value in text for value in (
        "currency", "data source", "data_fingerprint", "start_date", "Not like-for-like",
    ))

    runs = [{**saved, "id": str(i)} for i in range(20)]
    page.evaluate("([key, runs]) => localStorage.setItem(key, JSON.stringify({version: 1, runs}))", [KEY, runs])
    page.goto("http://127.0.0.1/lab")
    page.locator("#lab-saved-list button").first.click()
    page.locator("#lab-save-btn").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("20 runs saved")
    assert page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs.length") == 20

    page.evaluate("key => localStorage.setItem(key, '{broken')", KEY)
    page.reload()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("Existing browser data was not changed")
    assert page.evaluate("key => localStorage.getItem(key)", KEY) == "{broken"
    page.evaluate("""key => Object.defineProperty(window, 'localStorage', {
        get() { throw new DOMException('Browser storage is disabled', 'SecurityError'); }
    })""", KEY)
    page.evaluate("window.dispatchEvent(new Event('storage'))")
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("Browser storage is disabled")


def test_policy_download_and_visible_copy_download_failures(page: Any) -> None:
    saved = run_and_save(page, "dual_ema")
    with page.expect_download() as downloaded:
        page.locator("#tg-download-btn").click()
    assert Path(downloaded.value.path()).read_text(encoding="utf-8") == saved["result"]["tradegate_policy"]["yaml"]
    with page.expect_download() as png:
        page.locator("#lab-export-png").click()
    assert Path(png.value.path()).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
        configurable: true, value: undefined
    })""")
    page.locator("#tg-copy-btn").click()
    playwright.expect(page.locator("#lab-error")).to_contain_text("Clipboard is unavailable")
    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
        configurable: true, value: {writeText() { return Promise.reject(new Error('Permission denied')); }}
    })""")
    page.locator("#tg-copy-btn").click()
    playwright.expect(page.locator("#lab-error")).to_contain_text("Could not copy policy")
    page.evaluate("() => { URL.createObjectURL = () => { throw new Error('test download failure'); }; }")
    page.locator("#tg-download-btn").click()
    playwright.expect(page.locator("#lab-error")).to_contain_text("Policy download failed")
    playwright.expect(page.locator("#tg-yaml")).to_have_text(saved["result"]["tradegate_policy"]["yaml"])


@pytest.fixture
def market_feed(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """Controlled Yahoo transport; runs still exercise decoding, simulation and HTTP error handling."""
    state = {"available": True}
    original = lab.fetch_daily_bars
    isolated_cache = lab.MarketDataCache(ttl_s=0)

    def fetch(*args: Any, **kwargs: Any) -> lab.SeriesResult:
        kwargs["cache"] = isolated_cache
        return original(*args, **kwargs)

    class Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            frame = lab.generate_offline_series("RELIANCE.NS", "2y", end_day=date(2026, 12, 15))
            return {"chart": {"result": [{
                "timestamp": [int(day.timestamp()) for day in frame.index],
                "indicators": {"quote": [frame.to_dict(orient="list")]},
            }]}}

    def get(*args: Any, **kwargs: Any) -> Response:
        if not state["available"]:
            raise lab.requests.ConnectionError("controlled feed outage")
        return Response()

    monkeypatch.setattr(lab, "fetch_daily_bars", fetch)
    monkeypatch.setattr(lab.requests, "get", get)
    return state


@pytest.mark.parametrize("viewport", [
    {"width": 320, "height": 844}, {"width": 390, "height": 844}, {"width": 1440, "height": 900},
])
@pytest.mark.parametrize("available", [True, False], ids=["market-data", "data-unavailable"])
def test_first_visit_home_to_result_and_saved_comparison(
    page: Any, market_feed: dict[str, bool], env: dict[str, Any], viewport: dict[str, int], available: bool,
) -> None:
    before = _snapshot(env["root"])
    market_feed["available"] = available
    page.set_viewport_size(viewport)
    page.emulate_media(reduced_motion="reduce")
    page.goto("http://127.0.0.1/paper")
    playwright.expect(page.locator("#desk-ledger-title")).to_contain_text("Server paper ledger")
    assert_no_page_overflow(page)
    if available:
        page.locator(".desk-lab-hero").screenshot(path=str(env["root"].with_suffix(".home.png")))
    page.locator("#desk-start-backtest").click()
    for tab in page.locator(".tabs a").all():
        bounds = tab.bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= viewport["width"]
    playwright.expect(page.locator("#lab-result-empty")).to_be_visible()
    playwright.expect(page.locator("#lab-results")).to_be_hidden()
    playwright.expect(page.locator("#lab-capital")).to_have_value("1000000")
    page.locator("#lab-submit-btn").click()
    if not available:
        playwright.expect(page.locator("#lab-error")).to_contain_text("No new backtest was produced")
        playwright.expect(page.locator("#lab-results")).to_be_hidden()
        playwright.expect(page.locator("#lab-save-btn")).to_be_disabled()
        page.locator("#lab-retry-btn").click()
        playwright.expect(page.locator("#lab-error")).to_contain_text("Market data is unavailable")
        page.locator("#lab-sample-btn").click()
    playwright.expect(page.locator("#lab-summary-save")).to_be_enabled()
    playwright.expect(page.locator("#lab-plain-result")).to_contain_text(
        "after estimated transaction fees and slippage",
    )
    playwright.expect(page.locator("#lab-plain-benchmark")).to_contain_text("percentage points")
    playwright.expect(page.locator("#lab-plain-drawdown")).to_contain_text(
        "largest fall from an earlier portfolio peak",
    )
    playwright.expect(page.locator("#lab-plain-source")).to_contain_text(
        "Yahoo Finance historical daily prices" if available else "generated synthetic prices, not market data",
    )
    page.locator("#lab-summary-save").click()
    first = page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs[0]")
    m = first["result"]["metrics"]
    playwright.expect(page.locator("#lab-plain-result")).to_contain_text(f"{m['net_return_pct']:+.2f}%")
    playwright.expect(page.locator("#lab-plain-benchmark")).to_contain_text(f"{abs(m['excess_return_pct']):.2f}")
    playwright.expect(page.locator("#lab-plain-drawdown")).to_contain_text(f"{abs(m['max_drawdown_pct']):.2f}%")
    playwright.expect(page.locator("#lab-save-next")).to_contain_text("Change a setting")
    assert_no_page_overflow(page)
    if available:
        page.locator(".lab-explanation").screenshot(path=str(env["root"].with_suffix(".result.png")))
    page.get_by_role("link", name="Change settings for another run").click()
    page.locator("#lab-strategy").select_option("dual_ema")
    page.locator("#lab-submit-btn").click()
    playwright.expect(page.locator("#lab-summary-save")).to_be_enabled()
    page.locator("#lab-summary-save").click()
    page.get_by_role("link", name="Compare saved runs", exact=True).click()
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("Not like-for-like")
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("dual_ema")
    page.goto("http://127.0.0.1/lab")
    page.reload()
    playwright.expect(page.locator("#lab-comparison")).to_contain_text("mtf_regime_momentum")
    assert_no_page_overflow(page)
    # Failed new runs cannot leave a previous result looking like a fresh success.
    page.locator("#lab-saved-list button").first.click()
    page.locator("#lab-offline").uncheck()
    market_feed["available"] = False
    page.locator("#lab-run-btn").click()
    playwright.expect(page.locator("#lab-result-context")).to_contain_text("Latest attempt failed")
    playwright.expect(page.locator("#lab-summary-save")).to_be_disabled()
    assert "offline=1" not in page.url
    page.reload()
    playwright.expect(page.locator("#lab-error")).to_contain_text("Market data is unavailable")
    playwright.expect(page.locator("#lab-results")).to_be_hidden()
    assert _snapshot(env["root"]) == before
