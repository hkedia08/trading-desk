"""Dhan instrument master: CSV parsing, ambiguity rules, cache + provenance, stale fallback. No network."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trading_system.broker.dhan_instruments import DhanInstrumentMaster, parse_instrument_csv
from trading_system.broker.errors import OrderRejectedError, TransientBrokerError
from trading_system.broker.ratelimit import MultiWindowRateLimiter

HEADER = ("EXCH_ID,SEGMENT,SECURITY_ID,ISIN,INSTRUMENT,UNDERLYING_SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,"
          "DISPLAY_NAME,INSTRUMENT_TYPE,SERIES,LOT_SIZE,SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE,TICK_SIZE,\n")
ROWS = [
    "NSE,E,2885,INE002A01018,EQUITY,,RELIANCE,RELIANCE INDUSTRIES LTD,Reliance Industries,ES,EQ,1.0,,,,10.0000,",
    "NSE,E,10576,INF204KB14I2,EQUITY,,NIFTYBEES,NIP IND ETF NIFTY BEES,Nippon Nifty 50 ETF,ETF,EQ,1.0,,,,1.0000,",
    # Same symbol as a convertible bond and as equity: equity (ES) wins, CB is not tradable as CNC equity here.
    "NSE,E,18116,INE000CB0001,EQUITY,,ELECTCAST,ELECTCAST CB,Electrosteel CB,CB,W1,1.0,,,,1.0000,",
    "NSE,E,928,INE086A01029,EQUITY,,ELECTCAST,ELECTROSTEEL CASTINGS,Electrosteel,ES,EQ,1.0,,,,1.0000,",
    # Two equity rows in EQ series: ambiguous -> refused.
    "NSE,E,1,INE111111111,EQUITY,,TWIN,TWIN A,Twin A,ES,EQ,1.0,,,,1.0000,",
    "NSE,E,2,INE222222222,EQUITY,,TWIN,TWIN B,Twin B,ES,EQ,1.0,,,,1.0000,",
    # EQ preferred over BE.
    "NSE,E,3,INE333333333,EQUITY,,SERIESX,SX,SX,ES,BE,1.0,,,,1.0000,",
    "NSE,E,4,INE333333333,EQUITY,,SERIESX,SX,SX,ES,EQ,1.0,,,,1.0000,",
    # Debt / index rows are ignored.
    "NSE,E,1000,IN2220200306,EQUITY,,656MH32,SDL,SDL,DBT,SG,100.0,,,,1.0000,",
    "NSE,I,13,,INDEX,,NIFTY,NIFTY 50,Nifty 50,INDEX,NA,1.0,,,,0.0500,",
]
CSV = (HEADER + "\n".join(ROWS) + "\n").encode()
NOW = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)


def test_parse_filters_and_resolves() -> None:
    securities, stats = parse_instrument_csv(CSV, "NSE_EQ")
    assert securities["RELIANCE"].security_id == "2885"
    assert securities["NIFTYBEES"].instrument_type == "ETF"
    assert securities["ELECTCAST"].security_id == "928"
    assert securities["SERIESX"].security_id == "4"
    assert "TWIN" not in securities and stats["ambiguous"] == ["TWIN"]
    assert "656MH32" not in securities and "NIFTY" not in securities
    assert stats["rows"] == len(ROWS)


def test_missing_columns_rejected() -> None:
    with pytest.raises(ValueError, match="missing columns"):
        parse_instrument_csv(b"A,B\n1,2\n", "NSE_EQ")


def master(tmp_path: Path, fetch: object, clock: datetime = NOW) -> DhanInstrumentMaster:
    m = DhanInstrumentMaster(tmp_path, fetcher=fetch, clock=lambda: clock)  # type: ignore[arg-type]
    return m


def test_fetch_cache_and_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_system.broker.dhan_instruments as mod

    monkeypatch.setitem(mod.MIN_ROWS, "NSE_EQ", 1)
    urls: list[str] = []
    m = master(tmp_path, lambda url: urls.append(url) or CSV)
    assert m.security("reliance", "nse").security_id == "2885"
    assert urls == ["https://api.dhan.co/v2/instrument/NSE_EQ"]
    data = json.loads((tmp_path / "dhan_NSE_EQ.json").read_text())
    prov = data["provenance"]
    assert prov["source"] == urls[0] and len(prov["sha256"]) == 64 and prov["stale"] is False
    assert prov["fetched_at"] == NOW.isoformat() and prov["kept"] == 4
    # Fresh cache: a new instance does not fetch.
    m2 = master(tmp_path, lambda url: pytest.fail("must not fetch"), NOW + timedelta(hours=2))
    assert m2.security("NIFTYBEES", "NSE").security_id == "10576"


def test_stale_cache_used_when_refresh_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_system.broker.dhan_instruments as mod

    monkeypatch.setitem(mod.MIN_ROWS, "NSE_EQ", 1)
    master(tmp_path, lambda url: CSV).load("NSE_EQ")

    def offline(url: str) -> bytes:
        raise TransientBrokerError("offline")

    later = master(tmp_path, offline, NOW + timedelta(days=3))
    assert later.security("RELIANCE", "NSE").security_id == "2885"
    assert later.provenance["NSE_EQ"]["stale"] is True and "offline" in later.provenance["NSE_EQ"]["refresh_error"]


def test_no_cache_and_no_network_is_transient(tmp_path: Path) -> None:
    def offline(url: str) -> bytes:
        raise TransientBrokerError("offline")

    with pytest.raises(TransientBrokerError):
        master(tmp_path, offline).security("RELIANCE", "NSE")


def test_suspiciously_small_list_refused(tmp_path: Path) -> None:
    with pytest.raises(TransientBrokerError, match="only"):
        master(tmp_path, lambda url: CSV).load("NSE_EQ")


def test_unknown_symbol_exchange_and_isin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_system.broker.dhan_instruments as mod

    monkeypatch.setitem(mod.MIN_ROWS, "NSE_EQ", 1)
    m = master(tmp_path, lambda url: CSV)
    with pytest.raises(OrderRejectedError, match="not found"):
        m.security("TWIN", "NSE")
    with pytest.raises(OrderRejectedError, match="exchange"):
        m.security("RELIANCE", "NYSE")
    with pytest.raises(OrderRejectedError, match="ISIN"):
        m.security("RELIANCE", "NSE", isin="INE999999999")
    assert m.security("RELIANCE", "NSE", isin="ine002a01018").security_id == "2885"


# ---------------------------------------------------------------- multi-window rate limiter

class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_multi_window_enforces_every_window() -> None:
    clock = FakeClock()
    limiter = MultiWindowRateLimiter(((3, 1.0), (5, 60.0)), clock=clock, sleep=clock.sleep)
    for _ in range(3):
        assert limiter.acquire() == 0
    assert limiter.acquire() > 0          # per-second window full
    assert clock.now == pytest.approx(1.0)
    limiter.acquire()                      # 5th within the minute
    waited = limiter.acquire()             # minute window full -> waits until the first stamp ages out
    assert waited > 50 and clock.now == pytest.approx(60.0)


@pytest.mark.parametrize("limits", [((10, 1.0),), ((200, 60.0),), ((8, 1.0), (0, 60.0)), ((8, 1.0), (5, 0.5))])
def test_multi_window_validation(limits: tuple[tuple[int, float], ...]) -> None:
    with pytest.raises(ValueError):
        MultiWindowRateLimiter(limits)
