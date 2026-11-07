"""Recommended production wiring of the data layer (paper trading).

``build_market_data`` returns a quality-gated ``MarketDataProvider``:

* IN: Yahoo ``.NS`` (adjusted, with split/dividend events) reconciled against
  official NSE bhavcopy closes.
* US: Yahoo, falling back to Nasdaq.com; Nasdaq is the reconciliation reference.

With ``store_path`` every source is cached in one SQLite file with provenance
and incremental updates.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from trading_system.core.models import Market

from .calendars import CalendarRegistry, default_calendars
from .http import utc_now
from .providers import (
    FallbackProvider,
    MarketRouter,
    NasdaqProvider,
    NseBhavcopyProvider,
    StoreBackedProvider,
    YahooProvider,
)
from .quality import QualityGatedProvider, QualityPolicy, QualityReport
from .store import BarStore, MemoryDocumentCache


def build_market_data(store_path: str | Path | None = None, *, calendars: CalendarRegistry | None = None,
                      now_fn: Callable[[], datetime] = utc_now, policy: QualityPolicy | None = None,
                      reconcile: bool = True,
                      on_report: Callable[[QualityReport], None] | None = None) -> QualityGatedProvider:
    calendars = calendars if calendars is not None else default_calendars()
    store = BarStore(store_path) if store_path is not None else None
    documents = store if store is not None else MemoryDocumentCache()
    common: dict[str, Any] = {"calendars": calendars, "now_fn": now_fn}
    yahoo = YahooProvider(**common)
    nasdaq = NasdaqProvider(**common)
    nse = NseBhavcopyProvider(documents=documents, **common)

    def cached(provider: Any) -> Any:
        return StoreBackedProvider(provider, store) if store is not None else provider

    primary = FallbackProvider([cached(yahoo), cached(nasdaq)], **common)
    reference = MarketRouter({Market.IN: cached(nse), Market.US: cached(nasdaq)}, **common) if reconcile else None
    return QualityGatedProvider(primary, reference=reference, policy=policy, calendars=calendars,
                                now_fn=now_fn, on_report=on_report)
