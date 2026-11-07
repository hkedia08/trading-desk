"""NSE symbol-change parsing, rename chains, the cached feed and listing snapshots (offline)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from trading_system.core.models import Market
from trading_system.data.errors import SchemaError, TransientSourceError
from trading_system.data.symbol_changes import (
    ListingSnapshot,
    ListingStore,
    SymbolChange,
    SymbolChangeFeed,
    parse_nse_symbol_changes,
    rename_chain,
)
from trading_system.data.universe import listed_nse_symbols, listed_us_symbols

# Shape verified against the live file (2026-11): header + DD-MON-YYYY dates, names may be blank.
LIVE_FORMAT = (
    "NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
    "Zydus Lifesciences Limited,CADILAHC,ZYDUSLIFE,07-MAR-2022\n"
    "\"Some Co, Ltd\",OLDCO,MIDCO,01-Feb-2026\n"
    "Some Co Ltd,MIDCO,NEWCO,12-MAR-2026\n"
    ",780LTFL30,799LTFL30,19-FEB-2025\n"
)


def test_parse_live_format() -> None:
    changes = parse_nse_symbol_changes("\ufeff" + LIVE_FORMAT)
    assert [(c.old, c.new, c.effective) for c in changes] == [
        ("CADILAHC", "ZYDUSLIFE", date(2022, 3, 7)), ("780LTFL30", "799LTFL30", date(2025, 2, 19)),
        ("OLDCO", "MIDCO", date(2026, 2, 1)), ("MIDCO", "NEWCO", date(2026, 3, 12))]
    assert changes[2].name == "Some Co, Ltd"
    assert changes[0].key == "IN:rename:CADILAHC:ZYDUSLIFE:2022-03-07"


def test_parse_legacy_schema() -> None:
    text = "SM_KEY_SYMBOL,SM_NAME,SM_NEW_SYMBOL,SM_APPLICABLE_FROM\nABC,Abc Ltd,XYZ,2024-05-01\n"
    assert parse_nse_symbol_changes(text) == [SymbolChange("ABC", "XYZ", date(2024, 5, 1), "Abc Ltd")]


@pytest.mark.parametrize("text", [
    "", "<html><body>Access denied</body></html>", "SYMBOL,DATE\nA,01-JAN-2024\n",
    "NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n",
    "NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n" + "x,A,B,not-a-date\n" * 5 + "x,C,D,01-JAN-2024\n",
])
def test_parse_rejects_schema_changes(text: str) -> None:
    with pytest.raises(SchemaError):
        parse_nse_symbol_changes(text)


def test_rename_chain_follows_chains_and_ignores_reused_symbols() -> None:
    changes = parse_nse_symbol_changes(LIVE_FORMAT)
    chain = rename_chain(changes, "OLDCO", after=date(2026, 1, 1), upto=date(2026, 3, 31))
    assert [c.new for c in chain] == ["MIDCO", "NEWCO"]
    assert [c.new for c in rename_chain(changes, "OLDCO", after=date(2026, 1, 1), upto=date(2026, 3, 1))] == ["MIDCO"]
    # bought (a re-used) OLDCO after the change took effect: the change is about another security
    assert rename_chain(changes, "OLDCO", after=date(2026, 2, 10), upto=date(2026, 3, 31)) == []
    assert rename_chain(changes, "CADILAHC", after=date(2026, 1, 1), upto=date(2026, 3, 31)) == []


class FakeResponse:
    def __init__(self, text: str, fetched_at: datetime) -> None:
        self.text, self.fetched_at = text, fetched_at


class FakeHttp:
    def __init__(self, text: str | None, now: datetime) -> None:
        self.text, self.now, self.calls = text, now, 0

    def get(self, url: str) -> FakeResponse:
        self.calls += 1
        if self.text is None:
            raise TransientSourceError("nse down")
        return FakeResponse(self.text, self.now)


def test_feed_caches_with_provenance_and_survives_failures(tmp_path: Path) -> None:
    now = datetime(2026, 3, 12, 11, tzinfo=UTC)
    http = FakeHttp(LIVE_FORMAT, now)
    clock = {"now": now}
    feed = SymbolChangeFeed(tmp_path, lambda: http, clock=lambda: clock["now"])
    assert len(feed.changes()) == 4 and http.calls == 1
    meta = json.loads((tmp_path / "symbolchange.json").read_text(encoding="utf-8"))
    assert meta["rows"] == 4 and len(meta["sha256"]) == 64 and meta["url"].endswith("symbolchange.csv")
    assert len(feed.changes()) == 4 and http.calls == 1  # fresh cache: no refetch

    clock["now"] = now + timedelta(days=1)
    http.text = None  # source down: keep the last good copy
    fresh = SymbolChangeFeed(tmp_path, lambda: http, clock=lambda: clock["now"])
    assert len(fresh.changes()) == 4 and http.calls == 2
    assert "error" in fresh.status

    http.text = "<html>maintenance</html>"  # garbled: rejected, old copy kept
    assert "SchemaError" in fresh.refresh(force=True)["error"]
    assert len(SymbolChangeFeed(tmp_path).cached()) == 4
    assert SymbolChangeFeed(tmp_path).changes(Market.US) == []


def test_listing_store_diffs_and_removed_registry(tmp_path: Path) -> None:
    store = ListingStore(tmp_path)
    t0 = datetime(2026, 2, 1, tzinfo=UTC)
    first = store.save(ListingSnapshot(Market.IN, t0, frozenset({"A", "B", "C", "OLD"})))
    assert first["previous"] is None and first["removed"] == []
    second = store.save(ListingSnapshot(Market.IN, t0 + timedelta(days=30), frozenset({"A", "C", "NEW", "D"})),
                        renamed={"OLD": "NEW"})
    assert second["added"] == ["D", "NEW"] and second["removed"] == ["B", "OLD"]
    assert second["renamed"] == {"OLD": "NEW"}
    removed = store.removed()
    assert removed["B"]["removed_on"] == "2026-03-03" and removed["OLD"]["renamed_to"] == "NEW"
    store.save(ListingSnapshot(Market.IN, t0 + timedelta(days=60), frozenset({"A", "B", "C", "NEW", "D"})))
    assert set(store.removed()) == {"OLD"}  # B re-listed
    latest = store.latest()
    assert latest is not None and "B" in latest.symbols
    assert len(list(tmp_path.glob("listings-*.json"))) == 3


def test_listed_symbol_sets_are_unfiltered() -> None:
    equity = ("SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
              "AAA,Aaa Ltd,EQ,01-JAN-2000,10,1,INE000A01011,10\nBBB,Bbb Ltd,SM,01-JAN-2000,10,1,INE000B01011,10\n")
    etfs = "Symbol,Underlying,SecurityName,DateofListing,MarketLot,ISINNumber,FaceValue\nNIFTYBEES,Nifty,x,,1,INF1,10\n"
    assert listed_nse_symbols(equity, etfs) == {"AAA", "BBB", "NIFTYBEES"}
    nasdaq = ("Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
              "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\nZZZT|Test|Q|Y|N|100|N|N\n"
              "File Creation Time: 0101202600:00|||||||\n")
    other = ("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
             "SPY|SPDR S&P 500|P|SPY|Y|100|N|SPY\nBRK.B|Berkshire|N|BRK.B|N|100|N|BRK=B\n")
    assert listed_us_symbols(nasdaq, other) == {"AAPL", "SPY", "BRK.B"}
