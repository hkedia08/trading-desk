"""Rate registry loading/validation and the monthly ``rate_staleness`` maintenance job (offline)."""

import hashlib
import importlib
import json
import pkgutil
import tomllib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import ClassVar

import pytest

from trading_system.ops.maintenance import JOBS, JobContext, run_due_jobs
from trading_system.ops.notify import AlertManager, MemoryNotifier
from trading_system.reference import (
    RateRegistry,
    RateRegistryError,
    add_months,
    load_rates,
    parse_rates,
)
from trading_system.risk.lrs import LRSConfig

rates_job = importlib.import_module("trading_system.app.jobs.rates")

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)


def _registry_bytes() -> bytes:
    return resources.files("trading_system.reference").joinpath("rates.toml").read_bytes()


def _entry(**over):
    base = {
        "id": "x.rate", "category": "cost", "value": "0.1", "unit": "fraction",
        "effective_from": "unknown", "verified_on": date(2026, 1, 15), "source_urls": ["https://example.com/a"],
        "notes": "n",
    }
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


def _doc(*entries):
    return {"schema_version": 1, "rates": list(entries)}


# --------------------------------------------------------------------------- registry


def test_packaged_registry_loads_and_covers_required_rates():
    reg = load_rates()
    assert reg is load_rates()  # cached
    required = {
        "india.brokerage.delivery", "india.stt.stock", "india.stt.equity_etf_sell", "india.stamp_duty.buy",
        "india.exchange_txn", "india.sebi_fee", "india.ipft", "india.gst", "india.dp_charge",
        "india.dp_charge.liquidbees", "us.commission", "us.sec_section31_fee", "us.finra_taf", "slippage.india",
        "slippage.us", "risk.fee_estimate.in", "risk.fee_estimate.us", "lrs.annual_limit_usd",
        "tcs.lrs_investment", "tax.india.listed_equity_capital_gains", "tax.india.foreign_shares_ltcg_holding",
        "sebi.retail_algo.orders_per_second",
    }
    assert required <= {e.id for e in reg}
    for e in reg:
        assert all(u.startswith("https://") for u in e.urls)
        assert e.verified_on <= NOW.date()
        if e.category in ("tax", "regulatory"):
            assert e.informational and e.max_age_months == 12
            assert "verify with" in e.notes.lower()
        if e.category == "cost":
            assert e.max_age_months == 6 and e.urls


def test_informational_tax_and_regulatory_values():
    reg = load_rates()
    cg = reg["tax.india.listed_equity_capital_gains"]
    assert (cg.get("stcg_rate"), cg.get("ltcg_rate"), cg.get("ltcg_exemption_inr")) == (
        Decimal("0.20"), Decimal("0.125"), Decimal("125000"))
    assert cg.effective_from == date(2024, 7, 23)
    assert reg.value("tax.india.foreign_shares_ltcg_holding", "holding_months") == 24
    algo = reg["sebi.retail_algo.orders_per_second"]
    assert algo.value == 10 and algo.effective_from == date(2025, 8, 1)
    tcs = reg["tcs.lrs_investment"]
    assert not tcs.verified and [e.id for e in reg.unverified()] == ["tcs.lrs_investment"]


def test_registry_mirrors_lrs_config_defaults():
    reg, cfg = load_rates(), LRSConfig()
    assert reg.value("lrs.annual_limit_usd") == cfg.annual_limit_usd
    assert reg.value("tcs.lrs_investment", "threshold_inr") == cfg.tcs_threshold_inr
    assert reg.value("tcs.lrs_investment", "rate") == cfg.default_tcs_rate == cfg.tcs_rates["investment"]
    assert cfg.tcs_rates_verified is reg["tcs.lrs_investment"].verified is False


