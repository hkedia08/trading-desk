"""Opt-in read-only Kite holdings sync: synthetic fixtures and fake transports only (no network)."""

from __future__ import annotations

import argparse
import copy
import io
import json
import shutil
import subprocess
import threading
import urllib.error
from datetime import date, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from trading_system.holdings import cli as holdings_cli
from trading_system.holdings import kite
from trading_system.holdings.canonical import Holding, HoldingsError, build_snapshot, canonical_csv
from trading_system.ops.cli import build_parser
from trading_system.ops.cli import main as ops_main

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 29)
NOW = datetime(2026, 12, 29, 10, 0, tzinfo=holdings_cli.IST)
ENV = {kite.API_KEY_ENV: "synthkey123", kite.ACCESS_TOKEN_ENV: "synthtoken456789"}


def item(symbol: str, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "tradingsymbol": symbol, "exchange": "NSE", "instrument_token": 1, "isin": "INE000A01011",
        "product": "CNC", "price": 0, "quantity": 10, "used_quantity": 0, "t1_quantity": 0,
        "realised_quantity": 10, "authorised_quantity": 0, "opening_quantity": 10, "short_quantity": 0,
        "collateral_quantity": 0, "collateral_type": "", "discrepancy": False, "average_price": 100.5,
        "last_price": 110.25, "close_price": 109, "pnl": 97.5, "day_change": 1.25,
        "day_change_percentage": 1.1, "mtf": {"quantity": 0, "used_quantity": 0, "average_price": 0,
                                               "value": 0, "initial_margin": 0},
    }
    base.update(overrides)
    return base


SYNTHETIC = [
    item("SYNTHA"),
    item("SYN-B", exchange="BSE", isin="INE000B01012", quantity=3, average_price=333.3333333333,
         last_price=350.05, t1_quantity=2, mtf={"quantity": 5}),
    item("SYNETF", isin="INF000C01013", quantity=7, average_price=50, last_price=52.1),
    item("SYNT1", quantity=0, t1_quantity=4),
]
EXPECTED_CSV = ("symbol,quantity,average_price,last_price\r\nSYNTHA,10,100.5,110.25\r\n"
                "SYN-B,3,333.33333333,350.05\r\nSYNETF,7,50,52.1\r\n")


