"""Real Chromium coverage; optional locally: pip install playwright && playwright install chromium."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from trading_system.ui import backtest_lab as lab

playwright = pytest.importorskip("playwright.sync_api")

KEY = "trading-desk.lab.runs.v1"
GOAL = "Compare Dual EMA and RSI on AAPL for 2 years against SPY with US zero commission and 5 bps slippage."
PROPOSAL = {
    "clear": True, "symbol": "AAPL", "first": "dual_ema", "second": "rsi_reversion",
    "range": "2y", "benchmark": "SPY", "cost_mode": "us_zero", "slippage_bps": 5,
}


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


def setup_planner(page: Any) -> None:
    page.locator("#research-open").click()
    page.locator("#research-goal").fill(GOAL)
    page.evaluate("""proposal => {
        window.stats = {created: 0, prompts: 0, destroyed: 0};
        window.reply = JSON.stringify(proposal);
        Object.defineProperty(window, 'LanguageModel', {configurable: true, value: {
            availability: async () => window.availability || 'available',
            create: async ({signal}) => {
                stats.created++;
                if (window.delayCreate) await new Promise(resolve => window.finishCreate = resolve);
                return {
                    prompt: async (input, options) => {
                        stats.prompts++;
                        if (signal !== options.signal || options.responseConstraint.additionalProperties !== false)
                            throw Error('Invalid prompt options');
                        if (window.delayPrompt) await new Promise(resolve => window.finishPrompt = resolve);
                        return window.reply;
                    },
                    destroy: () => stats.destroyed++
                };
            }
        }});
    }""", PROPOSAL)


def test_local_goal_to_verified_interactive_report(page: Any) -> None:
    page.set_viewport_size({"width": 320, "height": 900})
    page.locator("#lab-offline").check()
    setup_planner(page)
    storage = page.evaluate("[{...localStorage}, {...sessionStorage}]")
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    page.locator("#research-draft").press("Enter")
    playwright.expect(page.locator("#research-feedback")).to_contain_text("Draft applied")
    assert page.evaluate("stats") == {"created": 1, "prompts": 1, "destroyed": 1}
    assert not requests and page.locator("#lab-offline").is_checked()
    playwright.expect(page.locator("#research-preview")).to_contain_text("5 bps")
    page.locator("#lab-capital").fill("123456")
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-report")).to_be_visible()
    assert len(requests) == 2 and all("/api/lab/run?" in url and "offline=1" in url for url in requests)
    record = json.loads(page.locator("#research-output pre").text_content())
    assert GOAL not in str(record) and "Compare" not in str(requests)
    explorer = page.locator(".research-returns")
    for mode in ("net", "gross", "net"):
        for i, run in enumerate(record["runs"]):
            params, metrics = run["params"], run["metrics"]
            assert params["symbol"] == "AAPL" and params["benchmark"] == "SPY" and params["capital"] == 123456
            assert params["strategy"] == PROPOSAL[("first", "second")[i]]
            assert params["cost_mode"] == "us_zero" and params["slippage_bps"] == 5
            assert f"{abs(metrics['max_drawdown_pct']):.2f}%" in record["explanation"]
            assert f"{metrics['net_return_pct']:.2f}%" in record["explanation"]
            assert f"{metrics[mode + '_return_pct']:.2f}%" in explorer.locator("p").nth(i).inner_text()
            assert explorer.locator("meter").nth(i).evaluate("el => el.value") == metrics["final_equity_" + mode]
        assert_no_page_overflow(page)
        explorer.locator("button").press("Enter")
    assert len(requests) == 2 and page.evaluate("[{...localStorage}, {...sessionStorage}]") == storage


def test_indian_draft_requires_run_and_keeps_price_guard(page: Any, market_feed: dict[str, Any]) -> None:
    setup_planner(page)
    market_feed["placeholder"] = True
    proposal = PROPOSAL | {
        "symbol": "RELIANCE.NS", "first": "bollinger_breakout", "second": "mtf_regime_momentum",
        "range": "1y", "benchmark": "NONE", "cost_mode": "india_delivery", "slippage_bps": 12.5,
    }
    page.evaluate("value => window.reply = value", json.dumps(proposal))
    page.locator("#research-goal").fill(
        "Compare Bollinger vs MTF on RELIANCE.NS over 1 year, no benchmark, delivery with 12.5 bps slippage",
    )
    page.locator("#research-draft").click()
    playwright.expect(page.locator("#research-feedback")).to_contain_text("Draft applied")
    playwright.expect(page.locator("#research-preview")).to_contain_text("No benchmark")
    assert not page.locator("#lab-offline").is_checked() and not market_feed["calls"]
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-status")).to_contain_text("zero-volume")
    assert market_feed["calls"] == ["RELIANCE.NS"]
    playwright.expect(page.locator("#research-report")).to_be_hidden()


def test_planner_rejects_unsupported_or_unverified_input(page: Any) -> None:
    setup_planner(page)
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    draft = page.locator("#research-draft")
    feedback = page.locator("#research-feedback")
    page.evaluate("window.availability = 'downloadable'")
    draft.click()
    playwright.expect(feedback).to_contain_text("No download")
    assert page.evaluate("stats.created") == 0
    page.evaluate("window.availability = 'available'")
    for reply in ["not JSON", *[json.dumps(PROPOSAL | patch) for patch in (
        {"clear": False}, {"symbol": "MSFT"}, {"offline": True}, {"slippage_bps": 25},
        {"range": "5y"}, {"benchmark": "NONE"}, {"second": "dual_ema"}, {"cost_mode": "india_delivery"},
    )]]:
        page.evaluate("reply => window.reply = reply", reply)
        draft.click()
        playwright.expect(feedback).to_contain_text("manual")
        playwright.expect(page.locator("#lab-symbol")).to_have_value("RELIANCE.NS")
    page.evaluate("reply => window.reply = reply", json.dumps(PROPOSAL))
    page.locator("#research-goal").fill(GOAL + " Or MSFT instead?")
    draft.click()
    playwright.expect(feedback).to_contain_text("Could not verify")
    assert not requests and page.evaluate("stats.prompts === stats.destroyed")
    page.evaluate("delete window.LanguageModel")
    draft.click()
    playwright.expect(feedback).to_contain_text("No download")
    page.locator("#lab-offline").check()
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-report")).to_be_visible()


@pytest.mark.parametrize("client", ["configured_planner"], indirect=True)
def test_explicit_configured_ai_fallback(page: Any) -> None:
    page.locator("#research-open").click()
    page.locator("#lab-offline").check()
    page.evaluate("Object.defineProperty(window, 'LanguageModel', {value: undefined, configurable: true})")
    page.locator("#research-goal").fill(GOAL)
    drafts = []
    runs = []
    proposal = PROPOSAL | {"slippage_bps": 50}

    def draft(route: Any) -> None:
        drafts.append(route.request.post_data_json)
        route.fulfill(json={"ok": True, "proposal": proposal})

    page.route("**/api/lab/ai/draft", draft)
    page.on("request", lambda r: runs.append(r.url) if "/api/lab/run?" in r.url else None)
    page.locator("#research-draft").click()
    playwright.expect(page.locator("#research-feedback")).to_contain_text("On-device model unavailable")
    assert not drafts and not runs
    server_draft = page.locator("#research-server-draft")
    playwright.expect(server_draft).to_be_visible()
    playwright.expect(page.locator("#research-server-notice")).to_contain_text("No holdings are sent.")
    playwright.expect(server_draft).to_have_attribute("aria-describedby", "research-server-notice")
    server_draft.press("Enter")
    playwright.expect(page.locator("#research-feedback")).to_contain_text("Could not verify")
    assert page.locator("#lab-symbol").input_value() == "RELIANCE.NS"
    proposal = PROPOSAL
    server_draft.press("Enter")
    playwright.expect(page.locator("#research-feedback")).to_contain_text("Draft applied")
    assert drafts == [{"goal": GOAL}] * 2 and not runs
    assert page.locator("#lab-offline").is_checked() and page.locator("#lab-symbol").input_value() == "AAPL"
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-report")).to_be_visible()
    assert len(runs) == 2 and all("offline=1" in url and "goal" not in url for url in runs)


def test_planner_requires_exact_slippage_before_applying_any_settings(page: Any) -> None:
    setup_planner(page)
    page.locator("#lab-offline").check()
    page.locator("#lab-capital").fill("123456")
    requests = []
    page.on("request", lambda request: requests.append(request.url))

    def settings() -> Any:
        return page.evaluate("""() => [
            ...Array.from(document.querySelectorAll('#lab-form [name], #research-second'),
                field => [field.id, field.value, field.checked]),
            document.querySelector('#research-preview').textContent
        ]""")

    original = settings()
    for clause in (
        "over 5 bps slippage", "5 bps fees", "5 bps", "under 5 bps slippage",
        "slippage over 5 basis points", "5 bps fees and slippage", "5 bps slippage and 10 bps slippage",
        "5 bps slippage and no slippage", "5 bps slippage or more",
    ):
        page.locator("#research-goal").fill(GOAL.replace("5 bps slippage", clause))
        page.locator("#research-draft").click()
        playwright.expect(page.locator("#research-feedback")).to_contain_text("Could not verify", timeout=1500)
        assert settings() == original, clause
    for clause in ("5 bps slippage", "slippage of 5 basis points"):
        goal = GOAL.replace("for 2 years", "over 2 years").replace("5 bps slippage", clause)
        page.locator("#research-goal").fill(goal)
        page.locator("#research-draft").click()
        playwright.expect(page.locator("#research-feedback")).to_contain_text("Draft applied")
        playwright.expect(page.locator("#lab-slippage")).to_have_value("5")
    assert not requests


def test_browser_setup_is_opt_in_and_separate_from_draft(page: Any) -> None:
    page.set_viewport_size({"width": 320, "height": 900})
    setup_planner(page)
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    page.evaluate("""() => {
        const create = LanguageModel.create;
        LanguageModel.create = async options => {
            if (!options.monitor) return create(options);
            window.setupOptions = Object.keys(options).sort();
            window.setupSignal = options.signal;
            const monitor = new EventTarget();
            options.monitor(monitor);
            monitor.dispatchEvent(Object.assign(new Event('downloadprogress'), {loaded: 0.42}));
            await new Promise((resolve, reject) => {
                window.done = resolve;
                window.fail = () => reject(new DOMException('interrupted', 'AbortError'));
            });
            return create(options);
        };
    }""")
    draft, setup = page.locator("#research-draft"), page.locator("#research-setup")
    feedback, status = page.locator("#research-feedback"), page.locator("#research-setup-status")
    for state, message in [("downloading", "already downloading"), ("unavailable", "unavailable"),
                           ("downloadable", "No download")]:
        page.evaluate("state => window.availability = state", state)
        draft.click()
        playwright.expect(feedback).to_contain_text(message)
        assert setup.is_visible() == (state == "downloadable")
        assert page.evaluate("!window.setupSignal && !stats.created")
    playwright.expect(page.locator("#research-setup-notice")).to_contain_text("several GB")
    assert_no_page_overflow(page)
    setup.press("Enter")
    playwright.expect(status).to_contain_text("42%")
    assert page.evaluate("setupOptions") == ["monitor", "signal"]
    page.locator("#research-setup-cancel").click()
    assert page.evaluate("setupSignal.aborted")
    page.evaluate("done()")
    page.wait_for_function("stats.destroyed === 1")
    playwright.expect(status).to_contain_text("cancelled")
    draft.click()
    setup.click()
    playwright.expect(status).to_contain_text("42%")
    page.evaluate("fail()")
    playwright.expect(status).to_contain_text("interrupted")
    draft.click()
    setup.click()
    playwright.expect(status).to_contain_text("42%")
    page.evaluate("window.availability = 'available'; done()")
    playwright.expect(status).to_contain_text("Model ready")
    assert page.evaluate("stats") == {"created": 2, "destroyed": 2, "prompts": 0}
    playwright.expect(page.locator("#lab-symbol")).to_have_value("RELIANCE.NS")
    draft.click()
    playwright.expect(feedback).to_contain_text("Draft applied")
    assert page.evaluate("stats") == {"created": 3, "destroyed": 3, "prompts": 1}
    assert not requests


def test_planner_cancellation_timeout_and_stale_settings(page: Any) -> None:
    setup_planner(page)
    draft = page.locator("#research-draft")
    feedback = page.locator("#research-feedback")
    page.evaluate("window.delayCreate = true")
    draft.click()
    page.wait_for_function("!!window.finishCreate")
    page.locator("#research-stop").click()
    page.evaluate("finishCreate()")
    page.wait_for_function("stats.destroyed === 1 && stats.prompts === 0")
    page.evaluate("window.delayCreate = false; window.delayPrompt = true")
    draft.click()
    page.wait_for_function("stats.prompts === 1")
    page.locator("#lab-capital").fill("99000")
    page.evaluate("finishPrompt()")
    playwright.expect(feedback).to_contain_text("discarded")
    draft.click()
    page.wait_for_function("stats.prompts === 2")
    page.locator("#lab-offline").evaluate("el => el.checked = true")
    page.evaluate("finishPrompt()")
    playwright.expect(feedback).to_contain_text("discarded")
    page.evaluate("""() => {
        const timer = window.setTimeout;
        window.setTimeout = (fn, ms, ...args) => timer(fn, ms === 15000 ? 80 : ms, ...args);
    }""")
    draft.click()
    playwright.expect(feedback).to_contain_text("timed out")
    assert page.evaluate("stats.destroyed") == 4
    playwright.expect(page.locator("#lab-symbol")).to_have_value("RELIANCE.NS")
    playwright.expect(page.locator("#research-run")).to_be_enabled()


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
    second["result"]["data_fingerprint"] = "f" * 64  # a different but valid price snapshot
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
                           data_fingerprint="e" * 64, start_date="2025-01-01")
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


# Real output of the hosted lab-v3.2 engine (RELIANCE.NS, offline RSI, 2y, no benchmark) saved in the Lab's format.
LEGACY_RUN = json.loads((Path(__file__).parent / "fixtures" / "lab_v3_2_reliance_offline_saved_run.json")
                        .read_text(encoding="utf-8"))


@pytest.mark.parametrize("width", [390, 1366])
def test_older_engine_snapshot_stays_readable_but_is_never_compared(page: Any, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 844 if width < 600 else 900})
    current = run_and_save(page, "rsi_reversion")
    assert current["result"]["engine_version"] == lab.ENGINE_VERSION != LEGACY_RUN["result"]["engine_version"]
    stored = json.dumps({"version": 1, "runs": [current, LEGACY_RUN]})
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [KEY, stored])
    page.reload()
    playwright.expect(page.locator("#lab-saved-list")).to_contain_text("lab-v3.2")
    playwright.expect(page.locator("#lab-saved-list button")).to_have_count(4)

    # The old snapshot opens with its own figures, period, data, engine and costs visible next to the result.
    page.get_by_role("button", name=re.compile(r"^Open .*lab-v3\.2")).click()
    playwright.expect(page.locator("#m-net-ret")).to_have_text("-8.81%")
    basis = page.locator("#lab-basis")
    for text in ("2025-01-21 to 2026-12-25 (504 daily sessions)", "SHA-256 97c10c860d8e",
                 "lab-v3.2 · older than this site's " + lab.ENGINE_VERSION, "fee rates as of 2026-11-07",
                 "15.0 bps slippage", "₹10,00,000.00"):
        playwright.expect(basis).to_contain_text(text)
    playwright.expect(page.locator("#lab-result-context")).to_contain_text("Calculated by lab-v3.2")
    playwright.expect(page.locator("#lab-meta-strip")).to_contain_text("lab-v3.2")
    assert_no_page_overflow(page)

    # Cross-engine comparison shows only the basis, never performance figures or a ranking.
    page.locator("#lab-compare-a").select_option(current["id"])
    page.locator("#lab-compare-b").select_option(LEGACY_RUN["id"])
    comparison = page.locator("#lab-comparison")
    playwright.expect(comparison).to_contain_text("Not comparable: Run A was calculated by " + lab.ENGINE_VERSION)
    assert "Net return" not in comparison.inner_text() and "-8.81" not in comparison.inner_text()
    playwright.expect(comparison.get_by_role("rowheader", name="Engine")).to_be_visible()
    assert_no_page_overflow(page)
    comparison.get_by_role("button", name="Load Run B settings to recalculate").click()
    assert page.locator("#lab-symbol").input_value() == "RELIANCE.NS"
    assert page.locator("#lab-strategy").input_value() == "rsi_reversion" and page.locator("#lab-offline").is_checked()
    # The saved synthetic window is reused instead of silently rolling forward to today.
    end_date = page.locator("#lab-end-date")
    assert end_date.input_value() == "2026-12-25" and end_date.is_enabled()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("synthetic window ending 2026-12-25")
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("snapshot is unchanged")
    assert page.evaluate("key => localStorage.getItem(key)", KEY) == stored

    # Recalculating with the current engine produces a comparable, clearly labelled snapshot; the old one is kept.
    page.locator("#lab-submit-btn").click()
    playwright.expect(page.locator("#lab-headline")).to_contain_text("RELIANCE.NS")
    playwright.expect(page.locator("#lab-basis")).not_to_contain_text("older than")
    for text in ("2025-01-21 to 2026-12-25 (504 daily sessions)", "SHA-256 97c10c860d8e",
                 "pinned to 2026-12-25 and recalculated by " + lab.ENGINE_VERSION):
        playwright.expect(page.locator("#lab-basis")).to_contain_text(text)
    playwright.expect(page.locator("#m-net-ret")).to_have_text("-29.24%")
    playwright.expect(page.locator("#lab-result-context")).to_contain_text("Completed replay")
    assert "end_date=2026-12-25" in page.url
    page.locator("#lab-save-btn").click()
    runs = page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs")
    assert len(runs) == 3 and runs[2] == LEGACY_RUN
    replay = runs[0]["result"]
    assert (replay["replay_end_date"], replay["end_date"], replay["sessions"]) == ("2026-12-25", "2026-12-25", 504)
    assert replay["data_fingerprint"] == LEGACY_RUN["result"]["data_fingerprint"]
    playwright.expect(page.locator("#lab-saved-list")).to_contain_text("replay to 2026-12-25")
    # The replay never makes the different-engine snapshots comparable.
    page.locator("#lab-compare-a").select_option(runs[0]["id"])
    page.locator("#lab-compare-b").select_option(LEGACY_RUN["id"])
    playwright.expect(comparison).to_contain_text("Not comparable: Run A was calculated by " + lab.ENGINE_VERSION)
    assert "-29.24" not in comparison.inner_text() and "-8.81" not in comparison.inner_text()
    # Leaving offline mode clears the pinned date; market data always ends at the latest session.
    page.locator("#lab-offline").uncheck()
    assert end_date.input_value() == "" and end_date.is_disabled()
    page.locator("#lab-compare-a").select_option(runs[0]["id"])
    page.locator("#lab-compare-b").select_option(current["id"])
    playwright.expect(comparison).to_contain_text("Net return")
    for row in ("Engine", "Price data", "Costs"):
        playwright.expect(comparison.get_by_role("rowheader", name=row, exact=True)).to_be_visible()
    assert_no_page_overflow(page)


RELEASE = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("legacy_first", [True, False], ids=["legacy-as-A", "legacy-as-B"])
def test_mixed_engine_basis_rows_are_symmetric(page: Any, legacy_first: bool) -> None:
    current = run_and_save(page, "rsi_reversion")
    current["result"]["release_commit"] = RELEASE
    assert "release_commit" not in LEGACY_RUN["result"] or not LEGACY_RUN["result"]["release_commit"]
    stored = json.dumps({"version": 1, "runs": [current, LEGACY_RUN]})
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [KEY, stored])
    page.reload()
    a, b = (LEGACY_RUN, current) if legacy_first else (current, LEGACY_RUN)
    page.locator("#lab-compare-a").select_option(a["id"])
    page.locator("#lab-compare-b").select_option(b["id"])
    comparison = page.locator("#lab-comparison")
    blocked = "Not comparable: Run A was calculated by " + a["result"]["engine_version"]
    playwright.expect(comparison).to_contain_text(blocked)
    rows = comparison.locator("tbody tr").evaluate_all(
        "rs => rs.map(r => Array.from(r.children).map(c => (c.querySelector('.comparison-value') || c).textContent))")
    labels = [r[0] for r in rows]
    assert labels == ["Tested period", "Price data", "Engine", "Costs", "Starting capital", "Release"]
    release = {r[0]: r[1:] for r in rows}["Release"]
    assert release == (["not recorded", RELEASE[:12]] if legacy_first else [RELEASE[:12], "not recorded"])
    assert "Net return" not in comparison.inner_text()
    stale = "B" if not legacy_first else "A"
    recalc = comparison.get_by_role("button", name=f"Load Run {stale} settings to recalculate")
    playwright.expect(recalc).to_be_visible()
    assert page.evaluate("key => localStorage.getItem(key)", KEY) == stored


@pytest.mark.parametrize("field,value,reason", [
    ("engine_version", "", "engine version not recorded"),
    ("engine_version", "   ", "engine version not recorded"),
    ("engine_version", "lab-v9.9", "engine version lab-v9.9 not recognized"),
    ("data_fingerprint", "", "price data SHA-256 not recorded or invalid"),
    ("data_fingerprint", "abc123", "price data SHA-256 not recorded or invalid"),
    ("benchmark_fingerprint", "", "benchmark SPY SHA-256 not recorded or invalid"),
])
def test_blank_or_invalid_basis_never_claims_a_match(page: Any, field: str, value: str, reason: str) -> None:
    first = run_and_save(page, "rsi_reversion")
    page.locator("#lab-strategy").select_option("dual_ema")
    second = run_and_save(page, "rsi_reversion")
    # Control: two complete current snapshots with identical inputs and data are a valid match.
    page.locator("#lab-compare-a").select_option(first["id"])
    page.locator("#lab-compare-b").select_option(second["id"])
    comparison = page.locator("#lab-comparison")
    playwright.expect(comparison).to_contain_text("Matching inputs and data snapshots")
    playwright.expect(comparison).to_contain_text("Net return")

    for run in (first, second):
        if field == "benchmark_fingerprint":
            run["result"]["benchmark"] = "SPY"
            run["result"]["params"]["benchmark"] = "SPY"
        run["result"][field] = value
    stored = json.dumps({"version": 1, "runs": [second, first]})
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [KEY, stored])
    page.reload()
    playwright.expect(page.locator("#lab-saved-list button", has_text="Open")).to_have_count(2)
    page.locator("#lab-compare-a").select_option(first["id"])
    page.locator("#lab-compare-b").select_option(second["id"])
    text = comparison.inner_text()
    assert "Matching inputs" not in text and "Net return" not in text and "Not like-for-like" not in text
    playwright.expect(comparison).to_contain_text("Run A has an incomplete basis (" + reason)
    playwright.expect(comparison).to_contain_text("Run B has an incomplete basis (" + reason)
    playwright.expect(comparison.get_by_role("button", name="Load Run A settings to recalculate")).to_be_visible()
    comparison.get_by_role("button", name="Load Run B settings to recalculate").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("snapshot is unchanged")
    assert page.evaluate("key => localStorage.getItem(key)", KEY) == stored


def _pinned_saved_run(run_id: str, query: dict[str, str]) -> dict[str, Any]:
    result = lab.run_backtest(lab.parse_lab_params(query), counters=None, end_day=date(2026, 12, 25))
    return {"id": run_id, "saved_at": "2026-12-27T00:00:00Z", "result": json.loads(json.dumps(result))}


@pytest.mark.parametrize("width", [390, 1366])
def test_result_and_trade_log_separate_open_position_from_closed_trades(page: Any, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 844 if width < 600 else 900})
    aapl = {"symbol": "AAPL", "offline": "1", "strategy": "dual_ema", "cost_mode": "us_zero", "benchmark": "NONE"}
    held = _pinned_saved_run("aapl-open", aapl)
    flat = _pinned_saved_run("reliance-flat", {"symbol": "RELIANCE.NS", "offline": "1", "strategy": "rsi_reversion",
                                                "benchmark": "NONE"})
    missing = json.loads(json.dumps(held)) | {"id": "aapl-no-split"}
    del missing["result"]["pnl_attribution"]
    truncated = json.loads(json.dumps(held)) | {"id": "aapl-truncated"}
    truncated["result"]["trades"] = truncated["result"]["trades"][:5]
    truncated["result"]["pnl_attribution"]["trades_listed"] = 5
    broken = json.loads(json.dumps(held)) | {"id": "aapl-inconsistent"}
    broken["result"]["pnl_attribution"]["closed_net_pnl"] += 100
    runs = [held, flat, missing, truncated, broken, LEGACY_RUN]
    stored = json.dumps({"version": 1, "runs": runs})
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [KEY, stored])
    page.reload()
    opens = page.locator("#lab-saved-list button", has_text="Open")
    playwright.expect(opens).to_have_count(len(runs))
    plain, note = page.locator("#lab-plain-attribution"), page.locator("#lab-trades-note")
    rows, meta = page.locator("#lab-trades-body tr"), page.locator("#lab-trades-meta")

    opens.nth(0).click()
    for text in ("13 closed round trips made -$3,518.45", "Bought from 2026-12-23 at an average $224.22",
                 "marked at the 2026-12-25 close of $239.59 ($97,400.58): +$6,247.52 unrealized",
                 "No final sale was simulated", "Together: +$2,729.07"):
        playwright.expect(plain).to_contain_text(text)
    playwright.expect(rows).to_have_count(14)
    playwright.expect(rows.first).to_contain_text("Open · marked 2026-12-25")
    playwright.expect(rows.first).to_contain_text("406.5345")
    playwright.expect(rows.first).to_contain_text("+$6,247.52")
    playwright.expect(meta).to_contain_text("13 closed trades + 1 open position")
    playwright.expect(note).to_contain_text("rounded Net P&L cells add up to -$3,518.43")
    playwright.expect(note).to_contain_text("precise simulation total for closed trades is -$3,518.45")
    assert_no_page_overflow(page)
    if width == 390:
        page.locator("#lab-trades-body").scroll_into_view_if_needed()

    opens.nth(1).click()
    playwright.expect(plain).to_contain_text(
        "no position was open at the end; 10 closed round trips account for the full -₹2,92,391.90")
    playwright.expect(rows).to_have_count(10)
    assert "Open · marked" not in page.locator("#lab-trades-body").inner_text()
    playwright.expect(note).to_contain_text("add up to -₹2,92,391.88")

    opens.nth(2).click()
    playwright.expect(plain).to_contain_text("not recorded with this result (saved with an earlier version)")
    playwright.expect(plain).to_contain_text("Its buy count shows one position was still open at the end")
    playwright.expect(rows).to_have_count(13)
    playwright.expect(meta).to_have_text("13 closed trades · zero SQLite writes")

    opens.nth(3).click()
    playwright.expect(note).to_contain_text(
        "Only the newest 5 of 13 closed trades are listed; the totals above cover all of them.")
    playwright.expect(meta).to_contain_text("5 of 13 closed trades + 1 open position")
    playwright.expect(rows).to_have_count(6)

    opens.nth(4).click()
    playwright.expect(plain).to_contain_text("(recorded split is incomplete)")
    assert "Open · marked" not in page.locator("#lab-trades-body").inner_text()

    opens.nth(5).click()
    playwright.expect(page.locator("#m-net-ret")).to_have_text("-8.81%")
    playwright.expect(plain).to_contain_text("saved with an earlier version")
    playwright.expect(plain).to_contain_text("Ending equity includes any position still held at the end")
    assert_no_page_overflow(page)
    assert page.evaluate("key => localStorage.getItem(key)", KEY) == stored


def test_unsupported_saved_item_is_kept_without_hiding_readable_runs(page: Any) -> None:
    current = run_and_save(page, "dual_ema")
    broken = {"id": "pre-release", "saved_at": "2026-01-01T00:00:00Z", "result": {"ok": True, "symbol": "TCS.NS"}}
    stored = json.dumps({"version": 1, "runs": [current, broken]})
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [KEY, stored])
    page.reload()
    saved = page.locator("#lab-saved-list")
    playwright.expect(saved).to_contain_text("1 saved item from an older or incompatible Lab version cannot be opened")
    playwright.expect(saved).to_contain_text("Unsupported saved item 1: TCS.NS / engine not recorded")
    assert page.evaluate("key => localStorage.getItem(key)", KEY) == stored
    page.get_by_role("button", name="Open RELIANCE.NS").click()
    playwright.expect(page.locator("#lab-basis")).to_contain_text(lab.ENGINE_VERSION)
    page.locator("#lab-save-btn").click()
    runs = page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs")
    assert len(runs) == 3 and runs[2] == broken
    page.once("dialog", lambda dialog: dialog.accept())
    saved.get_by_role("button", name="Remove unsupported saved item 1").click()
    playwright.expect(saved).not_to_contain_text("Unsupported saved item")
    runs = page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs")
    assert [run["id"] for run in runs] == [runs[0]["id"], current["id"]]


def test_removals_target_exactly_the_reviewed_item_across_tabs(page: Any) -> None:
    current = run_and_save(page, "dual_ema")

    def broken(symbol: str, run_id: str = "pre-release") -> dict[str, Any]:
        return {"id": run_id, "saved_at": "2026-01-01T00:00:00Z", "result": {"ok": True, "symbol": symbol}}

    def put(runs: list[dict[str, Any]], reload: bool = True) -> None:
        page.evaluate("([key, value]) => localStorage.setItem(key, value)",
                      [KEY, json.dumps({"version": 1, "runs": runs})])
        if reload:
            page.reload()

    def stored() -> list[dict[str, Any]]:
        return page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs")

    page.on("dialog", lambda dialog: dialog.accept())
    saved = page.locator("#lab-saved-list")
    tcs, infy = broken("TCS.NS"), broken("INFY.NS")
    put([current, tcs, infy])
    playwright.expect(saved).to_contain_text("Unsupported saved item 1: TCS.NS")

    # Another tab deletes TCS, shifting INFY into the reviewed slot: nothing is removed and the list refreshes.
    put([current, infy], reload=False)
    saved.get_by_role("button", name="Remove unsupported saved item 1").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("Nothing was removed")
    assert stored() == [current, infy]
    playwright.expect(saved).to_contain_text("Unsupported saved item 1: INFY.NS")
    playwright.expect(saved).not_to_contain_text("TCS.NS")

    # Another tab prepends an unrelated legacy entry: the reviewed INFY entry is found and only it is removed.
    put([tcs, current, infy], reload=False)
    saved.get_by_role("button", name="Remove unsupported saved item 1").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("Unsupported saved item removed")
    assert stored() == [tcs, current]

    # A readable run removal never drops an unsupported entry that happens to share its ID.
    twin = broken("WIPRO.NS", current["id"])
    put([current, twin])
    playwright.expect(saved).to_contain_text("Unsupported saved item 1: WIPRO.NS")
    saved.get_by_role("button", name="Remove RELIANCE.NS").click()
    playwright.expect(page.locator("#lab-storage-status")).to_contain_text("Saved run removed")
    assert stored() == [twin]
    playwright.expect(saved).to_contain_text("Unsupported saved item 1: WIPRO.NS")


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
def market_feed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Controlled Yahoo transport; runs still exercise decoding, simulation and HTTP error handling."""
    state: dict[str, Any] = {"available": True, "calls": [], "overrides": {}}
    original = lab.fetch_daily_bars
    isolated_cache = lab.MarketDataCache(ttl_s=0)
    reusable_cache = lab.MarketDataCache()

    def fetch(*args: Any, **kwargs: Any) -> lab.SeriesResult:
        kwargs["cache"] = reusable_cache if state.get("reuse_cache") else isolated_cache
        return original(*args, **kwargs)

    class Response:
        status_code = 200

        def __init__(self, symbol: str, period: str):
            self.symbol = symbol
            self.period = period

        def json(self) -> dict[str, Any]:
            frame = lab.generate_offline_series(self.symbol, self.period, end_day=date(2026, 12, 15))
            if state.get("rising") == self.symbol:
                for column in ("open", "high", "low", "close"):
                    frame[column] = [100 + i / 100 for i in range(len(frame))]
            if state.get("gap") == self.symbol:
                frame = frame.drop(frame.index[61 if state.get("placeholder") else 10])
            if self.symbol == "RELIANCE.NS" and state.get("placeholder"):
                for column in ("open", "high", "low", "close"):
                    frame[column] = [*range(100, 161), 160, *([176] * (len(frame) - 62))]
                frame["volume"] = 100
                frame.loc[frame.index[61], "volume"] = 0
            if self.symbol == "^NSEI":
                frame["volume"] = 0  # An index can lack volume without repeating stale OHLC.
            exchange, currency = {
                "SHOP.TO": ("TOR", "CAD"), "AAPL": ("NMS", "USD"), "SPY": ("PCX", "USD"),
            }.get(self.symbol, ("NSI", "INR"))
            meta = {"symbol": self.symbol, "exchangeName": exchange, "currency": currency}
            meta.update(state["overrides"].get(self.symbol, {}))
            if state.get("intraday"):
                start = int(frame.index[-1].timestamp())
                meta.update(currentTradingPeriod={"regular": {"start": start, "end": start + 3600}},
                            regularMarketTime=start + 60)
            return {"chart": {"result": [{
                "meta": meta,
                "timestamp": [int(day.timestamp()) for day in frame.index],
                "indicators": {"quote": [frame.to_dict(orient="list")]},
            }]}}

    def get(url: str, **kwargs: Any) -> Response:
        symbol = unquote(urlsplit(url).path.split("/")[-1])
        state["calls"].append(symbol)
        if not state["available"]:
            raise lab.requests.ConnectionError("controlled feed outage")
        return Response(symbol, kwargs["params"]["range"])

    monkeypatch.setattr(lab, "fetch_daily_bars", fetch)
    monkeypatch.setattr(lab.requests, "get", get)
    return state


