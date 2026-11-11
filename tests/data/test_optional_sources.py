"""Offline tests: optional signup-based sources (Tiingo, Alpaca market data), the secrets store/CLI and the
"everything works unchanged without keys" wiring."""

from __future__ import annotations

import codecs
import io
import json
from datetime import date
from typing import Any

import pandas as pd
import pytest
from data_testkit import FakeResponse, FakeSession, fake_http, utc

from trading_system import secrets as sec
from trading_system.core.models import Instrument, Market
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import AccessDeniedError, DataUnavailableError, TransientSourceError
from trading_system.data.frames import BASIS_TOTAL_RETURN, BASIS_TOTAL_RETURN_NO_EVENTS
from trading_system.data.http import RetryPolicy
from trading_system.data.providers.alpaca import AlpacaDataProvider, decode_bars
from trading_system.data.providers.tiingo import TiingoProvider, decode_prices
from trading_system.data.sec_edgar import SecConfigError, sec_contact

NOW = utc(2026, 11, 7, 10)  # Saturday; last completed U.S. session 2026-11-06
AAPL = Instrument("AAPL", Market.US, "NASDAQ", "USD")
TOKEN = "tiingo-secret-token-123"
KEY_ID, SECRET = "PKTESTKEYID", "alpaca-secret-value"


def tiingo_rows() -> list[dict[str, Any]]:
    """Four sessions: 4:1 split on 11-04, 0.25 dividend (post-split share) on 11-05."""
    return [
        {"date": "2026-11-02T00:00:00.000Z", "open": 400.0, "high": 404.0, "low": 396.0, "close": 400.0,
         "volume": 1000, "adjClose": 99.75, "divCash": 0.0, "splitFactor": 1.0},
        {"date": "2026-11-03T00:00:00.000Z", "open": 404.0, "high": 408.0, "low": 400.0, "close": 404.0,
         "volume": 1100, "adjClose": 100.74, "divCash": 0.0, "splitFactor": 1.0},
        {"date": "2026-11-04T00:00:00.000Z", "open": 102.0, "high": 103.0, "low": 101.0, "close": 102.0,
         "volume": 4800, "adjClose": 101.75, "divCash": 0.0, "splitFactor": 4.0},
        {"date": "2026-11-05T00:00:00.000Z", "open": 102.5, "high": 103.5, "low": 102.0, "close": 103.0,
         "volume": 4000, "adjClose": 103.0, "divCash": 0.25, "splitFactor": 1.0},
        {"date": "2026-11-06T00:00:00.000Z", "open": 103.0, "high": 104.0, "low": 102.5, "close": 103.5,
         "volume": 4100, "adjClose": 103.5, "divCash": 0.0, "splitFactor": 1.0},
    ]


def tiingo(session: FakeSession, **kw: Any) -> TiingoProvider:
    http = fake_http(session, name="tiingo",
                     retry=RetryPolicy(max_attempts=1, deny_statuses=frozenset({401, 403, 429})))
    return TiingoProvider(TOKEN, http, calendars=None, now_fn=lambda: NOW, **kw)


# ------------------------------------------------------------------ Tiingo


def test_tiingo_decode_split_adjusts_like_yahoo_and_keeps_adjclose() -> None:
    frame, actions = decode_prices(tiingo_rows(), "AAPL")
    assert list(frame.index) == [pd.Timestamp(f"2026-11-0{d}") for d in (2, 3, 4, 5, 6)]  # UTC midnight = date
    assert list(frame["close"]) == pytest.approx([100.0, 101.0, 102.0, 103.0, 103.5])
    assert list(frame["volume"]) == pytest.approx([4000, 4400, 4800, 4000, 4100])
    assert list(frame["adj_close"]) == pytest.approx([99.75, 100.74, 101.75, 103.0, 103.5])
    assert actions == [CorporateAction("AAPL", date(2026, 11, 4), SPLIT, 4.0, "tiingo"),
                       CorporateAction("AAPL", date(2026, 11, 5), DIVIDEND, 0.25, "tiingo")]


