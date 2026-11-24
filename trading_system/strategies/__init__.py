"""Production ports of the frozen ``honest-test`` research strategies (paper only; no proven edge).

Every strategy implements the core ``Strategy`` protocol (``strategy_id`` + ``target_weights``) and adds
``market``, ``rebalance_due(as_of, data)``, ``compute_targets(as_of, data)`` and ``last_diagnostics``.
See ``docs/strategies.md``.
"""

from .allocator import Sleeve, SleeveAllocator, combine_sleeves
from .base import (
    BaseStrategy,
    HoldingsProvider,
    InstrumentFactory,
    PriceWindow,
    RebalancePolicy,
    RebalanceSkipped,
    SleeveStrategy,
    UniverseProvider,
)
from .etf import (
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumConfig,
    IndiaEtfDualMomentumStrategy,
    USEtfDualMomentumConfig,
    USEtfDualMomentumStrategy,
)
from .instruments import (
    INDIA_BENCHMARK,
    INDIA_DEFENSIVE,
    INDIA_ETF_RISK,
    INDIA_ETFS,
    US_BENCHMARK,
    US_DEFENSIVE,
    US_ETF_RISK,
    US_ETF_SYMBOLS,
    default_instrument,
    india_instrument,
    us_instrument,
)
from .momentum import (
    IndiaLowVolConfig,
    IndiaLowVolStrategy,
    IndiaMomentumConfig,
    IndiaMomentumStrategy,
    IndiaMomentumV1Strategy,
    USCoreSatelliteConfig,
    USCoreSatelliteStrategy,
)
from .registry import STRATEGY_MARKETS, STRATEGY_NAMES, build_strategy
from .signals import month_end_sessions, month_end_signal

__all__ = [
    "BaseStrategy", "BuyAndHoldStrategy", "HoldingsProvider", "INDIA_BENCHMARK", "INDIA_DEFENSIVE",
    "INDIA_ETFS", "INDIA_ETF_RISK", "IndiaEtfDualMomentumConfig", "IndiaEtfDualMomentumStrategy",
    "IndiaLowVolConfig", "IndiaLowVolStrategy", "IndiaMomentumConfig", "IndiaMomentumStrategy",
    "IndiaMomentumV1Strategy", "InstrumentFactory", "PriceWindow", "RebalancePolicy",
    "RebalanceSkipped", "STRATEGY_MARKETS", "STRATEGY_NAMES", "Sleeve", "SleeveAllocator", "SleeveStrategy",
    "USCoreSatelliteConfig", "USCoreSatelliteStrategy", "USEtfDualMomentumConfig", "USEtfDualMomentumStrategy",
    "US_BENCHMARK", "US_DEFENSIVE", "US_ETF_RISK", "US_ETF_SYMBOLS", "UniverseProvider", "build_strategy",
    "combine_sleeves", "default_instrument", "india_instrument", "month_end_sessions", "month_end_signal",
    "us_instrument",
]