class FakeTransport:
    def __init__(self, status: int = 200, body: object = None, content_type: str = "application/json") -> None:
        payload = {"status": "success", "data": SYNTHETIC} if body is None else body
        self.response = kite.HttpResponse(status, content_type,
                                          payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> kite.HttpResponse:
        self.calls.append((url, dict(headers)))
        return self.response


def args(tmp_path: Path, *extra: str) -> argparse.Namespace:
    return build_parser().parse_args(["holdings-sync", "kite", "--out-dir", str(tmp_path), *extra])


def run(tmp_path: Path, *extra: str, transport: FakeTransport | None = None,
        env: dict[str, str] | None = None) -> tuple[int, str, FakeTransport]:
    out = io.StringIO()
    fake = transport or FakeTransport()
    code = holdings_cli.run(args(tmp_path, *extra), out, environ=ENV if env is None else env,
                            now=lambda: NOW, transport=fake)
    return code, out.getvalue(), fake


def test_live_sync_is_one_read_only_get_and_writes_canonical_csv(tmp_path: Path) -> None:
    code, output, fake = run(tmp_path)
    assert code == 0, output
    assert [url for url, _ in fake.calls] == [kite.HOLDINGS_URL]
    headers = fake.calls[0][1]
    assert headers["X-Kite-Version"] == "3"
    assert headers["Authorization"] == "token synthkey123:synthtoken456789"
    written = tmp_path / "holdings-INR-2026-12-29.csv"
    assert written.read_bytes().decode() == EXPECTED_CSV
    assert "synthtoken456789" not in output and "INE000" not in output
    assert "not by Kite" in output
    assert "SYN-B: 2 unsettled (T+1) shares not exported" in output
    assert "SYN-B: margin-funded (MTF) quantity not exported" in output
    assert "SYN-B: average price rounded to 8 decimals" in output
    assert "excluded: SYNT1: no settled quantity (T+1 quantity awaiting settlement)." in output
    assert "Invested INR 2,355.00; value INR 2,517.35" in output


def test_offline_json_matches_live_output_without_credentials(tmp_path: Path) -> None:
    saved = tmp_path / "saved.json"
    saved.write_text(json.dumps({"status": "success", "data": SYNTHETIC}), encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    code, output, fake = run(out_dir, "--from-json", str(saved), "--asof", "2026-12-20", env={})
    assert code == 0, output
    assert fake.calls == []
    assert (out_dir / "holdings-INR-2026-12-20.csv").read_bytes().decode() == EXPECTED_CSV


def test_offline_json_requires_explicit_asof_before_reading(tmp_path: Path) -> None:
    missing = tmp_path / "never-read.json"
    code, output, fake = run(tmp_path, "--from-json", str(missing), env={})
    assert code == 1 and "--from-json needs --asof" in output and "Cannot read" not in output
    code, output, _ = run(tmp_path, "--from-json", str(missing), "--asof", "2026-12-30", env={})
    assert code == 1 and "future" in output and "Cannot read" not in output
    assert fake.calls == [] and list(tmp_path.iterdir()) == []


def test_future_asof_rejected_before_any_live_call(tmp_path: Path) -> None:
    code, output, fake = run(tmp_path, "--asof", "2026-12-30")
    assert code == 1 and "future" in output and fake.calls == []


@pytest.mark.parametrize("payload", [
    json.dumps([item("SYNBIG", average_price=1e30)]),
    json.dumps([item("SYNBIG", last_price=10**40)]),
    "[" * 100_000 + "]" * 100_000,
])
def test_malformed_saved_json_fails_without_traceback(tmp_path: Path, payload: str) -> None:
    saved = tmp_path / "saved.json"
    saved.write_text(payload, encoding="utf-8")
    code, output, _ = run(tmp_path, "--from-json", str(saved), "--asof", "2026-12-29", env={})
    assert code == 1 and output.startswith("holdings sync failed:"), output
    assert sorted(p.name for p in tmp_path.iterdir()) == ["saved.json"]


def test_deeply_nested_live_response_is_controlled(tmp_path: Path) -> None:
    code, output, _ = run(tmp_path, transport=FakeTransport(body=b"[" * 100_000 + b"]" * 100_000))
    assert code == 1 and "invalid JSON" in output


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"product": "MIS"}, "unsupported product"),
    ({"exchange": "NFO"}, "unsupported exchange"),
    ({"discrepancy": True}, "discrepancy"),
    ({"short_quantity": 1}, "long-only"),
    ({"used_quantity": 2}, "awaiting settlement"),
    ({"average_price": 0}, "average_price must be positive"),
    ({"last_price": None}, "last_price"),
    ({"quantity": True}, "non-integer quantity"),
    ({"quantity": 1.5}, "non-integer quantity"),
    ({"tradingsymbol": "NIFTY26JANFUT"}, "unsafe symbol"),
    ({"tradingsymbol": "3MSYN"}, "unsafe symbol"),
    ({"isin": "IN0020200005"}, "--exclude-unsupported"),
])
def test_unsupported_or_partial_holding_fails_closed(tmp_path: Path, overrides: dict[str, object],
                                                     reason: str) -> None:
    data = [item("SYNTHA"), item("SYNX", **overrides)]
    code, output, _ = run(tmp_path, transport=FakeTransport(body={"status": "success", "data": data}))
    assert code == 1
    assert reason in output and "No export produced" in output
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("missing", ["tradingsymbol", "exchange", "isin", "product", "quantity", "t1_quantity",
                                     "average_price", "last_price"])
def test_missing_required_field_fails_closed(tmp_path: Path, missing: str) -> None:
    broken = item("SYNX")
    del broken[missing]
    code, output, _ = run(tmp_path, transport=FakeTransport(body={"status": "success", "data": [broken]}))
    assert code == 1 and "No export produced" in output
    assert list(tmp_path.iterdir()) == []


def test_duplicate_symbol_across_exchanges_fails_closed(tmp_path: Path) -> None:
    data = [item("SYNTHA"), item("SYNTHA", exchange="BSE")]
    code, output, _ = run(tmp_path, transport=FakeTransport(body={"status": "success", "data": data}))
    assert code == 1 and "duplicate symbol" in output


def test_non_equity_exclusion_is_explicit_and_listed(tmp_path: Path) -> None:
    data = [item("SYNTHA"), item("SGBSYN", isin="IN0020200005")]
    code, output, _ = run(tmp_path, "--exclude-unsupported",
                          transport=FakeTransport(body={"status": "success", "data": data}))
    assert code == 0, output
    assert "excluded: SGBSYN: not an equity share or exchange-traded fund." in output
    assert (tmp_path / "holdings-INR-2026-12-29.csv").read_text(encoding="utf-8").count("\n") == 2