def test_tiingo_provider_token_in_header_only_and_errors() -> None:
    body = json.dumps(tiingo_rows()).encode()
    session = FakeSession({"api.tiingo.com/tiingo/daily/AAPL/prices": FakeResponse(200, body)})
    provider = tiingo(session)
    frame = provider.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    call = session.calls[0]
    assert call["headers"]["Authorization"] == f"Token {TOKEN}"
    assert TOKEN not in call["url"] and TOKEN not in json.dumps(call["params"])
    assert TOKEN not in frame.attrs["provenance"]["url"] and TOKEN not in repr(provider)
    assert frame.attrs["provenance"]["basis"] == BASIS_TOTAL_RETURN
    assert frame.attrs["corporate_actions"][0].kind == SPLIT
    assert call["params"]["startDate"] == "2026-11-02"
    missing = tiingo(FakeSession({"tiingo": FakeResponse(404, b'{"detail":"Error: Ticker not found"}')}))
    with pytest.raises(DataUnavailableError):
        missing.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    limited = tiingo(FakeSession({"tiingo": FakeResponse(429, b"")}))
    with pytest.raises(AccessDeniedError):
        limited.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    with pytest.raises(AccessDeniedError):  # circuit breaker: no further requests
        limited.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))


def test_tiingo_request_budget() -> None:
    session = FakeSession({"tiingo": FakeResponse(200, json.dumps(tiingo_rows()).encode())})
    provider = tiingo(session, max_requests=1)
    provider.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    with pytest.raises(TransientSourceError, match="budget"):
        provider.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    assert len(session.calls) == 1
    with pytest.raises(ValueError):
        TiingoProvider("")


# ------------------------------------------------------------------ Alpaca market data


def _survivorship() -> Any:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "honest-test"))
    import survivorship_bias

    return survivorship_bias


def test_survivorship_tiingo_fill_is_optional_capped_and_cached(tmp_path: Any) -> None:
    sb = _survivorship()
    histories, status = sb.tiingo_fill(["AAPL"], tmp_path, environ={})
    assert histories == {} and status["status"] == "not configured" and status["requested"] == 0

    def session() -> FakeSession:
        return FakeSession({"daily/AAPL/prices": FakeResponse(200, json.dumps(tiingo_rows()).encode()),
                            "daily/GONE/prices": FakeResponse(404, b'{"detail":"Error: Ticker not found"}'),
                            "daily/MORE/prices": FakeResponse(200, json.dumps(tiingo_rows()).encode())})

    first = session()
    histories, status = sb.tiingo_fill(["AAPL", "GONE", "MORE"], tmp_path, cap=2, provider=tiingo(first))
    assert sorted(histories) == ["AAPL"] and len(first.calls) == 2
    assert (status["requested"], status["filled"], status["no_data"], status["deferred_by_cap"]) == (2, 1, 1, 1)
    frame = histories["AAPL"]
    assert list(frame.columns) == ["Open", "Close", "Volume", "AdjustedClose", "AdjustedOpen"]
    assert frame.index[-1] == pd.Timestamp("2026-11-05")  # research END cutoff
    assert frame.loc["2026-11-02", "Close"] == pytest.approx(100.0)  # split-adjusted like Yahoo Close
    assert frame.loc["2026-11-02", "AdjustedOpen"] == pytest.approx(100.0 * 99.75 / 100.0)
    second = session()
    histories, status = sb.tiingo_fill(["AAPL", "GONE", "MORE"], tmp_path, cap=2, provider=tiingo(second))
    assert sorted(histories) == ["AAPL", "MORE"] and len(second.calls) == 1  # only MORE was new
    assert status["from_cache"] == 2 and status["no_data"] == 1
    limited = FakeSession({"tiingo": FakeResponse(429, b"")})
    histories, status = sb.tiingo_fill(["NEW1", "NEW2"], tmp_path, cap=5, provider=tiingo(limited))
    assert histories == {} and status["stopped"] and status["deferred_by_cap"] == 2
    assert not list(tmp_path.glob("NEW*"))  # a refusal is never cached as "no data"


def test_store_backed_reads_only_its_own_corporate_actions(tmp_path: Any) -> None:
    from trading_system.data.providers.composite import StoreBackedProvider
    from trading_system.data.store import BarStore

    store = BarStore(tmp_path / "md.sqlite")
    session = FakeSession({"tiingo": FakeResponse(200, json.dumps(tiingo_rows()).encode())})
    StoreBackedProvider(tiingo(session), store).get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    store.write_corporate_actions(Market.US, [CorporateAction("AAPL", date(2026, 11, 5), DIVIDEND, 0.25, "yahoo")])
    assert len(store.read_corporate_actions(Market.US, "AAPL")) == 3
    assert [a.source for a in store.read_corporate_actions(Market.US, "AAPL", source="yahoo")] == ["yahoo"]
    again = StoreBackedProvider(tiingo(session), store).get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    actions = again.attrs["corporate_actions"]
    assert {a.source for a in actions} == {"tiingo"} and len(actions) == 2


# ------------------------------------------------------------------ Alpaca market data


