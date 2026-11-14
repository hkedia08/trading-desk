import io
import json
import sqlite3
import urllib.error
from datetime import date, datetime

import pandas as pd
import pytest

import india_forward_paper as forward
import india_forward_v2_guard as guard


HOLIDAYS = {date(2026, 11, 10): "Diwali"}


def timestamp(text):
    return datetime.fromisoformat(text + "+05:30")


def frozen(tmp_path, monkeypatch, units=None):
    monkeypatch.setattr(forward, "OUTPUT", tmp_path)
    config = {"freeze_date": "2026-11-07"}
    digest, hashes = forward.fingerprint(config, forward.code_sources())
    directory = tmp_path / "versions" / "test"
    directory.mkdir(parents=True)
    (tmp_path / "active.json").write_text(json.dumps({"version": "test"}))
    (directory / "manifest.json").write_text(json.dumps(
        {"version": "test", "config": config, "sha256_config_and_code": digest, "code_sha256": hashes}))
    accounts = forward.new_accounts()
    accounts["stock_momentum"]["units"] = units or {"STOCK": 10.}
    state = {"freeze_date": "2026-11-07", "accounts": accounts, "pending": None}
    with forward.connect(directory) as db:
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(state),))
    monkeypatch.setattr(guard, "official_calendar", lambda now: HOLIDAYS)
    calls = []
    monkeypatch.setattr(forward, "run", lambda now=None: calls.append(now) or {"status": "delegated"})
    return directory, calls


def snapshot(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def official(monkeypatch, latest):
    monkeypatch.setattr(guard, "official_session_published", lambda day: day == pd.Timestamp(latest))


def provider(monkeypatch, closes):
    def history(symbol, now):
        if closes.get(symbol) == "404":
            raise urllib.error.HTTPError(symbol, 404, "Not Found", None, None)
        index = pd.to_datetime(["2026-11-06"] + (["2026-11-11"] if closes.get(symbol) else []))
        return pd.DataFrame({"Close": [100.] * len(index)}, index=index)
    monkeypatch.setattr(guard, "provider_history", history)


def test_unpublished_bhavcopy_waits_without_writing(tmp_path, monkeypatch):
    directory, calls = frozen(tmp_path, monkeypatch)
    official(monkeypatch, "2026-11-09")
    provider(monkeypatch, {"STOCK.NS": True, "NIFTYBEES.NS": True})
    before = snapshot(directory)
    result = guard.run(timestamp("2026-11-11T16:10:00"))
    assert result["status"] == "waiting_for_data" and "bhavcopy" in result["reason"]
    assert calls == [] and snapshot(directory) == before
    assert not (tmp_path / "errors").exists()


def test_missing_provider_close_waits(tmp_path, monkeypatch):
    directory, calls = frozen(tmp_path, monkeypatch)
    official(monkeypatch, "2026-11-11")
    provider(monkeypatch, {"STOCK.NS": False, "NIFTYBEES.NS": True})
    before = snapshot(directory)
    result = guard.run(timestamp("2026-11-11T18:00:00"))
    assert result["status"] == "waiting_for_data" and "STOCK" in result["reason"]
    assert calls == [] and snapshot(directory) == before


def test_ready_data_delegates_to_frozen_runner(tmp_path, monkeypatch):
    _, calls = frozen(tmp_path, monkeypatch)
    official(monkeypatch, "2026-11-11")
    provider(monkeypatch, {"STOCK.NS": True, "NIFTYBEES.NS": True})
    assert guard.run(timestamp("2026-11-11T18:00:00"))["status"] == "delegated" and len(calls) == 1


def test_hard_fetch_failure_is_left_to_frozen_runner(tmp_path, monkeypatch):
    _, calls = frozen(tmp_path, monkeypatch)
    official(monkeypatch, "2026-11-11")
    provider(monkeypatch, {"STOCK.NS": "404", "NIFTYBEES.NS": True})
    assert guard.run(timestamp("2026-11-11T18:00:00"))["status"] == "delegated" and len(calls) == 1


@pytest.mark.parametrize("moment", ["2026-11-10T18:00:00", "2026-11-11T12:00:00", "2026-11-07T18:00:00"])
def test_non_session_before_close_and_freeze_day_delegate(tmp_path, monkeypatch, moment):
    _, calls = frozen(tmp_path, monkeypatch)
    monkeypatch.setattr(guard, "official_session_published", lambda *a: pytest.fail("no readiness check"))
    assert guard.run(timestamp(moment))["status"] == "delegated" and len(calls) == 1


def test_already_recorded_delegates(tmp_path, monkeypatch):
    directory, calls = frozen(tmp_path, monkeypatch)
    with forward.connect(directory) as db:
        db.execute("INSERT INTO days VALUES(?,?)", ("2026-11-11", "{}"))
    monkeypatch.setattr(guard, "official_session_published", lambda *a: pytest.fail("no readiness check"))
    assert guard.run(timestamp("2026-11-11T18:00:00"))["status"] == "delegated" and len(calls) == 1


def test_real_errors_still_raise(tmp_path, monkeypatch):
    frozen(tmp_path, monkeypatch)
    monkeypatch.setattr(guard, "official_session_published",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("Only 40 official sessions")))
    with pytest.raises(ValueError, match="official sessions"):
        guard.run(timestamp("2026-11-11T18:00:00"))


def test_guard_does_not_change_frozen_code_hashes():
    sources = forward.code_sources()
    assert not any("guard" in str(path) for path in sources)
    active = json.loads((forward.ROOT / "india-forward" / "active.json").read_text())
    manifest = json.loads((forward.ROOT / "india-forward" / "versions" / active["version"]
                           / "manifest.json").read_text())
    digest, hashes = forward.fingerprint(manifest["config"], sources)
    accepted = forward.accepted_record(manifest)
    assert (digest == accepted["sha256_config_and_code"] and hashes == accepted["code_sha256"]) or \
        forward.pending_amendment(manifest, active["version"], hashes, digest) is not None


@pytest.mark.parametrize("code", [403, 404, 429])
def test_official_probe_only_waits_on_not_found(monkeypatch, code):
    def request(*args, **kwargs):
        raise urllib.error.HTTPError("url", code, "failure", None, None)

    monkeypatch.setattr(guard.urllib.request, "urlopen", request)
    if code == 404:
        assert not guard.official_session_published(pd.Timestamp("2026-11-11"))
    else:
        with pytest.raises(urllib.error.HTTPError):
            guard.official_session_published(pd.Timestamp("2026-11-11"))


def test_readiness_probes_write_nothing(tmp_path, monkeypatch):
    frozen(tmp_path, monkeypatch)
    monkeypatch.undo()
    monkeypatch.setattr(forward, "OUTPUT", tmp_path)
    monkeypatch.setattr(forward, "run", lambda now: pytest.fail("must wait"))
    payload = {"CM": [{"tradingDate": "10-Nov-2026", "description": "Diwali"}]}
    bhavcopy = b"SYMBOL,SERIES,DATE1,CLOSE_PRICE,TURNOVER_LACS\nSTOCK,EQ,11-Nov-2026,100,100\n"

    def request(req, **kwargs):
        if req.full_url == forward.HOLIDAYS_URL:
            return io.BytesIO(json.dumps(payload).encode())
        if "sec_bhavdata_full" in req.full_url:
            return io.BytesIO(bhavcopy)
        pytest.fail("provider helper is replaced")

    monkeypatch.setattr(guard.urllib.request, "urlopen", request)
    provider(monkeypatch, {})
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert guard.run(timestamp("2026-11-11T18:00:00"))["status"] == "waiting_for_data"
    after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after