@pytest.mark.parametrize("offline", [True, False])
def test_research_restore_and_review_before_requests(page: Any, market_feed: dict[str, Any], offline: bool) -> None:
    page.locator("#lab-offline").set_checked(offline)
    page.locator("#lab-symbol").fill("TCS.NS")
    page.locator("#lab-capital").fill("75000")
    page.locator("#lab-submit-btn").click()
    page.locator("#lab-save-btn").click()
    page.locator("#lab-offline").set_checked(not offline)
    page.locator("#lab-symbol").fill("INFY.NS")
    page.locator("#lab-capital").fill("80000")
    queries = []
    page.on("request", lambda r: queries.append(parse_qs(urlsplit(r.url).query)) if "/api/lab/run?" in r.url else None)
    market_feed["calls"].clear()
    page.locator("#lab-saved-list button").first.click()
    page.locator("#research-open").click()
    preview = page.locator("#research-preview")
    for text in ("Synthetic" if offline else "Yahoo", "TCS.NS", "75000"):
        playwright.expect(preview).to_contain_text(text, timeout=1000)
    page.locator("#lab-capital").evaluate("el => el.value = '90000'")
    page.locator("#research-run").click()
    playwright.expect(preview).to_contain_text("90000")
    assert not queries and not market_feed["calls"]
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-status")).to_contain_text("2 of 2 complete")
    assert len(queries) == 2
    assert all(("offline" in q) == offline and q["capital"] == ["90000"] and q["symbol"] == ["TCS.NS"]
               for q in queries)
    assert sorted(market_feed["calls"]) == ([] if offline else sorted(["TCS.NS", "^NSEI"] * 2))