@pytest.mark.parametrize(("market", "rate_id"), [("IN", "risk.fee_estimate.in"), ("US", "risk.fee_estimate.us")])
def test_registry_mirrors_risk_engine_fee_estimates(market, rate_id):
    text = resources.files("trading_system.app").joinpath(f"config/risk_{market.lower()}.toml").read_text("utf-8")
    fees = tomllib.loads(text)["markets"][market]["fees"]
    assert {k: Decimal(v) for k, v in fees.items()} == dict(load_rates()[rate_id].values)


def test_value_accessors():
    reg = load_rates()
    assert reg.value("india.stt.stock") == Decimal("0.001")
    with pytest.raises(KeyError, match="named values"):
        _ = reg["us.finra_taf"].value
    with pytest.raises(KeyError, match="no value"):
        reg.value("us.finra_taf", "nope")
    with pytest.raises(KeyError, match="unknown rate id"):
        reg["nope"]


def test_load_from_explicit_path(tmp_path):
    p = tmp_path / "r.toml"
    p.write_text('schema_version = 1\n[[rates]]\nid = "a.b"\ncategory = "assumption"\nvalues = { x = "1" }\n'
                 'unit = "u"\neffective_from = 2024-01-01\nverified_on = "2026-01-01"\nsource_urls = []\nnotes = "n"\n',
                 encoding="utf-8")
    reg = load_rates(p)
    e = reg["a.b"]
    assert e.effective_from == date(2024, 1, 1) and e.verified_on == date(2026, 1, 1)
    assert e.max_age_months == 6 and e.get("x") == 1
    p.write_text("not = [toml", encoding="utf-8")
    with pytest.raises(RateRegistryError, match="invalid TOML"):
        load_rates(p)


@pytest.mark.parametrize(("doc", "message"), [
    (_doc(_entry(), _entry()), "duplicate rate id"),
    (_doc(_entry(verified_on="2026-13-01")), "verified_on"),
    (_doc(_entry(effective_from="soon")), "effective_from"),
    (_doc(_entry(source_urls=["http://example.com"])), "not an https URL"),
    (_doc(_entry(reference_urls=["ftp://example.com"])), "not an https URL"),
    (_doc(_entry(value=0.1)), "decimal string or integer"),
    (_doc(_entry(value="abc")), "not numeric"),
    (_doc(_entry(value="NaN")), "not finite"),
    (_doc(_entry(value=None)), "exactly one of"),
    (_doc(_entry(values={"a": "1"})), "exactly one of"),
    (_doc(_entry(value=None, values={})), "non-empty table"),
    (_doc(_entry(category="fee")), "category"),
    (_doc(_entry(colour="red")), "unknown keys"),
    (_doc(_entry(notes=None)), "missing keys"),
    (_doc(_entry(id="Bad Id")), "dotted lowercase"),
    (_doc(_entry(max_age_months=0)), "max_age_months"),
    (_doc(_entry(source_urls=[])), "at least one source"),
    (_doc(_entry(verified="yes")), "true/false"),
    ({"schema_version": 2, "rates": [_entry()]}, "schema_version"),
    ({"schema_version": 1, "rates": []}, "non-empty"),
    ({"schema_version": 1, "rates": [_entry()], "extra": 1}, "unknown top-level"),
])
def test_validation_rejects_bad_registries(doc, message):
    with pytest.raises(RateRegistryError, match=message):
        parse_rates(doc)


def test_defaults_and_assumption_without_sources():
    reg = parse_rates(_doc(_entry(category="tax", id="t.x"), _entry(category="assumption", id="a.x", source_urls=[]),
                           _entry(id="i.x", value=5)))
    assert reg["t.x"].max_age_months == 12
    assert reg["a.x"].max_age_months == 6
    assert reg["i.x"].value == Decimal(5)


def test_add_months_clamps():
    assert add_months(date(2026, 8, 31), 6) == date(2027, 2, 28)
    assert add_months(date(2026, 11, 7), 12) == date(2027, 11, 7)
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)