@pytest.mark.parametrize(("status", "body", "content_type", "reason"), [
    (403, {"status": "error", "message": "synthetic", "error_type": "TokenException"}, "application/json",
     "TokenException"),
    (500, {"status": "error", "message": "synthetic", "error_type": "GeneralException"}, "application/json",
     "GeneralException"),
    (200, {"status": "success", "data": {"not": "a list"}}, "application/json", "not a list"),
    (200, {"status": "error"}, "application/json", "unknown error"),
    (200, b"<html>login</html>", "text/html", "without JSON"),
    (200, b"{not json", "application/json", "invalid JSON"),
    (200, {"status": "success", "data": []}, "application/json", "empty holdings"),
])
def test_bad_response_fails_closed(tmp_path: Path, status: int, body: object, content_type: str,
                                   reason: str) -> None:
    code, output, _ = run(tmp_path, transport=FakeTransport(status, body, content_type))
    assert code == 1 and reason in output
    assert list(tmp_path.iterdir()) == []


def test_token_exception_tells_owner_to_log_in_again(tmp_path: Path) -> None:
    body = {"status": "error", "message": "synthetic", "error_type": "TokenException"}
    _, output, _ = run(tmp_path, transport=FakeTransport(403, body))
    assert "log in again" in output


@pytest.mark.parametrize("env", [
    {},
    {kite.API_KEY_ENV: "synthkey123"},
    {kite.API_KEY_ENV: "synthkey123", kite.ACCESS_TOKEN_ENV: "bad token\r\nX-Injected: 1"},
])
def test_missing_or_malformed_credentials_never_call_kite(tmp_path: Path, env: dict[str, str]) -> None:
    code, output, fake = run(tmp_path, env=env)
    assert code == 1 and fake.calls == []
    assert "X-Injected" not in output


def test_credentials_are_not_accepted_as_arguments(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["holdings-sync", "kite", "--access-token", "synthtoken456789"])
    assert "synthtoken456789" not in repr(kite.Credentials("synthkey123", "synthtoken456789"))


def test_hidden_prompt_supplies_missing_credentials(tmp_path: Path) -> None:
    prompts: list[str] = []

    def prompt(label: str) -> str:
        prompts.append(label)
        return "synthkey123" if "API key" in label else "synthtoken456789"

    fake = FakeTransport()
    code = holdings_cli.run(args(tmp_path), io.StringIO(), environ={}, now=lambda: NOW, transport=fake,
                            prompt=prompt)
    assert code == 0
    assert len(prompts) == 2 and all("hidden" in p for p in prompts)
    assert len(fake.calls) == 1


def test_existing_file_needs_overwrite(tmp_path: Path) -> None:
    assert run(tmp_path)[0] == 0
    code, output, _ = run(tmp_path)
    assert code == 1 and "already exists" in output
    assert run(tmp_path, "--overwrite")[0] == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["holdings-INR-2026-12-29.csv"]


def test_overwrite_keeps_unrelated_tmp_file_and_leaves_no_temp(tmp_path: Path) -> None:
    assert run(tmp_path)[0] == 0
    unrelated = tmp_path / "holdings-INR-2026-12-29.csv.tmp"
    unrelated.write_text("owner data", encoding="utf-8")
    assert run(tmp_path, "--overwrite")[0] == 0
    assert unrelated.read_text(encoding="utf-8") == "owner data"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["holdings-INR-2026-12-29.csv",
                                                         "holdings-INR-2026-12-29.csv.tmp"]


