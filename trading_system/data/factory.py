"""Recommended wiring of the data layer (paper trading, no credentials).

``build_market_data`` returns a quality-gated ``MarketDataProvider``:

* IN: official NSE bhavcopy prices (CM-archive fallback) adjusted with corporate actions verified against
  those prices (``nse_official``), cross-checked against Yahoo ``.NS``; Yahoo serves when the official
  source cannot (then reconciled against the raw bhavcopy).
* US: Yahoo, falling back to Nasdaq.com; Nasdaq is the reconciliation reference.

With ``store_path`` every source is cached in one SQLite file with provenance
and incremental updates.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from trading_system.core.clock import utc_now
from trading_system.core.models import Market

from .calendars import CalendarRegistry, default_calendars
from .providers import (
    FallbackProvider,
    MarketRouter,
    NasdaqProvider,
    NseBhavcopyProvider,
    StoreBackedProvider,
    YahooProvider,
)
from .providers.composite import SourceAwareReference
from .providers.official import OfficialAdjustedProvider
from .quality import QualityGatedProvider, QualityPolicy, QualityReport
from .store import BarStore, MemoryDocumentCache


def build_market_data(store_path: str | Path | None = None, *, calendars: CalendarRegistry | None = None,
                      now_fn: Callable[[], datetime] = utc_now, policy: QualityPolicy | None = None,
                      reconcile: bool = True,
                      on_report: Callable[[QualityReport], None] | None = None) -> QualityGatedProvider:
    from .nse_archive import NseBhavcopyArchive

    calendars = calendars if calendars is not None else default_calendars()
    store = BarStore(store_path) if store_path is not None else None
    documents = store if store is not None else MemoryDocumentCache()
    common: dict[str, Any] = {"calendars": calendars, "now_fn": now_fn}
    yahoo = YahooProvider(**common)
    nasdaq = NasdaqProvider(**common)
    nse = NseBhavcopyProvider(documents=documents, **common)
    nse.archive = NseBhavcopyArchive(nse.http, documents=documents, calendars=calendars, now_fn=now_fn)

    def cached(provider: Any) -> Any:
        return StoreBackedProvider(provider, store) if store is not None else provider

    yahoo_c, nasdaq_c, nse_c = cached(yahoo), cached(nasdaq), cached(nse)
    official = OfficialAdjustedProvider(nse_c, yahoo_c, calendars=calendars, now_fn=now_fn)
    primary = FallbackProvider([official, yahoo_c, nasdaq_c], **common)
    reference = MarketRouter({Market.IN: SourceAwareReference(nse_c, {"nse_official": yahoo_c}, **common),
                              Market.US: nasdaq_c}, **common) if reconcile else None
    return QualityGatedProvider(primary, reference=reference, policy=policy, calendars=calendars,
                                now_fn=now_fn, on_report=on_report)