def test_staleness_with_fake_today():
    reg = load_rates()
    assert reg.stale(date(2026, 11, 7)) == []
    assert reg.stale(date(2027, 5, 7)) == []                     # due date itself is not stale
    stale_mid = {e.id for e in reg.stale(date(2027, 5, 8))}
    assert stale_mid == {e.id for e in reg if e.max_age_months == 6}
    assert {e.id for e in reg.stale(date(2027, 11, 8))} == {e.id for e in reg}


# --------------------------------------------------------------------------- normalisation


def test_normalise_strips_markup_and_volatile_tokens():
    a = ("<html><head><title>x</title><script>var t=1730000000;</script></head><body><p>STT&nbsp;0.1%</p>"
         "<!-- build 2026-11-07 --><footer>Updated 7 Nov 2026 10:30 IST &copy; 2026 nonce=0123456789abcdef01</footer>"
         "</body></html>")
    b = ("<html><body>\n<p>STT  0.1%</p><footer>Updated November 9, 2026 11:45 IST &copy; 2027 "
         "nonce=fedcba98765432100f</footer><style>p{}</style></body></html>")
    assert rates_job.normalise_text(a) == rates_job.normalise_text(b)
    assert rates_job.content_hash(a) == rates_job.content_hash(b)
    assert rates_job.content_hash(a) != rates_job.content_hash(a.replace("0.1%", "0.2%"))
    assert "<" not in rates_job.normalise_text(a)
    assert rates_job.content_hash("<p>Updated: </p><p>STT 0.1%</p>") == rates_job.content_hash("Updated STT 0.1%")
    assert "0.1%" in rates_job.normalise_text("<td>0.1%</td>")
    assert "rs.13.50" in rates_job.normalise_text("Rs.13.50")


# --------------------------------------------------------------------------- job


class FakeFetcher:
    def __init__(self, pages: dict[str, str] | None = None, default: str = "<p>rate page v1</p>") -> None:
        self.pages = dict(pages or {})
        self.default = default
        self.fail: set[str] = set()
        self.calls: list[str] = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        if url in self.fail:
            raise ConnectionError("boom")
        return self.pages.get(url, f"{self.default} {url}")


def _ctx(tmp_path: Path, now: datetime = NOW):
    notifier = MemoryNotifier()
    ctx = JobContext(settings=None, alerts=AlertManager(notifier, environment="test"), now=now,
                     state_dir=tmp_path)
    return ctx, notifier


def _run(ctx, fetch, sleeps=None, **kw):
    sleeps = [] if sleeps is None else sleeps
    return rates_job.run_rate_staleness(ctx, fetch=fetch, sleep=sleeps.append, **kw)


def test_baseline_then_unchanged_then_changed(tmp_path):
    before = _registry_bytes()
    urls = list(load_rates().watched_sources())
    fetch, sleeps = FakeFetcher(), []
    ctx, notes = _ctx(tmp_path)

    first = _run(ctx, fetch, sleeps)
    assert notes.messages == []
    assert first["baselined"] == urls and first["changed"] == [] and first["stale"] == []
    assert fetch.calls == urls                                  # one request per distinct URL
    assert sleeps == [rates_job.REQUEST_SPACING_SECONDS] * (len(urls) - 1)
    stored = json.loads((tmp_path / "reference" / "source_hashes.json").read_text(encoding="utf-8"))["sources"]
    assert set(stored) == set(urls)
    rec = stored["https://zerodha.com/charges/"]
    assert rec["status"] == "ok" and rec["url"] == "https://zerodha.com/charges/"
    assert len(rec["hash"]) == 64 and rec["fetched_at"] == NOW.isoformat()
    assert "india.stt.stock" in rec["rate_ids"]

    # Only volatile tokens differ -> unchanged, no alert.
    fetch.pages = {u: f"{fetch.default} {u}<span> 1 Dec 2026 09:00 </span>" for u in urls}
    ctx2, notes2 = _ctx(tmp_path, NOW + timedelta(days=30))
    second = _run(ctx2, fetch)
    assert notes2.messages == [] and second["unchanged"] == len(urls) and second["baselined"] == []

    fetch.pages["https://zerodha.com/charges/"] = "<p>STT now 0.2%</p>"
    ctx3, notes3 = _ctx(tmp_path, NOW + timedelta(days=60))
    third = _run(ctx3, fetch)
    assert third["changed"] == ["https://zerodha.com/charges/"]
    assert len(notes3.messages) == 1
    level, title, body = notes3.messages[0]
    assert level == "WARNING" and "source page changed" in title.lower() and "india.stt.stock" in title
    assert "NOT changed automatically" in body and "https://zerodha.com/charges/" in body
    stored = json.loads((tmp_path / "reference" / "source_hashes.json").read_text(encoding="utf-8"))["sources"]
    rec = stored["https://zerodha.com/charges/"]
    assert rec["previous_hash"] != rec["hash"] and rec["changed_at"] == (NOW + timedelta(days=60)).isoformat()

    # Alerted once; the new content is the new baseline.
    ctx4, notes4 = _ctx(tmp_path, NOW + timedelta(days=90))
    assert _run(ctx4, fetch)["changed"] == [] and notes4.messages == []
    assert _registry_bytes() == before                           # never modifies the registry
    assert load_rates().value("india.stt.stock") == Decimal("0.001")


