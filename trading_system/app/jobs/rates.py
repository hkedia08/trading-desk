"""Monthly ``rate_staleness`` job: alert when hand-maintained rates need a human re-check.

Cost, tax and regulatory rates cannot be fetched reliably, so they live in the dated registry
``trading_system/reference/rates.toml``. This job NEVER changes a value; it only alerts:

* **Overdue**: an entry's ``verified_on`` is older than its ``max_age_months`` (WARNING).
* **Source changed**: each distinct ``source_urls`` page is fetched politely (one request per URL,
  sequential, ~1 s apart, 20 s timeout, descriptive User-Agent), normalised (tags, scripts,
  punctuation and date/time-like volatile tokens removed) and SHA-256 hashed. A hash different from the one stored
  in ``<state_dir>/reference/source_hashes.json`` raises a WARNING naming the rates to review.
  The first sight of a URL only records a baseline.
* **Unreachable source**: fetch failures are counted; after ``FAILURE_ALERT_THRESHOLD``
  consecutive failures a WARNING is raised. Failures never crash the job.

See docs/reference-rates.md for the review workflow.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from trading_system.ops.killswitch import atomic_write_json
from trading_system.ops.maintenance import JobContext, MaintenanceJob, register
from trading_system.reference import RateEntry, RateRegistry, load_rates

log = logging.getLogger("trading_system.app.jobs.rates")

JOB_NAME = "rate_staleness"
INTERVAL = timedelta(days=30)
REQUEST_TIMEOUT_SECONDS = 20.0
REQUEST_SPACING_SECONDS = 1.0
FAILURE_ALERT_THRESHOLD = 3
USER_AGENT = (
    "trading-system-rate-monitor/1.0 (personal paper-trading reference-rate change check; "
    "one request per page per month; no scraping)"
)
HASHES_RELPATH = Path("reference") / "source_hashes.json"

FetchFn = Callable[[str], str]
SleepFn = Callable[[float], None]


def fetch_source(url: str) -> str:
    """Default fetcher: one polite GET; raises on network errors and non-2xx responses."""
    resp = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=True,
                        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*;q=0.5"})
    resp.raise_for_status()
    if "pdf" in resp.headers.get("Content-Type", "").lower():
        return resp.content.decode("latin-1")
    return resp.text


# --------------------------------------------------------------------------- normalisation

_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DROP_BLOCKS = re.compile(r"<(script|style|noscript|svg|template|iframe|head)\b.*?</\1\s*>", re.I | re.S)
_COMMENTS = re.compile(r"<!--.*?-->", re.S)
_TAGS = re.compile(r"<[^>]*>")
_VOLATILE = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[t ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:z|[+-]\d{2}:?\d{2})?)?\b"),
    re.compile(r"\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b"),
    re.compile(rf"\b(?:\d{{1,2}}(?:st|nd|rd|th)?\s+)?{_MONTHS}\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?\d{{4}}\b"),
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm|ist|et|est|edt|utc|gmt)?\b"),
    re.compile(r"(?:\u00a9|&copy;|copyright)\s*\d{4}(?:\s*[-\u2013]\s*\d{4})?"),
    re.compile(r"\b[0-9a-f]{16,}\b"),          # cache busters, nonces, build ids
)
# Separators/punctuation carry no rate information but flicker with empty placeholders ("Updated: ").
_PUNCTUATION = re.compile(r"[^\w\s%.,/$\u20b9-]+")
_WS = re.compile(r"\s+")


def normalise_text(raw: str) -> str:
    """Best-effort reduction of a page to its stable visible text."""
    text = _COMMENTS.sub(" ", raw)
    text = _DROP_BLOCKS.sub(" ", text)
    text = html.unescape(_TAGS.sub(" ", text)).lower()
    for pattern in _VOLATILE:
        text = pattern.sub(" ", text)
    text = _PUNCTUATION.sub(" ", text)
    return _WS.sub(" ", text).strip()


def content_hash(raw: str) -> str:
    return hashlib.sha256(normalise_text(raw).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- state

def hashes_path(state_dir: Path) -> Path:
    return state_dir / HASHES_RELPATH


def load_hashes(state_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(hashes_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    sources = data.get("sources") if isinstance(data, dict) else None
    return {str(k): dict(v) for k, v in sources.items() if isinstance(v, dict)} if isinstance(sources, dict) else {}


def save_hashes(state_dir: Path, sources: Mapping[str, Mapping[str, Any]]) -> None:
    atomic_write_json(hashes_path(state_dir), {"version": 1, "sources": {k: dict(v) for k, v in sources.items()}})


# --------------------------------------------------------------------------- checks

def _describe(entry: RateEntry) -> str:
    values = ", ".join(f"{k}={v}" for k, v in entry.values.items())
    flags = "".join([" [UNVERIFIED]" if not entry.verified else "",
                     " [informational; verify with CA/broker]" if entry.informational else ""])
    return f"{entry.id} ({values} {entry.unit}){flags}"


def check_staleness(registry: RateRegistry, today: date, alerts: Any) -> dict[str, Any]:
    stale = registry.stale(today)
    unverified = [e.id for e in registry.unverified()]
    if stale:
        lines = [f"- {_describe(e)}: verified {e.verified_on}, review was due {e.review_due} "
                 f"(max {e.max_age_months} months); sources: {', '.join(e.urls) or 'n/a'}" for e in stale]
        body = ("These hand-maintained rates are overdue for re-verification. Values were NOT changed "
                "automatically. Check each source, update rates.toml if needed and bump verified_on "
                "(docs/reference-rates.md).\n" + "\n".join(lines))
        if unverified:
            body += "\nKnown UNVERIFIED estimates: " + ", ".join(unverified)
        alerts.maintenance("WARNING", f"{len(stale)} reference rate(s) overdue for review", body,
                           details={"stale": [e.id for e in stale], "unverified": unverified})
    return {"stale": [e.id for e in stale], "unverified": unverified}


def check_sources(registry: RateRegistry, state_dir: Path, now: datetime, alerts: Any, *,
                  fetch: FetchFn, sleep: SleepFn, failure_threshold: int = FAILURE_ALERT_THRESHOLD,
                  spacing_seconds: float = REQUEST_SPACING_SECONDS) -> dict[str, Any]:
    watched = registry.watched_sources()
    previous = load_hashes(state_dir)
    store: dict[str, dict[str, Any]] = {}
    baselined: list[str] = []
    unchanged: list[str] = []
    changed: list[str] = []
    failed: list[str] = []
    failure_alerts: list[str] = []
    failing_urls: list[str] = []
    stamp = now.isoformat()

    for index, (url, ids) in enumerate(watched.items()):
        if index:
            sleep(spacing_seconds)
        record = dict(previous.get(url, {}))
        record["url"], record["rate_ids"] = url, list(ids)
        try:
            digest = content_hash(fetch(url))
        except Exception as exc:  # never crash: a failed fetch is just reported
            failures = int(record.get("consecutive_failures", 0)) + 1
            record.update(status="error", consecutive_failures=failures, last_attempt_at=stamp,
                          last_error=f"{type(exc).__name__}: {exc}"[:300])
            failed.append(url)
            if failures >= failure_threshold:
                failing_urls.append(url)
                failure_alerts.append(f"- {url} ({failures} consecutive failures; last: {record['last_error']}); "
                                      f"rates: {', '.join(ids)}")
            log.info("rate source fetch failed (%s consecutive): %s: %s", failures, url, exc)
            store[url] = record
            continue
        old_hash = record.get("hash")
        record.update(status="ok", consecutive_failures=0, last_error=None, fetched_at=stamp, last_attempt_at=stamp)
        if not old_hash:
            record.update(hash=digest, baseline_at=stamp)
            baselined.append(url)
        elif old_hash == digest:
            unchanged.append(url)
        else:
            record.update(previous_hash=old_hash, hash=digest, changed_at=stamp)
            changed.append(url)
            entries = [registry[i] for i in ids]
            alerts.maintenance(
                "WARNING", f"Rate source page changed - review {', '.join(ids)}",
                f"The source page {url} changed since it was last checked "
                f"({previous.get(url, {}).get('fetched_at', 'unknown')}).\n"
                "Values were NOT changed automatically. Review these registry entries against the page, "
                "update trading_system/reference/rates.toml if a rate changed and bump verified_on:\n"
                + "\n".join(f"- {_describe(e)}; verified {e.verified_on}" for e in entries),
                details={"url": url, "rate_ids": list(ids), "old_hash": old_hash, "new_hash": digest})
        store[url] = record

    save_hashes(state_dir, store)   # URLs no longer cited by the registry are dropped
    if failure_alerts:
        alerts.maintenance(
            "WARNING", f"{len(failure_alerts)} rate source page(s) unreachable",
            "These source pages could not be fetched repeatedly (moved, blocked or offline). Check them "
            "manually and update source_urls in rates.toml if they moved. No values were changed.\n"
            + "\n".join(failure_alerts),
            details={"failing": failing_urls})
    return {"sources_checked": len(watched), "baselined": baselined, "unchanged": len(unchanged),
            "changed": changed, "failed": failed}


def run_rate_staleness(ctx: JobContext, *, registry: RateRegistry | None = None, fetch: FetchFn | None = None,
                       sleep: SleepFn | None = None, check_source_pages: bool = True,
                       failure_threshold: int = FAILURE_ALERT_THRESHOLD) -> dict[str, Any]:
    """Run both checks; returns a JSON-friendly summary. Never modifies the registry."""
    registry = registry or load_rates()
    summary: dict[str, Any] = {"rates": len(registry)}
    summary.update(check_staleness(registry, ctx.now.date(), ctx.alerts))
    if check_source_pages:
        summary.update(check_sources(registry, ctx.state_dir, ctx.now, ctx.alerts,
                                     fetch=fetch or fetch_source, sleep=sleep or time.sleep,
                                     failure_threshold=failure_threshold))
    return summary


def make_job(**kwargs: Any) -> MaintenanceJob:
    """Build the job with injected dependencies (tests); the registered job uses the defaults."""
    def run(ctx: JobContext) -> dict[str, Any]:
        # Resolved at call time so tests can monkeypatch ``fetch_source``.
        opts = {"fetch": fetch_source, **kwargs}
        return run_rate_staleness(ctx, **opts)

    return MaintenanceJob(
        name=JOB_NAME, interval=INTERVAL, func=run,
        description="Alert when reference rates are overdue for review or their source pages changed "
                    "(never changes values)")


JOB = register(make_job())