def test_ops_cli_enables_hidden_prompt_only_on_a_terminal(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (kite.API_KEY_ENV, kite.ACCESS_TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)
    labels: list[str] = []
    monkeypatch.setattr(holdings_cli.getpass, "getpass", lambda label: labels.append(label) or "")
    monkeypatch.setattr(holdings_cli.sys.stdin, "isatty", lambda: True, raising=False)
    out = io.StringIO()
    assert ops_main(["holdings-sync", "kite", "--out-dir", str(tmp_path)], stdout=out, clock=lambda: NOW) == 1
    assert len(labels) == 2 and all("hidden" in label for label in labels)
    assert "missing or not in the expected format" in out.getvalue()
    monkeypatch.setattr(holdings_cli.sys.stdin, "isatty", lambda: False, raising=False)
    labels.clear()
    out = io.StringIO()
    assert ops_main(["holdings-sync", "kite", "--out-dir", str(tmp_path)], stdout=out, clock=lambda: NOW) == 1
    assert labels == [] and "interactive terminal" in out.getvalue()


def test_future_snapshot_date_rejected(tmp_path: Path) -> None:
    code, output, _ = run(tmp_path, "--asof", "2026-12-30")
    assert code == 1 and "future" in output


def test_default_transport_refuses_any_other_url() -> None:
    with pytest.raises(kite.KiteSyncError, match="read-only holdings endpoint"):
        kite.urllib_transport("https://api.kite.trade/orders/regular", {})
    with pytest.raises(kite.KiteSyncError):
        kite.urllib_transport("http://api.kite.trade/portfolio/holdings", {})


def test_client_exposes_no_write_methods() -> None:
    public = {name for name, value in vars(kite).items() if callable(value) and not name.startswith("_")}
    assert not any(word in name.lower() for name in public for word in ("order", "place", "cancel", "modify",
                                                                         "post", "put", "delete", "convert"))
    source = Path(kite.__file__).read_text(encoding="utf-8")
    assert source.count('method="GET"') == 1
    assert not any(f'"{verb}"' in source for verb in ("POST", "PUT", "DELETE", "PATCH"))
    assert "/orders" not in source and "/session" not in source


class _Redirecting(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(302)
        self.send_header("Location", "http://127.0.0.1:9/elsewhere")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return


def test_opener_refuses_redirects_and_ignores_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    server = HTTPServer(("127.0.0.1", 0), _Redirecting)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as info:
            kite.build_opener().open(f"http://127.0.0.1:{server.server_port}/", timeout=5)
        assert info.value.code == 302
    finally:
        server.shutdown()
        server.server_close()


def test_ops_cli_entrypoint_runs_offline_import(tmp_path: Path) -> None:
    saved = tmp_path / "saved.json"
    saved.write_text(json.dumps(SYNTHETIC[:1]), encoding="utf-8")
    out = io.StringIO()
    code = ops_main(["holdings-sync", "kite", "--from-json", str(saved), "--asof", "2026-12-29",
                     "--out-dir", str(tmp_path)],
                    stdout=out, environ={}, clock=lambda: NOW)
    assert code == 0, out.getvalue()
    assert (tmp_path / "holdings-INR-2026-12-29.csv").read_text(encoding="utf-8").startswith("symbol,quantity")


def test_canonical_snapshot_rules() -> None:
    def h(symbol: str, qty: str = "1", avg: str = "10", last: str = "11") -> Holding:
        return Holding(symbol, Decimal(qty), Decimal(avg), Decimal(last))

    for bad in ([h("\u017fPY")], [h("A", avg="0.000000001")], [h("A", qty="1000000000000", avg="2", last="2")],
                [h("TOTAL")], [h("A"), h("a")]):
        with pytest.raises(HoldingsError):
            build_snapshot("INR", TODAY, bad, today=TODAY)
    with pytest.raises(HoldingsError):
        build_snapshot("EUR", TODAY, [h("A")], today=TODAY)
    snap = build_snapshot("USD", TODAY, [h("M&M", "1.50", "10.10", "11")], today=TODAY)
    assert canonical_csv(snap) == "symbol,quantity,average_price,last_price\r\nM&M,1.5,10.1,11\r\n"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the browser-validator parity check")
def test_output_matches_browser_validator_export(tmp_path: Path) -> None:
    assert run(tmp_path)[0] == 0
    produced = (tmp_path / "holdings-INR-2026-12-29.csv").read_text(encoding="utf-8")
    script = (
        "const v=require(process.argv[1]);const fs=require('fs');const t=fs.readFileSync(0,'utf8');"
        "const table=v.parse(t);const m=v.suggest(table.headers).mapping;"
        "process.stdout.write(v.canonical(v.review(table,m,'INR','2026-12-29',true)));"
    )
    js = ROOT / "trading_system" / "ui" / "static" / "holdings-csv.js"
    node = shutil.which("node")
    assert node is not None
    browser = subprocess.run([node, "-e", script, str(js)], input=produced, capture_output=True, text=True,
                             check=True, timeout=60).stdout
    assert browser == produced


def test_fixture_is_not_mutated_by_mapping() -> None:
    before = copy.deepcopy(SYNTHETIC)
    kite.map_holdings(SYNTHETIC, asof=TODAY, today=TODAY)
    assert before == SYNTHETIC
