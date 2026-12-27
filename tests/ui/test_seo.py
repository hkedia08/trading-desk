"""Canonical public discovery and inert, escaped SEO metadata."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from trading_system.ui.app import CSP, HERE, PUBLIC_DEMO_ORIGIN, create_app


class Head(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.meta: dict[str, str] = {}
        self.canonicals: list[str] = []
        self.title = ""
        self.schemas: list[str] = []
        self._tag = ""
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "meta":
            self.meta[str(values.get("name") or values.get("property"))] = values.get("content") or ""
        if tag == "link" and values.get("rel") == "canonical":
            self.canonicals.append(values.get("href") or "")
        self._tag = tag if tag == "title" else ""
        if tag == "script" and values.get("type") == "application/ld+json":
            self._tag = "schema"
            self.schemas.append("")

    def handle_endtag(self, tag: str) -> None:
        self._tag = ""

    def handle_data(self, data: str) -> None:
        if self._tag == "title":
            self.title += data
        elif self._tag == "schema":
            self.schemas[-1] += data


@pytest.fixture(autouse=True)
def clear_seo_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("GOOGLE_SITE_VERIFICATION", raising=False)


def test_robots_and_sitemap_are_canonical_utf8_and_indexable_only(client: Any) -> None:
    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert robots.headers["content-type"] == "text/plain; charset=utf-8"
    assert robots.text == (
        "User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /healthz\n"
        f"Sitemap: {PUBLIC_DEMO_ORIGIN}/sitemap.xml\n"
    )
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert sitemap.headers["content-type"] == "application/xml; charset=utf-8"
    root = ET.fromstring(sitemap.content)  # noqa: S314 - trusted in-process app output
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    assert root.tag == f"{ns}urlset"
    expected_entries = (
        ("/", ("holdings.html", "base.html"), "1.0"),
        ("/lab", ("lab.html", "base.html"), "0.9"),
        ("/pricing", ("pricing.html", "_public.html"), "0.7"),
        ("/privacy", ("privacy.html", "_public.html"), "0.5"),
        ("/terms", ("terms.html", "_public.html"), "0.5"),
    )
    assert len(root) == len(expected_entries)
    for node, (path, files, priority) in zip(root, expected_entries, strict=True):
        assert node.findtext(f"{ns}loc") == PUBLIC_DEMO_ORIGIN + path
        assert node.findtext(f"{ns}changefreq") == "weekly"
        assert node.findtext(f"{ns}priority") == priority
        modified = max((HERE / "templates" / name).stat().st_mtime for name in files)
        assert node.findtext(f"{ns}lastmod") == datetime.fromtimestamp(modified, UTC).strftime("%Y-%m-%d")
        assert "noindex" not in Head(client.get(path).text).meta.get("robots", "")
    assert Head(client.get("/paper").text).meta["robots"] == "noindex, follow"


@pytest.mark.parametrize(("path", "title"), [
    ("/", "Trading Desk \u2014 Free Private Portfolio Analyzer for Broker Holdings CSV"),
    ("/lab", "Backtest Lab \u00b7 Trading Desk \u2014 NSE 2026 Statutory Costs & Monte Carlo"),
])
def test_page_head_and_json_ld(client: Any, path: str, title: str) -> None:
    response = client.get(path + "?tracking=ignored")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == CSP
    head = Head(response.text)
    assert head.title == title
    assert head.canonicals == [PUBLIC_DEMO_ORIGIN + path]
    assert head.meta["og:url"] == head.canonicals[0]
    assert head.meta["og:title"] == head.meta["twitter:title"] == title
    assert head.meta["description"] == head.meta["og:description"] == head.meta["twitter:description"]
    assert len(head.meta["description"]) > 60
    assert head.meta["og:image"] == head.meta["twitter:image"] == PUBLIC_DEMO_ORIGIN + "/og-image.svg"
    assert head.meta["twitter:card"] == "summary_large_image"
    assert "google-site-verification" not in head.meta
    assert len(head.schemas) == 1
    schema = json.loads(head.schemas[0])
    assert schema == {
        "@context": "https://schema.org", "@type": "WebApplication", "name": "Trading Desk",
        "url": PUBLIC_DEMO_ORIGIN + "/", "applicationCategory": "FinanceApplication",
        "operatingSystem": "Web", "description": head.meta["description"],
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "author": {"@type": "Person", "name": "Harsh Kedia"},
        "codeRepository": "https://github.com/hkedia08/trading-desk",
        "license": "https://opensource.org/licenses/MIT",
    }


def test_unconfigured_deployment_canonicalizes_to_current_guest_demo_not_request_host(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    demo = "https://paper-trading-demo-pink.vercel.app"
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_URL", "preview-abc.vercel.app")
    app = create_app(env["cfg"], allowed_hosts=["*"])
    with TestClient(app, base_url="https://preview-abc.vercel.app") as client:
        response = client.get("/lab", headers={"host": "spoofed.example", "x-forwarded-host": "spoofed.example"})
        head = Head(response.text)
        assert head.canonicals == [demo + "/lab"]
        assert head.meta["og:url"] == demo + "/lab"
        assert head.meta["og:image"] == demo + "/og-image.svg"
        assert json.loads(head.schemas[0])["url"] == demo + "/"
        assert f"Sitemap: {demo}/sitemap.xml\n" in client.get("/robots.txt").text
        assert f"<loc>{demo}/lab</loc>" in client.get("/sitemap.xml").text
        assert "azurecontainerapps.io" not in response.text.split("</head>")[0]


@pytest.mark.parametrize("origin", ["https://canonical.example", "http://localhost:8787"])
def test_env_override_consolidates_mirrors_and_escapes_verification(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, origin: str,
) -> None:
    token = 'token"><script>alert("x")</script>&\''
    monkeypatch.setenv("PUBLIC_BASE_URL", origin + "///")
    monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", token)
    app = create_app(env["cfg"], allowed_hosts=["mirror.example"])
    with TestClient(app, base_url="https://mirror.example") as client:
        for path in ("/", "/lab"):
            response = client.get(path, headers={"x-forwarded-host": "spoofed.example"})
            head = Head(response.text)
            assert head.canonicals == [origin + path]
            assert head.meta["og:url"] == origin + path
            assert head.meta["og:image"] == origin + "/og-image.svg"
            assert json.loads(head.schemas[0])["url"] == origin + "/"
            assert head.meta["google-site-verification"] == token
            assert token not in response.text
            assert "<script>alert" not in response.text
        assert f"Sitemap: {origin}/sitemap.xml\n" in client.get("/robots.txt").text
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        sitemap = ET.fromstring(client.get("/sitemap.xml").content)  # noqa: S314 - trusted in-process app output
        assert [node.findtext(f"{ns}loc") for node in sitemap] == [
            origin + "/", origin + "/lab", origin + "/pricing", origin + "/privacy", origin + "/terms",
        ]


@pytest.mark.parametrize("value", [
    "", "/relative", "//example.com", "javascript:alert(1)", "file:///tmp/site",
    "https://", "https://example.com/path", "https://example.com?x=1", "https://example.com#fragment",
    "https://user:secret@example.com", "https://@example.com", "https://example.com:bad",
    "https://example.com:0", "https://[broken", "https://example.com\\evil", "https://example.com\r\nInjected: x",
    " https://example.com", 'https://example.com"><script>', "https://example.com?", "https://example.com#",
])
def test_invalid_public_base_url_fails_safely(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, value: str,
) -> None:
    monkeypatch.setenv("PUBLIC_BASE_URL", value)
    with pytest.raises(ValueError) as exc:
        create_app(env["cfg"])
    assert str(exc.value) == (
        "PUBLIC_BASE_URL must be an absolute http(s) origin without credentials, path, query or fragment"
    )


def test_social_image_is_self_hosted_svg_without_external_resources(client: Any) -> None:
    response = client.get("/og-image.svg")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    svg = ET.fromstring(response.content)  # noqa: S314 - repository-owned static SVG
    assert svg.tag == "{http://www.w3.org/2000/svg}svg"
    assert (svg.attrib["width"], svg.attrib["height"]) == ("1200", "630")
    assert "LIVE DATA" not in response.text
    assert "ILLUSTRATION ONLY" in response.text
    assert not any(key in ("href", "{http://www.w3.org/1999/xlink}href") for node in svg.iter() for key in node.attrib)
    assert "<script" not in response.text and "@import" not in response.text
    assert client.get("/static/og-image.svg").content == response.content