def test_fetch_failures_alert_after_consecutive_threshold_and_recover(tmp_path):
    url = "https://www.sebi.gov.in/legal/circulars/feb-2025/safer-participation-of-retail-investors-in-algorithmic-trading_91614.html"
    fetch = FakeFetcher()
    ctx, notes = _ctx(tmp_path)
    _run(ctx, fetch)                                            # baseline
    baseline_hash = rates_job.load_hashes(tmp_path)[url]["hash"]
    fetch.fail = {url}
    for n in (1, 2):
        ctx, notes = _ctx(tmp_path, NOW + timedelta(days=30 * n))
        out = _run(ctx, fetch)
        assert out["failed"] == [url] and notes.messages == []
        rec = rates_job.load_hashes(tmp_path)[url]
        assert rec["consecutive_failures"] == n and rec["status"] == "error" and rec["hash"] == baseline_hash
    ctx, notes = _ctx(tmp_path, NOW + timedelta(days=90))
    _run(ctx, fetch)
    assert len(notes.messages) == 1
    level, title, body = notes.messages[0]
    assert level == "WARNING" and "unreachable" in title and url in body and "3 consecutive" in body
    fetch.fail = set()
    ctx, notes = _ctx(tmp_path, NOW + timedelta(days=120))
    out = _run(ctx, fetch)
    assert notes.messages == [] and out["failed"] == []
    rec = rates_job.load_hashes(tmp_path)[url]
    assert rec["consecutive_failures"] == 0 and rec["status"] == "ok" and rec["hash"] == baseline_hash


def test_all_fetches_failing_never_crashes(tmp_path):
    fetch = FakeFetcher()
    fetch.fail = set(load_rates().watched_sources())
    ctx, notes = _ctx(tmp_path)
    out = _run(ctx, fetch, failure_threshold=1)
    assert out["baselined"] == [] and len(out["failed"]) == len(fetch.fail)
    assert [m[0] for m in notes.messages] == ["WARNING"]


def test_overdue_rates_alert_lists_entries_and_unverified(tmp_path):
    ctx, notes = _ctx(tmp_path, datetime(2027, 6, 1, tzinfo=UTC))
    out = rates_job.run_rate_staleness(ctx, check_source_pages=False)
    assert "india.stt.stock" in out["stale"] and "tax.india.listed_equity_capital_gains" not in out["stale"]
    assert out["unverified"] == ["tcs.lrs_investment"]
    assert len(notes.messages) == 1
    level, title, body = notes.messages[0]
    assert level == "WARNING" and "overdue" in title
    assert "india.stt.stock" in body and "NOT changed" in body and "UNVERIFIED" in body
    assert not (tmp_path / "reference").exists()


