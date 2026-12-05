"""Bring Your Own Strategy (BYOS) template for Trading Desk.

Plug any custom NSE (India) or U.S. strategy into Trading Desk's fail-closed
bhavcopy/market-data pipeline, risk engine, crash-safe OMS, and ECharts dashboard.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from trading_system.core.models import Instrument, Market, TargetWeight


class EqualWeightWatchlistStrategy:
    """Minimal 2-asset equal-weight monthly strategy implementing the Strategy protocol."""

    strategy_id: str = "custom_equal_weight"

    def __init__(self, symbols: Sequence[str], market: Market = Market.US) -> None:
        exchange = "NSE" if market is Market.IN else "NYSE"
        currency = "INR" if market is Market.IN else "USD"
        self.instruments = tuple(
            Instrument(symbol=s.upper(), market=market, exchange=exchange, currency=currency)
            for s in symbols
        )

    def required_symbols(self) -> tuple[Instrument, ...]:
        return self.instruments

    def target_weights(self, as_of: date, data: Any) -> list[TargetWeight]:
        if not self.instruments:
            return []
        weight = (Decimal("0.98") / Decimal(len(self.instruments))).quantize(Decimal("0.0001"))
        return [
            TargetWeight(
                strategy_id=self.strategy_id,
                instrument=inst,
                weight=weight,
                as_of=as_of,
                reason="equal-weight custom watchlist",
            )
            for inst in self.instruments
        ]


if __name__ == "__main__":
    strat = EqualWeightWatchlistStrategy(["SPY", "QQQ"], market=Market.US)
    for tw in strat.target_weights(date(2026, 12, 4), data=None):
        print(f"{tw.instrument.symbol}: {tw.weight:.2%} ({tw.reason})")
