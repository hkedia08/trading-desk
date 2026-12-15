"""Generated fixtures only: private actual-holdings import, review, export and clear."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from .test_ui_dashboard import snapshot

playwright = pytest.importorskip("playwright.sync_api")
CANONICAL = b"symbol,quantity,average_price,last_price\r\nRELIANCE,10,100.1,110.2\r\nTCS,5,50,40\r\n"


@pytest.fixture
def holdings_page(client: Any):
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()
        errors: list[str] = []
        requests: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.url))

        def serve(route: Any) -> None:
            request = route.request
            assert request.method == "GET" and not request.post_data
            url = urlsplit(request.url)
            assert url.netloc == "127.0.0.1"
            response = client.get(url.path + ("?" + url.query if url.query else ""))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/")
        page.wait_for_load_state("networkidle")
        yield page, requests
        browser.close()
        assert not errors


def load_file(page: Any, content: bytes, *, currency: str = "INR") -> None:
    page.locator("#holdings-file").set_input_files({
        "name": "private-generated-fixture.csv", "mimeType": "text/csv", "buffer": content,
    })
    playwright.expect(page.locator("#holdings-mapping")).to_be_visible()
    page.locator("#holdings-currency").select_option(currency)
    page.locator("#holdings-asof").fill("2026-01-02")
    page.locator("#holdings-confirm").check()


@pytest.mark.parametrize("viewport", [{"width": 390, "height": 844}, {"width": 1440, "height": 1000}])
def test_actual_holdings_private_review_export_clear_reload(
    holdings_page: Any, env: dict[str, Any], viewport: dict[str, int],
) -> None:
    page, requests = holdings_page
    before = snapshot(env["root"])
    page.set_viewport_size(viewport)
    assert page.locator(".paper-flag").count() == 0
    assert page.locator("#holdings-rows tr").count() == 0
    assert not page.locator("script[src$='app.js'],script[src$='theme.js']").count()
    initial_requests = list(requests)
    page.evaluate("""() => {
        for (const name of ['localStorage', 'sessionStorage', 'indexedDB']) {
            Object.defineProperty(window, name, {get() { throw new Error('Forbidden persistence: ' + name); }});
        }
        window.fetch = () => { throw new Error('Forbidden fetch'); };
        XMLHttpRequest.prototype.send = () => { throw new Error('Forbidden XHR'); };
        navigator.sendBeacon = () => { throw new Error('Forbidden analytics'); };
    }""")
    load_file(page, b"\xef\xbb\xbfInstrument,Qty.,Avg. cost,LTP\nreliance,10,100.10,110.20\nTCS,5,50,40")
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-results")).to_be_visible()
    playwright.expect(page.locator("#holdings-invested")).to_have_text("\u20b91,251.00")
    playwright.expect(page.locator("#holdings-value")).to_have_text("\u20b91,302.00")
    playwright.expect(page.locator("#holdings-pnl")).to_have_text("\u20b951.00")
    playwright.expect(page.locator("#holdings-largest")).to_contain_text("RELIANCE at 84.64%")
    playwright.expect(page.locator("#holdings-provenance")).to_contain_text("2026-01-02 (user supplied, not verified)")
    playwright.expect(page.locator("#holdings-rows tr")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert page.locator("#holdings-table").evaluate("el => el.closest('.tbl-wrap') !== null")
    # Keyboard shortcuts and refresh controls from the paper desk must not erase or submit this file.
    page.keyboard.press("r")
    page.keyboard.press("1")
    playwright.expect(page.locator("#holdings-results")).to_be_visible()
    with page.expect_download() as downloaded:
        page.locator("#holdings-export").click()
    download = downloaded.value
    assert download.suggested_filename == "holdings-INR-2026-01-02.csv"
    assert Path(download.path()).read_bytes() == CANONICAL
    assert requests == initial_requests
    assert not page.context.cookies()
    assert "private-generated-fixture" not in page.url
    assert snapshot(env["root"]) == before
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(env["root"] / f"holdings-{viewport['width']}.png"), full_page=True)
    page.locator("#holdings-clear").click()
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    playwright.expect(page.locator("#holdings-file")).to_have_value("")
    playwright.expect(page.locator("#holdings-currency")).to_have_value("")
    playwright.expect(page.locator("#holdings-asof")).to_have_value("")
    playwright.expect(page.locator("#holdings-rows tr")).to_have_count(0)
    assert page.evaluate("!document.body.textContent.includes('RELIANCE')")
    load_file(page, CANONICAL, currency="USD")
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-value")).to_have_text("$1,302.00")
    page.reload()
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    playwright.expect(page.locator("#holdings-file")).to_have_value("")
    assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")


def test_bad_files_ambiguity_no_stale_totals_and_no_unsupported_partial_summary(holdings_page: Any) -> None:
    page, requests = holdings_page
    load_file(page, CANONICAL)
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-results")).to_be_visible()
    page.locator("#holdings-currency").select_option("USD")
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    playwright.expect(page.locator("#holdings-export")).to_be_disabled()
    assert not page.locator("#holdings-value").inner_text()
    load_file(page, CANONICAL + b"BROKEN,0,10,11\r\n")
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-error")).to_contain_text("Row 4: quantity: zero is unsupported")
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    playwright.expect(page.locator("#holdings-export")).to_be_disabled()
    load_file(page, b"Instrument,Qty.,Avg. cost,LTP,Current Price\nA,1,10,11,12")
    playwright.expect(page.locator("#holdings-file-status")).to_contain_text("Multiple matching columns")
    playwright.expect(page.locator("#holdings-last_price")).to_have_value("")
    page.locator("#holdings-last_price").select_option("4")
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-value")).to_have_text("\u20b912.00")
    load_file(page, b"symbol,quantity,average_price,last_price,Asset type\nA,1,10,11,option")
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-error")).to_contain_text("unsupported or missing asset type")
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    page.locator("#holdings-file").set_input_files({
        "name": "broken.csv", "mimeType": "text/csv", "buffer": b'symbol,quantity,average_price,last_price\n"A,1,10,11',
    })
    playwright.expect(page.locator("#holdings-error")).to_contain_text("Unclosed quoted CSV field")
    playwright.expect(page.locator("#holdings-mapping")).to_be_hidden()
    playwright.expect(page.locator("#holdings-review")).to_be_disabled()
    assert not any("private-generated-fixture" in url or "BROKEN" in url for url in requests)


@pytest.mark.parametrize("content", [
    b"symbol,quantity,average_price,last_price,Currency\nA,1,10,11,INR\nB,1,10,11,USD",
    b"symbol,quantity,average_price,last_price,Product\nA,1,10,11,MIS",
    b"symbol,quantity,average_price,last_price\nA,1,10,11\n a ,2,10,11",
    b"symbol,quantity,average_price,last_price\nA,1000000000000,2,2",
    b"symbol,quantity,average_price,last_price\nA,1,0.000000001,1",
    "symbol,quantity,average_price,last_price\n\u017fPY,1,10,11".encode(),
])
def test_mixed_unsupported_extreme_and_ambiguous_files_block_every_result(
    holdings_page: Any, content: bytes,
) -> None:
    page, _ = holdings_page
    load_file(page, content)
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-error")).to_be_visible()
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    playwright.expect(page.locator("#holdings-export")).to_be_disabled()
    playwright.expect(page.locator("#holdings-rows tr")).to_have_count(0)


def test_csv_header_and_cells_render_as_text_and_clear_wins_file_read_race(holdings_page: Any) -> None:
    page, _ = holdings_page
    page.locator("#holdings-file").set_input_files({
        "name": "<img src=x onerror=alert(1)>.csv", "mimeType": "text/csv",
        "buffer": b"symbol,quantity,average_price,last_price,<img src=x onerror=alert(1)>\nA,1,10,11,ignored",
    })
    playwright.expect(page.locator("#holdings-mapping")).to_be_visible()
    assert not page.locator("#holdings-mapping img").count()
    load_file(page, b'symbol,quantity,average_price,last_price\n"=HYPERLINK(1)",1,10,11')
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-error")).to_contain_text("unsupported or unsafe symbol")
    # A slow prior read cannot resurrect sensitive data after Clear.
    page.evaluate("""() => {
        File.prototype.arrayBuffer = () => new Promise(resolve => {
            window.finishOldRead = () => resolve(new TextEncoder().encode(
                'symbol,quantity,average_price,last_price\\nSTALE,1,10,11').buffer);
        });
    }""")
    page.locator("#holdings-file").set_input_files({
        "name": "slow.csv", "mimeType": "text/csv", "buffer": CANONICAL,
    })
    page.locator("#holdings-clear").click()
    page.evaluate("window.finishOldRead()")
    playwright.expect(page.locator("#holdings-mapping")).to_be_hidden()
    playwright.expect(page.locator("#holdings-review")).to_be_disabled()
    assert "STALE" not in page.locator("body").inner_text()


def test_invalid_encoding_file_limits_download_failure_and_leaving_resets(holdings_page: Any) -> None:
    page, _ = holdings_page
    for name, content, message in (
        ("bad.csv", b"\xff\xfe\x00", "Export a UTF-8"),
        ("too-big.csv", b"x" * 1048577, "exceeds the 1 MiB"),
        ("not-a-csv.xlsx", CANONICAL, "Choose a .csv file"),
    ):
        page.locator("#holdings-file").set_input_files({
            "name": name, "mimeType": "application/octet-stream", "buffer": content,
        })
        playwright.expect(page.locator("#holdings-error")).to_contain_text(message)
        playwright.expect(page.locator("#holdings-review")).to_be_disabled()
        playwright.expect(page.locator("#holdings-export")).to_be_disabled()
        playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    load_file(page, CANONICAL)
    page.locator("#holdings-review").click()
    page.evaluate("() => { URL.createObjectURL = () => { throw new Error('test download failure'); }; }")
    page.locator("#holdings-export").click()
    playwright.expect(page.locator("#holdings-error")).to_contain_text("Download failed")
    playwright.expect(page.locator("#holdings-results")).to_be_visible()
    page.locator(".tabs a[href='/paper']").click()
    playwright.expect(page.locator(".paper-flag")).to_be_visible()
    page.go_back()
    playwright.expect(page.locator("#holdings-results")).to_be_hidden()
    playwright.expect(page.locator("#holdings-file")).to_have_value("")
    playwright.expect(page.locator("#holdings-rows tr")).to_have_count(0)


def test_stale_file_read_failure_cannot_discard_a_new_import(holdings_page: Any) -> None:
    page, _ = holdings_page
    page.evaluate("""() => {
        const original = File.prototype.arrayBuffer;
        File.prototype.arrayBuffer = function () {
            if (this.name === 'slow.csv') {
                return new Promise((resolve, reject) => {
                    window.failOldRead = () => reject(new Error('stale failure'));
                });
            }
            return original.call(this);
        };
    }""")
    page.locator("#holdings-file").set_input_files({
        "name": "slow.csv", "mimeType": "text/csv", "buffer": CANONICAL,
    })
    load_file(page, CANONICAL)
    page.evaluate("window.failOldRead()")
    page.locator("#holdings-review").click()
    playwright.expect(page.locator("#holdings-results")).to_be_visible()
    playwright.expect(page.locator("#holdings-error")).to_be_hidden()
    playwright.expect(page.locator("#holdings-value")).to_have_text("\u20b91,302.00")


def test_holdings_home_and_api_do_not_read_paper_builders(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_system.ui.pages import Pages

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("The holdings home must not read the paper desk or its status chrome")

    monkeypatch.setattr(Pages, "overview", forbidden)
    monkeypatch.setattr(Pages, "chrome", forbidden)
    response = client.get("/")
    assert response.status_code == 200 and "YOUR ACTUAL HOLDINGS" in response.text
    assert "NIFTYBEES" not in response.text and "paper_broker" not in response.text
    assert client.get("/api/holdings").json() == {
        "browser_only": True, "read_only": True, "charts": {}, "chrome": {}, "issues": [],
    }