def test_research_warmup_and_single_result_separation(page: Any) -> None:
    saved = run_and_save(page, "rsi_reversion")["result"]
    page.locator("#lab-symbol").fill("TCS.NS")
    page.locator("#lab-range").select_option("1y")
    page.locator("#lab-adv-details summary").click()
    page.locator("#lab-slow").fill("300")
    page.locator("#research-open").click()
    for strategy in ("mtf_regime_momentum", "rsi_reversion"):
        page.locator("#lab-strategy").select_option(strategy)
        page.locator("#research-run").click()
        playwright.expect(page.locator("#research-status")).to_contain_text("302 sessions", timeout=2000)
        playwright.expect(page.locator("#research-report")).to_be_hidden()
    page.locator("#lab-strategy").select_option("mtf_regime_momentum")
    page.locator("#lab-slow").fill("250")
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-status")).to_contain_text("2 of 2 complete")
    with page.expect_download() as download:
        page.locator("#research-download").click()
    runs = json.loads(download.value.path().read_text(encoding="utf-8"))["runs"]
    assert runs[0]["params"]["symbol"] == "TCS.NS"
    assert "SMA(84)" in runs[0]["strategy"]["rule"] and "200-DMA" not in download.value.path().read_text("utf-8")
    page.locator("#lab-save-btn").click()
    assert page.evaluate(f"JSON.parse(localStorage.getItem('{KEY}')).runs[0].result") == saved
    with page.expect_download() as policy:
        page.locator("#tg-download-btn").click()
    assert policy.value.path().read_text("utf-8") == saved["tradegate_policy"]["yaml"]


