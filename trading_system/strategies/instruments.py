"""Default research instrument sets (``honest-test`` frozen designs) as core ``Instrument`` objects."""

from __future__ import annotations

from trading_system.core.models import Instrument, Market

# honest-test/india_momentum.py ETF_RISK / ETFS
INDIA_ETF_RISK: tuple[str, ...] = (
    "NIFTYBEES", "BANKBEES", "JUNIORBEES", "ITBEES", "PSUBNKBEES", "PHARMABEES", "MON100", "GOLDBEES",
)
INDIA_DEFENSIVE = "LIQUIDBEES"
INDIA_ETFS: tuple[str, ...] = (*INDIA_ETF_RISK, INDIA_DEFENSIVE)
INDIA_BENCHMARK = "NIFTYBEES"

# honest-test/momentum_improvements.py ETF_SYMBOLS / ETF_RISK; us_forward_paper uses ETF_RISK + BIL (no RSP)
US_ETF_SYMBOLS: tuple[str, ...] = (
    "SPY", "RSP", "QQQ", "IWM", "XLB", "XLC", "XLE", "XLF", "XLI",
    "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY", "IEF", "TLT", "BIL",
)
US_DEFENSIVE = "BIL"
US_ETF_RISK: tuple[str, ...] = tuple(symbol for symbol in US_ETF_SYMBOLS if symbol not in ("RSP", US_DEFENSIVE))
US_BENCHMARK = "SPY"

# Primary listing venues (informational; data/broker routing in this system is by symbol and market).
US_ETF_EXCHANGES: dict[str, str] = {
    "QQQ": "NASDAQ", "IEF": "NASDAQ", "TLT": "NASDAQ",
    **{symbol: "NYSEARCA" for symbol in US_ETF_SYMBOLS if symbol not in ("QQQ", "IEF", "TLT")},
}


def india_instrument(symbol: str) -> Instrument:
    return Instrument(symbol=symbol, market=Market.IN, exchange="NSE", currency="INR")


def us_instrument(symbol: str) -> Instrument:
    return Instrument(symbol=symbol, market=Market.US, exchange=US_ETF_EXCHANGES.get(symbol, "NYSE"), currency="USD")


def default_instrument(symbol: str, market: Market) -> Instrument:
    """Instrument for a symbol known only by name (e.g. a held position outside the injected universe)."""
    return india_instrument(symbol) if market is Market.IN else us_instrument(symbol)