def test_custom_registry_and_pruning(tmp_path):
    reg = parse_rates(_doc(_entry(id="a.one", source_urls=["https://example.com/a", "https://example.com/b"]),
                           _entry(id="a.two", source_urls=["https://example.com/a"])))
    assert reg.watched_sources() == {"https://example.com/a": ("a.one", "a.two"), "https://example.com/b": ("a.one",)}
    rates_job.save_hashes(tmp_path, {"https://gone.example.com/": {"hash": "x"}})
    ctx, _ = _ctx(tmp_path)
    fetch = FakeFetcher()
    out = _run(ctx, fetch, registry=reg)
    assert fetch.calls == ["https://example.com/a", "https://example.com/b"] and out["rates"] == 2
    assert set(rates_job.load_hashes(tmp_path)) == {"https://example.com/a", "https://example.com/b"}


def test_corrupt_hash_store_rebaselines(tmp_path):
    path = rates_job.hashes_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    ctx, notes = _ctx(tmp_path)
    out = _run(ctx, FakeFetcher())
    assert len(out["baselined"]) == out["sources_checked"] and notes.messages == []


def test_job_is_auto_discoverable_registered_and_runs_via_scheduler(tmp_path, monkeypatch):
    import trading_system.app.jobs as jobs_pkg

    assert "rates" in {m.name for m in pkgutil.iter_modules(jobs_pkg.__path__)}
    job = JOBS["rate_staleness"]
    assert job is rates_job.JOB and job.interval == timedelta(days=30) and job.description

    fetch = FakeFetcher()
    monkeypatch.setattr(rates_job, "fetch_source", fetch)
    monkeypatch.setattr(rates_job.time, "sleep", lambda s: None)
    ctx, notes = _ctx(tmp_path)
    results = run_due_jobs(ctx, {job.name: job})
    assert results[job.name]["ok"] is True
    assert results[job.name]["sources_checked"] == len(load_rates().watched_sources())
    assert notes.messages == []
    assert run_due_jobs(ctx, {job.name: job}) == {}             # not due again within 30 days
    state = json.loads((tmp_path / "maintenance.json").read_text(encoding="utf-8"))
    assert state["rate_staleness"]["last_success"] == NOW.isoformat()

    later, later_notes = _ctx(tmp_path, NOW + timedelta(days=30))
    fetch.pages["https://zerodha.com/charges/"] = "changed"
    results = run_due_jobs(later, {job.name: job})
    assert results[job.name]["changed"] == ["https://zerodha.com/charges/"]
    assert [m[0] for m in later_notes.messages] == ["WARNING"]


def test_make_job_injection(tmp_path):
    fetch = FakeFetcher()
    job = rates_job.make_job(fetch=fetch, sleep=lambda s: None)
    ctx, _ = _ctx(tmp_path)
    assert run_due_jobs(ctx, {job.name: job})[job.name]["ok"] is True
    assert fetch.calls


def test_default_fetcher_is_polite(monkeypatch):
    seen = {}

    class Resp:
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/html"}
        text = "<p>ok</p>"
        content = b""

        def raise_for_status(self):
            return None

    def fake_get(url, **kw):
        seen.update(kw, url=url)
        return Resp()

    monkeypatch.setattr(rates_job.requests, "get", fake_get)
    assert rates_job.fetch_source("https://example.com/") == "<p>ok</p>"
    assert seen["timeout"] == 20 and "User-Agent" in seen["headers"]
    assert "trading-system" in seen["headers"]["User-Agent"]


def test_registry_file_hash_is_stable_across_job_runs(tmp_path):
    digest = hashlib.sha256(_registry_bytes()).hexdigest()
    ctx, _ = _ctx(tmp_path, datetime(2030, 1, 1, tzinfo=UTC))
    out = _run(ctx, FakeFetcher())
    assert set(out["stale"]) == {e.id for e in load_rates()}
    assert hashlib.sha256(_registry_bytes()).hexdigest() == digest
    assert isinstance(load_rates(), RateRegistry)