def test_research_no_signal_after_valid_warmup(page: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    original = lab.generate_offline_series

    def flat(symbol: str, period: str) -> Any:
        frame = original(symbol, period)
        frame[["open", "high", "low", "close"]] = 100.0
        return frame

    monkeypatch.setattr(lab, "generate_offline_series", flat)
    page.locator("#lab-offline").check()
    page.locator("#lab-range").select_option("1y")
    page.locator("#lab-adv-details summary").click()
    page.locator("#lab-slow").fill("300")
    page.locator("#lab-strategy").select_option("rsi_reversion")
    page.locator("#research-open").click()
    page.locator("#research-second").select_option("bollinger_breakout")
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-report")).to_contain_text("Net returns tied")
    record = json.loads(page.locator("#research-output pre").text_content())
    assert [run["metrics"]["trade_count"] for run in record["runs"]] == [0, 0]
    assert record["summary"].count("no eligible next-open buy signals") == 2


def test_typed_ticker_switches_mismatched_cost_model(page: Any) -> None:
    symbol, cost, slippage = page.locator("#lab-symbol"), page.locator("#lab-cost-mode"), page.locator("#lab-slippage")
    cost.select_option("india_delivery")
    symbol.fill("AAPL")
    symbol.dispatch_event("change")
    assert cost.input_value() == "us_zero" and slippage.input_value() == "5"
    symbol.fill("TCS.NS")
    symbol.dispatch_event("change")
    assert cost.input_value() == "india_delivery" and slippage.input_value() == "15"
    cost.select_option("none")
    symbol.fill("MSFT")
    symbol.dispatch_event("change")
    assert cost.input_value() == "none"


def test_research_unaffordable_buys_are_not_a_tie(page: Any, market_feed: dict[str, Any]) -> None:
    market_feed["rising"] = "AAPL"
    page.locator("#lab-symbol").fill("AAPL")
    page.locator("#lab-cost-mode").select_option("us_zero")
    page.locator("#lab-capital").fill("100000")
    page.locator("#lab-slippage").fill("200")
    page.locator("#lab-adv-details summary").click()
    page.locator("#lab-pos-size").fill("100")
    page.locator("#research-open").click()
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-report")).to_contain_text("no buys could execute")
    with page.expect_download() as download:
        page.locator("#research-download").click()
    record = json.loads(download.value.path().read_text("utf-8"))
    assert "Not ranked" in record["summary"] and "tied" not in record["summary"]
    for run in record["runs"]:
        entries = run["entries"]
        assert entries["unaffordable"] == entries["attempted"] > 0
        assert entries["filled"] == 0 and run["metrics"]["final_equity_net"] == 100000
    page.locator("#lab-pos-size").fill("90")
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-report")).to_contain_text("1 of 1 buys filled")
    for run in json.loads(page.locator("#research-output pre").text_content())["runs"]:
        assert run["entries"]["filled"] == 1 and run["metrics"]["trade_count"] == 0


def test_research_rejects_corrupt_results(page: Any) -> None:
    page.locator("#lab-offline").check()
    page.locator("#research-open").click()
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = async (...args) => {
            const data = await (await original(...args)).json();
            if (data.strategy.id === 'dual_ema') {
                for (const [key, value] of Object.entries(window.patch)) {
                    if (value === null) delete data[window.section][key];
                    else data[window.section][key] = value;
                }
            }
            return Response.json(data);
        };
    }""")
    for section, patch in [
        ("metrics", {"statutory_fees_total": None}), ("cost_model", {"id": "none"}),
        ("metrics", {"excess_return_pct": 999}), ("cost_model", {"slippage_bps": 199}),
        ("metrics", {"path_effect_amount": 999}), ("metrics", {"sharpe": None}),
        ("metrics", {"max_drawdown_pct": -99}), ("params", {"market": "US"}),
    ]:
        page.evaluate("([section, patch]) => Object.assign(window, {section, patch})", [section, patch])
        page.locator("#research-run").click()
        playwright.expect(page.locator("#research-status")).to_contain_text("1 of 2 verified", timeout=2000)
        playwright.expect(page.locator("#research-download")).to_be_hidden()


def test_research_market_evidence(page: Any, market_feed: dict[str, Any]) -> None:
    page.locator("#research-open").click()
    page.locator("#lab-cost-mode").select_option("us_zero")
    for ticker, overrides, gap in [
        ("SHOP.TO", {}, None), ("AAPL", {"AAPL": {"symbol": "MSFT"}}, None),
        ("AAPL", {"SPY": {"currency": "CAD"}}, None), ("AAPL", {"SPY": {"symbol": "QQQ"}}, None),
        ("AAPL", {"AAPL": {"exchangeName": None}}, None), ("AAPL", {"SPY": {"exchangeName": "TOR"}}, None),
        ("AAPL", {}, "SPY"),
    ]:
        market_feed.update(overrides=overrides, gap=gap)
        page.locator("#lab-symbol").fill(ticker)
        page.locator("#research-run").click()
        playwright.expect(page.locator("#research-status")).to_contain_text("0 of 2 verified", timeout=2000)
        playwright.expect(page.locator("#research-report")).to_be_hidden()
    market_feed.update(gap=None)
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-status")).to_contain_text("2 of 2 complete")


@pytest.mark.parametrize("width,offline", [(320, True), (1440, False)])
def test_research_plan_report_and_download(
    page: Any, market_feed: dict[str, Any], env: dict[str, Any], width: int, offline: bool,
) -> None:
    before = _snapshot(env["root"])
    market_feed["reuse_cache"] = True
    page.set_viewport_size({"width": width, "height": 900})
    page.locator("#research-open").click()
    playwright.expect(page.locator("#research-server-panel")).to_have_count(0)
    page.locator("#lab-capital").fill("250000")
    page.locator("#lab-offline").set_checked(offline)
    page.locator("#research-second").select_option("rsi_reversion")
    playwright.expect(page.locator("#research-preview")).to_contain_text("250000")
    assert_no_page_overflow(page)
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-status")).to_contain_text("2 of 2 complete")
    report = page.locator("#research-report")
    playwright.expect(report).to_contain_text("Synthetic sample" if offline else "Yahoo daily prices")
    playwright.expect(report).to_contain_text("Max drawdown")
    benchmark_labels = (
        "Synthetic Preview / Synthetic Preview" if offline else "Live Market Data / Live Market Data · 15m Cache"
    )
    playwright.expect(report.get_by_text("Benchmark sources:", exact=False)).to_contain_text(
        f"Benchmark sources: {benchmark_labels}.",
    )
    report.locator("summary").click()
    assert_no_page_overflow(page)
    with page.expect_download() as download:
        page.locator("#research-download").click()
    a, b = json.loads(download.value.path().read_text(encoding="utf-8"))["runs"]
    assert a["params"]["strategy"] != b["params"]["strategy"] == "rsi_reversion"
    assert a["params"] | {"strategy": "rsi_reversion"} == b["params"]
    assert a["params"]["capital"] == 250000 and a["params"]["benchmark"] == "^NSEI"
    for key in ("data_fingerprint", "benchmark_fingerprint", "start_date", "end_date"):
        assert a[key] and a[key] == b[key]
    assert a["metrics"]["benchmark_return_pct"] == b["metrics"]["benchmark_return_pct"]
    assert a["data_fingerprint"] != a["benchmark_fingerprint"]
    assert a["cost_model"]["id"] == "india_delivery" and a["cost_model"]["slippage_bps"] == 15
    assert a["benchmark_covers_sessions"] is True and a["market"] == "IN"
    assert (a["benchmark_source"], b["benchmark_source"]) == (
        ("offline_fallback", "offline_fallback") if offline else ("live_yahoo", "cached_yahoo")
    )
    if not offline:
        assert a["instrument"]["exchange"] == "NSI" and a["benchmark_instrument"]["symbol"] == "^NSEI"
    assert page.evaluate("localStorage.getItem('trading-desk.lab.runs.v1')") is None
    assert _snapshot(env["root"]) == before


def test_research_cancel_partial_failure_and_retry(page: Any) -> None:
    page.locator("#research-open").click()
    page.locator("#lab-offline").check()
    run, status = page.locator("#research-run"), page.locator("#research-status")
    page.locator("#research-second").select_option("mtf_regime_momentum")
    run.click()
    playwright.expect(status).to_contain_text("two different")
    page.locator("#research-second").select_option("dual_ema")
    page.route("**/api/lab/run?*", lambda route: None)
    run.click()
    playwright.expect(status).to_contain_text("Running 1 of 2")
    page.locator("#research-cancel").click()
    playwright.expect(status).to_contain_text("Cancelled")
    page.unroute("**/api/lab/run?*")
    pattern = "**/api/lab/run?*strategy=dual_ema*"
    page.route(pattern, lambda route: route.fulfill(status=503, json={"error": "Feed unavailable"}))
    run.click()
    playwright.expect(status).to_contain_text("Feed unavailable 1 of 2 verified")
    playwright.expect(page.locator("#research-report")).to_be_hidden()
    page.unroute(pattern)
    run.click()
    playwright.expect(status).to_contain_text("2 of 2 complete")
    page.evaluate("""() => {
        const fetchRun = window.fetch;
        window.fetch = async (...args) => {
            const response = await fetchRun(...args);
            const result = await response.json();
            if (result.strategy.id === 'dual_ema') result.benchmark_fingerprint = 'a'.repeat(64);
            return Response.json(result);
        };
    }""")
    run.click()
    playwright.expect(status).to_contain_text("Not like-for-like: benchmark_fingerprint")
    playwright.expect(page.locator("#research-report")).to_be_hidden()


@pytest.mark.parametrize("benchmark,gap", [("AUTO", False), ("AUTO", True), ("NONE", False)])
def test_research_rejects_post_warmup_placeholder_before_simulation(
    page: Any, client: Any, market_feed: dict[str, Any], monkeypatch: pytest.MonkeyPatch, benchmark: str, gap: bool,
) -> None:
    market_feed.update(placeholder=True, gap="^NSEI" if gap else None)
    day = lab.generate_offline_series("RELIANCE.NS", "2y", end_day=date(2026, 12, 15)).index[61].date()

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A bad ticker must not reach strategy simulation")

    monkeypatch.setattr(lab, "compute_target_weights", forbidden)
    response = client.get("/api/lab/run", params={
        "symbol": "RELIANCE.NS", "strategy": "dual_ema", "fast_window": 20, "slow_window": 60,
        "stop_loss_pct": 0, "take_profit_pct": 0, "position_size_pct": 95,
        "cost_mode": "india_delivery", "benchmark": benchmark,
    })
    assert response.status_code == 400
    error = response.json()
    assert not error["ok"] and set(error) == {"ok", "error"} and day.isoformat() in error["error"]

    page.locator("#lab-adv-details summary").click()
    page.locator("#lab-bench").select_option(benchmark)
    page.locator("#lab-strategy").select_option("dual_ema")
    page.locator("[name=stop_loss_pct]").fill("0")
    page.locator("[name=take_profit_pct]").fill("0")
    page.locator("#research-open").click()
    page.locator("#research-second").select_option("rsi_reversion")
    page.locator("#research-run").click()
    status = page.locator("#research-status")
    playwright.expect(status).to_contain_text(day.isoformat())
    playwright.expect(status).to_contain_text("0 of 2 verified")
    for selector in ("#research-report", "#research-download", "#research-no-benchmark"):
        playwright.expect(page.locator(selector)).to_be_hidden()


def test_research_explicit_recovery_preserves_all_rows(page: Any, market_feed: dict[str, Any]) -> None:
    market_feed["gap"] = "^NSEI"
    day = lab.generate_offline_series("^NSEI", "2y", end_day=date(2026, 12, 15)).index[10].date()
    page.locator("#research-open").click()
    run = page.locator("#research-run")
    run.click()
    playwright.expect(page.locator("#research-no-benchmark")).to_be_visible()
    playwright.expect(page.locator("#research-status")).to_contain_text(day.isoformat())
    playwright.expect(page.locator("#research-report")).to_be_hidden()
    assert sorted(market_feed["calls"]) == ["RELIANCE.NS", "^NSEI"]
    market_feed["calls"].clear()
    page.locator("#research-no-benchmark").click()
    playwright.expect(page.locator("#research-preview")).to_contain_text("No benchmark")
    page.locator("#lab-bench").evaluate("el => el.value = 'AUTO'")
    run.click()
    playwright.expect(page.locator("#research-status")).to_contain_text("Settings changed")
    assert not market_feed["calls"]
    page.locator("#lab-bench").select_option("NONE", force=True)
    run.click()
    playwright.expect(page.locator("#research-report")).to_contain_text("No benchmark")
    assert market_feed["calls"] == ["RELIANCE.NS"] * 2
    assert "Net minus benchmark" not in page.locator("#research-output table").inner_text()
    with page.expect_download() as dl:
        page.locator("#research-download").click()
    report = json.loads(dl.value.path().read_text("utf-8"))
    assert "No benchmark" in report["summary"] and "^NSEI" not in str(report)
    for result in report["runs"]:
        assert result["params"]["benchmark"] == "NONE" and result["sessions"] == 504
        assert result["flat_zero_volume_dates"] == []
        for key in ("benchmark", "benchmark_source", "benchmark_instrument", "benchmark_fingerprint",
                    "benchmark_covers_sessions", "benchmark_missing_dates"):
            assert result[key] is None
        assert result["metrics"]["benchmark_return_pct"] is result["metrics"]["excess_return_pct"] is None
    market_feed.update(gap=None, intraday=True)
    page.locator("#lab-bench").select_option("AUTO", force=True)
    run.click()
    playwright.expect(page.locator("#research-report")).to_contain_text("Provisional benchmark prices")
    for result in json.loads(page.locator("#research-output pre").text_content())["runs"]:
        assert result["benchmark_covers_sessions"] and result["benchmark_missing_dates"] == []
        assert result["provisional_date"] == result["benchmark_provisional_date"] == result["end_date"]
    market_feed["calls"].clear()
    page.locator("#lab-capital").evaluate("el => el.value = '0'")
    run.click()
    playwright.expect(page.locator("#research-status")).to_contain_text("Correct the highlighted settings")
    for selector in ("#research-report", "#research-download", "#research-no-benchmark"):
        playwright.expect(page.locator(selector)).to_be_hidden()
    playwright.expect(page.locator("#research-output")).to_be_empty()
    assert not market_feed["calls"]


def test_research_rejects_incomplete_benchmark(page: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    original = lab.fetch_daily_bars

    def fetch(symbol: str, *args: Any, **kwargs: Any) -> lab.SeriesResult:
        result = original(symbol, *args, **kwargs)
        if symbol == "^NSEI":
            return lab.SeriesResult(symbol, result.frame.iloc[1:], result.source, result.badge)
        return result

    monkeypatch.setattr(lab, "fetch_daily_bars", fetch)
    page.locator("#research-open").click()
    page.locator("#lab-offline").check()
    page.locator("#research-run").click()
    playwright.expect(page.locator("#research-status")).to_contain_text("benchmark covering every session")
    playwright.expect(page.locator("#research-report")).to_be_hidden()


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
