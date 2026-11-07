"""``universe_refresh`` maintenance job, fully offline (fake official files)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from trading_system.core.models import Market
from trading_system.data.errors import TransientSourceError
from trading_system.data.symbol_changes import ListingStore, SymbolChangeFeed

EQUITY_HEAD = "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
ETFS = "Symbol,Underlying,SecurityName,DateofListing,MarketLot,ISINNumber,FaceValue\nNIFTYBEES,Nifty,x,,1,INF1,10\n"
NASDAQ = ("Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
          "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n{extra}File Creation Time: 0101202600:00|||||||\n")
OTHER = ("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
         "SPY|SPDR S&P 500|P|SPY|Y|100|N|SPY\n")
CHANGES = "NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\nOld Co,OLDCO,NEWCO,{date}\nX,A1,B1,01-JAN-2010\n"


def _equity(*symbols: str) -> str:
    return EQUITY_HEAD + "".join(f"{s},{s} Ltd,EQ,01-JAN-2000,10,1,INE{i:03d}A01011,10\n"
                                 for i, s in enumerate(symbols))


class Response:
    def __init__(self, text: str, now: datetime) -> None:
        self.text, self.fetched_at = text, now
        self.content = text.encode()

    @property
    def sha256(self) -> str:
        import hashlib

        return hashlib.sha256(self.content).hexdigest()


class Http:
    def __init__(self, files: dict[str, str], now: datetime, down: bool = False) -> None:
        self.files, self.now, self.down = files, now, down

    def get(self, url: str, **_: Any) -> Response:
        if self.down:
            raise TransientSourceError("source down")
        return Response(self.files[url.rsplit("/", 1)[-1]], self.now)


class Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Any = None) -> None:
        self.sent.append((level, title, market))


def test_universe_refresh_snapshots_diffs_and_alerts(tmp_path: Path) -> None:
    from trading_system.app.jobs.universe import run_universe_refresh
    from trading_system.ops.maintenance import JOBS

    assert "universe_refresh" in JOBS and JOBS["universe_refresh"].interval == timedelta(days=30)
    t0 = datetime(2026, 2, 2, 12, tzinfo=UTC)
    files = {"EQUITY_L.csv": _equity("AAA", "OLDCO", "GONE", "HELDX"), "eq_etfseclist.csv": ETFS,
             "symbolchange.csv": CHANGES.format(date="15-JAN-2026"), "nasdaqlisted.txt": NASDAQ.format(extra=""),
             "otherlisted.txt": OTHER}
    held = {Market.IN: {"OLDCO", "HELDX", "NIFTYBEES"}, Market.US: {"AAPL", "SPY"}}
    alerts = Alerts()
    first = run_universe_refresh(tmp_path, t0, alerts=alerts, held=lambda m: held[m],
                                 http_factory=lambda m: Http(files, t0))
    assert first["IN"]["listed"] == 5 and first["IN"]["previous_snapshot"] is None
    assert first["IN"]["renamed"] == {"OLDCO": "NEWCO"}  # within the first-run window
    assert first["US"]["listed"] == 2 and first["US"]["held_missing"] == []
    assert [t for lvl, t, _ in alerts.sent if lvl == "WARNING"] == []
    snap = json.loads((tmp_path / "universe" / "IN" / "latest.json").read_text(encoding="utf-8"))
    assert {s["name"] for s in snap["sources"]} == {"EQUITY_L.csv", "eq_etfseclist.csv"}
    assert all(len(s["sha256"]) == 64 and s["url"].startswith("https://") for s in snap["sources"])
    assert len(SymbolChangeFeed(tmp_path / "universe" / "IN").cached()) == 2

    # a month later: OLDCO renamed (gone), GONE and HELDX delisted, NEW listed; US: SPY vanished
    t1 = t0 + timedelta(days=30)
    files.update({"EQUITY_L.csv": _equity("AAA", "NEWCO", "NEWLIST"),
                  "symbolchange.csv": CHANGES.format(date="10-FEB-2026"),
                  "otherlisted.txt": OTHER.replace("SPY|SPDR", "QQQ|Invesco").replace("|SPY\n", "|QQQ\n")})
    alerts = Alerts()
    second = run_universe_refresh(tmp_path, t1, alerts=alerts, held=lambda m: held[m],
                                  http_factory=lambda m: Http(files, t1))
    assert second["IN"]["renamed"] == {"OLDCO": "NEWCO"} and second["IN"]["held_renamed"] == {"OLDCO": "NEWCO"}
    assert second["IN"]["held_missing"] == ["HELDX"]
    assert second["IN"]["added"] == 2 and second["IN"]["removed"] == 3
    assert second["US"]["held_missing"] == ["SPY"]
    warnings = sorted((t, m) for lvl, t, m in alerts.sent if lvl == "WARNING")
    assert warnings == [("Held HELDX absent from official IN listings", "IN"),
                        ("Held SPY absent from official US listings", "US")]
    removed = ListingStore(tmp_path / "universe" / "IN").removed()
    assert removed["OLDCO"]["renamed_to"] == "NEWCO" and "renamed_to" not in removed["GONE"]


def test_universe_refresh_failure_is_reported_for_retry(tmp_path: Path) -> None:
    from trading_system.app.jobs.universe import run_universe_refresh

    now = datetime(2026, 2, 2, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="retried next tick"):
        run_universe_refresh(tmp_path, now, alerts=Alerts(), held=lambda m: set(),
                             http_factory=lambda m: Http({}, now, down=True))