def alpaca_page(closes: list[float], token: str | None = None, start: int = 2) -> bytes:
    bars = [{"t": f"2026-11-0{start + i}T05:00:00Z", "o": c, "h": c + 1, "l": c - 1, "c": c, "v": 1000 + i, "n": 5,
             "vw": c} for i, c in enumerate(closes)]
    return json.dumps({"bars": bars, "symbol": "AAPL", "next_page_token": token}).encode()


def test_alpaca_two_adjustments_pagination_and_headers() -> None:
    def respond(url: str, params: Any) -> FakeResponse:
        if params["adjustment"] == "split":
            if params.get("page_token") == "p2":
                return FakeResponse(200, alpaca_page([103.0, 104.0], start=5))
            return FakeResponse(200, alpaca_page([100.0, 101.0, 102.0], token="p2"))
        return FakeResponse(200, json.dumps({"bars": [
            {"t": f"2026-11-0{d}T05:00:00Z", "o": 0, "h": 0, "l": 0, "c": c, "v": 0}
            for d, c in zip((2, 3, 4, 5, 6), (99.0, 100.0, 101.5, 103.0, 104.0), strict=True)],
            "next_page_token": None}).encode())

    session = FakeSession({"data.alpaca.markets/v2/stocks/AAPL/bars": respond})
    http = fake_http(session, name="alpaca_data", retry=RetryPolicy(max_attempts=1))
    provider = AlpacaDataProvider(KEY_ID, SECRET, http, calendars=None, now_fn=lambda: NOW)
    frame = provider.get_daily_bars(AAPL, date(2026, 11, 2), date(2026, 11, 6))
    assert list(frame["close"]) == pytest.approx([100.0, 101.0, 102.0, 103.0, 104.0])
    assert list(frame["adj_close"]) == pytest.approx([99.0, 100.0, 101.5, 103.0, 104.0])
    assert frame.attrs["provenance"]["basis"] == BASIS_TOTAL_RETURN_NO_EVENTS
    assert frame.attrs["corporate_actions"] is None
    assert all(c["headers"]["APCA-API-KEY-ID"] == KEY_ID for c in session.calls)
    assert all(SECRET not in c["url"] and SECRET not in json.dumps(c["params"]) for c in session.calls)
    assert {c["params"]["feed"] for c in session.calls} == {"sip"} and len(session.calls) == 3
    assert SECRET not in repr(provider) and "orders" not in " ".join(session.urls())


def test_alpaca_decode_rejects_bad_payloads() -> None:
    with pytest.raises(DataUnavailableError):
        decode_bars([{"bars": None, "next_page_token": None}], "AAPL")
    with pytest.raises(Exception, match="unexpected payload"):
        decode_bars([{"message": "forbidden"}], "AAPL")
    with pytest.raises(ValueError):
        AlpacaDataProvider("", "x")


# ------------------------------------------------------------------ secrets + CLI


class FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, key: str) -> str | None:
        return self.store.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self.store[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        del self.store[(service, key)]

    def get_keyring(self) -> Any:
        return self


@pytest.fixture
def keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    fake = FakeKeyring()
    monkeypatch.setattr(sec, "_keyring", lambda: fake)
    for spec in sec.SECRETS.values():
        monkeypatch.delenv(spec.env, raising=False)
    return fake


def test_secrets_env_first_then_keyring_status_never_shows_values(keyring: FakeKeyring) -> None:
    assert sec.lookup("tiingo") is None
    assert sec.status("tiingo") == {"name": "tiingo", "configured": False, "source": "not configured",
                                    "env": "TS_TIINGO_API_KEY", "description": sec.SECRETS["tiingo"].description}
    sec.set_secret("tiingo", "  kr-value  ")
    assert keyring.store[("trading_system", "tiingo")] == "kr-value"
    assert sec.lookup("tiingo") == "kr-value"
    assert sec.lookup("tiingo", environ={"TS_TIINGO_API_KEY": "env-value"}) == "env-value"
    assert sec.lookup("tiingo", environ={}, use_keyring=False) is None
    status = sec.status("tiingo")
    assert status["configured"] and "kr-value" not in json.dumps(status)
    assert sec.delete_secret("tiingo") and not sec.delete_secret("tiingo")
    with pytest.raises(sec.SecretsError):
        sec.set_secret("tiingo", " ")
    with pytest.raises(sec.SecretsError, match="unknown"):
        sec.lookup("nope")


def test_sec_contact_from_keyring_only_for_the_real_environment(keyring: FakeKeyring) -> None:
    with pytest.raises(SecConfigError):
        sec_contact()
    sec.set_secret("sec_contact", "Jane Doe jane@example.com")
    assert sec_contact() == "Jane Doe jane@example.com"
    with pytest.raises(SecConfigError):
        sec_contact(environ={})  # explicit environment stays hermetic
    assert sec_contact(environ={"TS_SEC_CONTACT": "A B a@b.co"}) == "A B a@b.co"


def test_secrets_cli_set_status_delete_never_echo(keyring: FakeKeyring) -> None:
    from trading_system.ops.cli import build_parser, cmd_secrets

    def run(*argv: str, stdin: str = "") -> tuple[int, str]:
        out = io.StringIO()
        code = cmd_secrets(build_parser().parse_args(["secrets", *argv]), out, {}, io.StringIO(stdin))
        return code, out.getvalue()

    token = "0123456789abcdef" * 2 + "01234567"  # 40 lower-case hex, like a Tiingo token
    code, text = run("set", "tiingo", "--stdin", stdin=token + "\n")
    assert code == 0 and token not in text and "stored" in text
    assert keyring.store[("trading_system", "tiingo")] == token
    code, text = run("status")
    assert code == 0 and token not in text
    assert "tiingo" in text and "configured" in text and "alpaca_key_id" in text and "not configured" in text
    code, text = run("set", "sec_contact", "--stdin", stdin="no email\n")
    assert code == 3 and ("trading_system", "sec_contact") not in keyring.store
    code, text = run("delete", "tiingo")
    assert code == 0 and "removed" in text and ("trading_system", "tiingo") not in keyring.store
    code, text = run("set")
    assert code == 3


KEY_ID = "PK" + "A1B2C3D4E5F6G7H8J9K0L1M2"  # 26 characters, like a current Alpaca paper key id


@pytest.mark.parametrize("data", [
    (KEY_ID + "\r\n").encode("utf-8"),
    codecs.BOM_UTF8 + (KEY_ID + "\r\n").encode("utf-8"),
    codecs.BOM_UTF16_LE + (KEY_ID + "\r\n").encode("utf-16-le"),  # PowerShell 'Unicode' pipe
    (KEY_ID + "\r\n").encode("utf-16-le"),                        # same, without a BOM
    codecs.BOM_UTF16_BE + (KEY_ID + "\n").encode("utf-16-be"),
])
def test_secret_stdin_decoding_strips_bom_nul_and_newlines(data: bytes) -> None:
    assert sec.clean_secret_input(sec.decode_secret_input(data)) == (KEY_ID, 0)


def _set(name: str, stdin: str | None, *flags: str, prompts: list[str] | None = None,
         monkeypatch: pytest.MonkeyPatch | None = None) -> tuple[int, str]:
    from trading_system.ops.cli import build_parser, cmd_secrets

    if prompts is not None:
        assert monkeypatch is not None
        answers = iter(prompts)
        monkeypatch.setattr("getpass.getpass", lambda _prompt="": next(answers))
    argv = ["secrets", "set", name, *flags] + (["--stdin"] if stdin is not None else [])
    out = io.StringIO()
    code = cmd_secrets(build_parser().parse_args(argv), out, {}, io.StringIO(stdin or ""))
    return code, out.getvalue()


def test_secrets_cli_stdin_cleaning(keyring: FakeKeyring) -> None:
    # BOM mis-decoded as cp1252, NULs, surrounding whitespace and a second line.
    code, text = _set("alpaca_key_id", "\u00ef\u00bb\u00bf  " + "\x00".join(KEY_ID) + "  \r\nsecond line\r\n")
    assert code == 0 and keyring.store[("trading_system", "alpaca_key_id")] == KEY_ID
    assert "1 more line(s) ignored" in text and KEY_ID not in text
    assert _set("alpaca_secret_key", "aB3" * 14 + "xy\n")[0] == 0
    assert _set("sec_contact", "\ufeffJane Doe jane@example.com\n")[0] == 0


@pytest.mark.parametrize(("name", "bad"), [
    ("alpaca_key_id", KEY_ID * 10),                 # the 260-character corruption
    ("alpaca_key_id", KEY_ID.lower()),
    ("alpaca_key_id", KEY_ID[:12] + " " + KEY_ID[12:]),
    ("alpaca_secret_key", "s" * 39),
    ("alpaca_secret_key", "s" * 20 + "/" + "s" * 23),
    ("tiingo", "0123456789ABCDEF" * 2 + "01234567"),
    ("sec_contact", "Sam Smith no-email"),
    ("dhan_client_id", "12345"),
    ("dhan_access_token", "x" * 99),
])
def test_secrets_set_refuses_invalid_values_and_keeps_existing(keyring: FakeKeyring, name: str, bad: str) -> None:
    keyring.store[("trading_system", name)] = "existing"
    code, text = _set(name, bad + "\n")
    assert code == 3 and "Nothing stored (existing value unchanged)" in text and "--force" in text
    assert keyring.store[("trading_system", name)] == "existing" and bad not in text
    code, text = _set(name, bad + "\n", "--force")
    assert code == 0 and keyring.store[("trading_system", name)] == bad
    assert "stored despite validation failure" in text and bad not in text


def test_secrets_set_interactive_requires_matching_confirmation(keyring: FakeKeyring,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    keyring.store[("trading_system", "alpaca_key_id")] = "existing"
    code, text = _set("alpaca_key_id", None, prompts=[KEY_ID, KEY_ID + "X"], monkeypatch=monkeypatch)
    assert code == 3 and "entries differ" in text and keyring.store[("trading_system", "alpaca_key_id")] == "existing"
    code, _ = _set("alpaca_key_id", None, prompts=[KEY_ID * 10, KEY_ID * 10], monkeypatch=monkeypatch)
    assert code == 3 and keyring.store[("trading_system", "alpaca_key_id")] == "existing"
    code, _ = _set("alpaca_key_id", None, prompts=[KEY_ID, f" {KEY_ID} "], monkeypatch=monkeypatch)
    assert code == 0 and keyring.store[("trading_system", "alpaca_key_id")] == KEY_ID


def test_secrets_cli_without_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_system.ops.cli import build_parser, cmd_secrets

    monkeypatch.setattr(sec, "_keyring", lambda: None)
    out = io.StringIO()
    code = cmd_secrets(build_parser().parse_args(["secrets", "set", "tiingo", "--stdin", "--force"]), out, {},
                       io.StringIO("x\n"))
    assert code == 1 and "keyring" in out.getvalue() and "x\n" not in out.getvalue()


# ------------------------------------------------------------------ wiring with / without keys


def test_build_data_stack_without_keys_is_unchanged_free_stack(tmp_path: Any) -> None:
    from trading_system.app.data import build_data_stack

    stack = build_data_stack(tmp_path / "market_data.sqlite", environ={})
    names = [p.name for p in stack.reconciled.provider.providers]
    assert names == ["nse_official", "yahoo", "nasdaq"]
    assert stack.optional == {} and stack.reconciled.cross_checks == []
    assert stack.configured == {"tiingo": "not configured", "alpaca_data": "not configured",
                                "sec_edgar": "not configured"}
    us = stack.reconciled.reference.routes[Market.US]
    assert us.reference_for(AAPL, "yahoo").name == "nasdaq" and us.reference_for(AAPL, "nasdaq") is None


def test_build_data_stack_with_keys_adds_us_fallbacks_and_cross_checks(tmp_path: Any) -> None:
    from trading_system.app.data import build_data_stack

    env = {"TS_TIINGO_API_KEY": TOKEN, "TS_ALPACA_KEY_ID": KEY_ID, "TS_ALPACA_SECRET_KEY": SECRET,
           "TS_SEC_CONTACT": "Jane Doe jane@example.com"}
    stack = build_data_stack(tmp_path / "market_data.sqlite", environ=env)
    names = [p.name for p in stack.reconciled.provider.providers]
    assert names == ["nse_official", "yahoo", "tiingo", "alpaca_data", "nasdaq"]
    assert [c.name for c in stack.reconciled.cross_checks] == ["tiingo", "alpaca_data"]
    assert set(stack.configured.values()) == {"configured"}
    assert [p.name for p in stack.scan.provider.providers] == ["nse_official", "yahoo"]  # keyed sources not scanned
    assert TOKEN not in repr(stack.optional) and SECRET not in repr(stack.optional)


def test_components_factory_honours_use_keyring_false(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """secrets.use_keyring = false must keep the data layer away from the OS keyring (env only)."""
    from trading_system.app import factory
    from trading_system.ops.config import load_settings

    class Stop(Exception):
        pass

    seen: dict[str, Any] = {}

    def fake_stack(path: Any, now_fn: Any = None, *, environ: Any = None) -> Any:
        seen["environ"] = environ
        raise Stop

    monkeypatch.setattr(factory, "build_data_stack", fake_stack)
    monkeypatch.setenv("TS_TIINGO_API_KEY", TOKEN)
    settings = load_settings("paper", environ={"TS_HOME": str(tmp_path), "TS__SECRETS__USE_KEYRING": "false"})
    with pytest.raises(Stop):
        factory.components_factory(settings, Market.US)
    assert seen["environ"] is not None and seen["environ"].get("TS_TIINGO_API_KEY") == TOKEN
