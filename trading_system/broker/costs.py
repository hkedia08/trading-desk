"""Statutory/regulatory transaction cost models for Indian delivery equity and U.S. equities.

Rates are dated, sourced and overridable; they are *current-rate* estimates, not contract-note
reconstructions. Default values come from the single dated registry
``trading_system/reference/rates.toml`` (see docs/reference-rates.md); a monthly maintenance job
alerts when they are due for re-verification or a source page changed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Protocol

from trading_system.core.models import Instrument, Market, Side
from trading_system.core.quantity import Quantity
from trading_system.reference import RateRegistry, load_rates

CENT = Decimal("0.01")
RUPEE = Decimal("1")

RATES: RateRegistry = load_rates()

# Registry ids behind the IndiaRates / USRates defaults (and their cost-model slippage defaults).
INDIA_RATE_IDS: tuple[str, ...] = (
    "india.brokerage.delivery", "india.stt.stock", "india.stt.equity_etf_sell", "india.stamp_duty.buy",
    "india.exchange_txn", "india.sebi_fee", "india.ipft", "india.gst", "india.dp_charge",
    "india.dp_charge.liquidbees",
)
US_RATE_IDS: tuple[str, ...] = ("us.commission", "us.sec_section31_fee", "us.finra_taf")


def _as_of(ids: tuple[str, ...]) -> date:
    return min(RATES[i].verified_on for i in ids)


def _sources(ids: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(url for i in ids for url in RATES[i].urls))


# Module-level defaults read once from the registry (dataclass/argument defaults must be constants).
_IN_AS_OF = _as_of(INDIA_RATE_IDS)
_IN_BROKERAGE = RATES.value("india.brokerage.delivery")
_IN_STT_STOCK = RATES.value("india.stt.stock")
_IN_STT_EQUITY_ETF_SELL = RATES.value("india.stt.equity_etf_sell")
_IN_STAMP_DUTY_BUY = RATES.value("india.stamp_duty.buy")
_IN_EXCHANGE_TXN = dict(RATES["india.exchange_txn"].values)
_IN_SEBI_FEE = RATES.value("india.sebi_fee")
_IN_IPFT = RATES.value("india.ipft")
_IN_GST = RATES.value("india.gst")
_IN_DP_CHARGE = RATES.value("india.dp_charge")
_IN_DP_OVERRIDES = {"LIQUIDBEES": RATES.value("india.dp_charge.liquidbees")}
_IN_SOURCES = _sources(INDIA_RATE_IDS)
_IN_STOCK_SLIPPAGE_BPS = RATES.value("slippage.india", "stock_bps")
_IN_ETF_SLIPPAGE_BPS = RATES.value("slippage.india", "etf_bps")
_US_AS_OF = _as_of(US_RATE_IDS)
_US_COMMISSION = RATES.value("us.commission")
_US_SEC_FEE_PER_MILLION = RATES.value("us.sec_section31_fee")
_US_FINRA_TAF_PER_SHARE = RATES.value("us.finra_taf", "per_share")
_US_FINRA_TAF_MAX = RATES.value("us.finra_taf", "max_per_trade")
_US_SOURCES = _sources(US_RATE_IDS)
_US_SLIPPAGE_BPS = RATES.value("slippage.us", "default_bps")


@dataclass(frozen=True)
class CostBreakdown:
    currency: str
    items: Mapping[str, Decimal] = field(default_factory=dict)

    @property
    def total(self) -> Decimal:
        return sum(self.items.values(), Decimal("0")).quantize(CENT)


class CostModel(Protocol):
    currency: str

    def fees(self, instrument: Instrument, side: Side, quantity: Quantity, price: Decimal, *,
             first_sell_today: bool = True, first_fill_of_order: bool = True) -> CostBreakdown: ...

    def slippage_bps(self, instrument: Instrument, side: Side) -> Decimal: ...


class IndiaSecurityKind(Enum):
    STOCK = "stock"
    EQUITY_ETF = "equity_etf"
    NON_EQUITY_ETF = "non_equity_etf"


DEFAULT_INDIA_KINDS: Mapping[str, IndiaSecurityKind] = {
    **dict.fromkeys(("NIFTYBEES", "BANKBEES", "JUNIORBEES", "ITBEES", "PSUBNKBEES", "PHARMABEES"),
                    IndiaSecurityKind.EQUITY_ETF),
    **dict.fromkeys(("MON100", "GOLDBEES", "LIQUIDBEES"), IndiaSecurityKind.NON_EQUITY_ETF),
}


@dataclass(frozen=True)
class IndiaRates:
    """Zerodha equity-delivery (CNC) schedule, mirroring honest-test/india_momentum.trade_cost.

    Defaults come from the rate registry (``trading_system/reference/rates.toml``); pass explicit
    values to override. ``as_of`` is the oldest ``verified_on`` among the registry entries used.
    """

    as_of: date = _IN_AS_OF
    brokerage: Decimal = _IN_BROKERAGE
    stt_stock: Decimal = _IN_STT_STOCK                       # 0.1% buy and sell
    stt_equity_etf_sell: Decimal = _IN_STT_EQUITY_ETF_SELL   # 0.001% sell only
    stamp_duty_buy: Decimal = _IN_STAMP_DUTY_BUY             # 0.015% buy
    exchange_txn: Mapping[str, Decimal] = field(default_factory=lambda: dict(_IN_EXCHANGE_TXN))  # NSE / BSE
    sebi_fee: Decimal = _IN_SEBI_FEE                         # INR10 per crore
    ipft: Decimal = _IN_IPFT                                 # INR0.01 per crore (NSE)
    gst: Decimal = _IN_GST
    dp_charge: Decimal = _IN_DP_CHARGE                       # per scrip per day on sell
    dp_overrides: Mapping[str, Decimal] = field(default_factory=lambda: dict(_IN_DP_OVERRIDES))
    sources: tuple[str, ...] = _IN_SOURCES


class IndiaCostModel:
    currency = "INR"

    def __init__(self, rates: IndiaRates | None = None, *,
                 security_kinds: Mapping[str, IndiaSecurityKind] | None = None,
                 default_kind: IndiaSecurityKind = IndiaSecurityKind.STOCK,
                 stock_slippage_bps: Decimal = _IN_STOCK_SLIPPAGE_BPS,
                 etf_slippage_bps: Decimal = _IN_ETF_SLIPPAGE_BPS,
                 slippage_overrides: Mapping[str, Decimal] | None = None) -> None:
        self.rates = rates or IndiaRates()
        self.security_kinds = dict(DEFAULT_INDIA_KINDS if security_kinds is None else security_kinds)
        self.default_kind = default_kind
        self.stock_slippage_bps = stock_slippage_bps
        self.etf_slippage_bps = etf_slippage_bps
        self.slippage_overrides = dict(slippage_overrides or {})

    def kind(self, instrument: Instrument) -> IndiaSecurityKind:
        return self.security_kinds.get(instrument.symbol, self.default_kind)

    def fees(self, instrument: Instrument, side: Side, quantity: Quantity, price: Decimal, *,
             first_sell_today: bool = True, first_fill_of_order: bool = True) -> CostBreakdown:
        if instrument.market is not Market.IN:
            raise ValueError(f"IndiaCostModel cannot price {instrument.market.value} instrument")
        if quantity < 0 or price < 0:
            raise ValueError("quantity and price must be non-negative")
        r = self.rates
        notional = Decimal(quantity) * price
        if notional == 0:
            return CostBreakdown(self.currency, {})
        kind = self.kind(instrument)
        if kind is IndiaSecurityKind.STOCK:
            stt_rate = r.stt_stock
        elif kind is IndiaSecurityKind.EQUITY_ETF and side is Side.SELL:
            stt_rate = r.stt_equity_etf_sell
        else:
            stt_rate = Decimal("0")
        txn_rate = r.exchange_txn.get(instrument.exchange.upper(), r.exchange_txn["NSE"])
        exchange = notional * txn_rate
        sebi = notional * r.sebi_fee
        ipft = notional * r.ipft if instrument.exchange.upper() == "NSE" else Decimal("0")
        # Brokerage is charged once per order: later partial fills of the same order pay none.
        brokerage = r.brokerage if first_fill_of_order else Decimal("0")
        dp = Decimal("0")
        if side is Side.SELL and first_sell_today:
            dp = r.dp_overrides.get(instrument.symbol, r.dp_charge)
        items = {
            "brokerage": brokerage,
            # Contract notes round STT to the nearest rupee.
            "stt": (notional * stt_rate).quantize(RUPEE, rounding=ROUND_HALF_UP),
            "stamp_duty": notional * r.stamp_duty_buy if side is Side.BUY else Decimal("0"),
            "exchange_txn": exchange,
            "sebi_fee": sebi,
            "ipft": ipft,
            "dp_charge": dp,
            "gst": r.gst * (brokerage + exchange + sebi + ipft + dp),
        }
        return CostBreakdown(self.currency, {k: v.quantize(CENT, rounding=ROUND_HALF_UP)
                                             for k, v in items.items()})

    def slippage_bps(self, instrument: Instrument, side: Side) -> Decimal:
        if instrument.symbol in self.slippage_overrides:
            return self.slippage_overrides[instrument.symbol]
        if self.kind(instrument) is IndiaSecurityKind.STOCK:
            return self.stock_slippage_bps
        return self.etf_slippage_bps


@dataclass(frozen=True)
class USRates:
    """Commission-free retail broker plus pass-through SEC Section 31 and FINRA TAF on sells.

    Defaults come from the rate registry (``trading_system/reference/rates.toml``); overridable.
    """

    as_of: date = _US_AS_OF
    commission_per_order: Decimal = _US_COMMISSION
    sec_fee_per_million: Decimal = _US_SEC_FEE_PER_MILLION   # FY2026 order, from 2026-04-04
    finra_taf_per_share: Decimal = _US_FINRA_TAF_PER_SHARE   # 2026 schedule
    finra_taf_max: Decimal = _US_FINRA_TAF_MAX
    sources: tuple[str, ...] = _US_SOURCES


class USCostModel:
    currency = "USD"

    def __init__(self, rates: USRates | None = None, *,
                 slippage_bps_default: Decimal = _US_SLIPPAGE_BPS,
                 slippage_overrides: Mapping[str, Decimal] | None = None) -> None:
        self.rates = rates or USRates()
        self.slippage_bps_default = slippage_bps_default
        self.slippage_overrides = dict(slippage_overrides or {})

    def fees(self, instrument: Instrument, side: Side, quantity: Quantity, price: Decimal, *,
             first_sell_today: bool = True, first_fill_of_order: bool = True) -> CostBreakdown:
        if instrument.market is not Market.US:
            raise ValueError(f"USCostModel cannot price {instrument.market.value} instrument")
        if quantity < 0 or price < 0:
            raise ValueError("quantity and price must be non-negative")
        r = self.rates
        if quantity == 0:
            return CostBreakdown(self.currency, {})
        # The per-order commission is charged once per order, not again on each partial fill.
        commission = r.commission_per_order if first_fill_of_order else Decimal("0")
        items = {"commission": commission, "sec_fee": Decimal("0"),
                 "finra_taf": Decimal("0")}
        if side is Side.SELL:
            notional = Decimal(quantity) * price
            # Brokers round both regulatory fees up to the next cent.
            items["sec_fee"] = (notional * r.sec_fee_per_million / Decimal(1_000_000)).quantize(
                CENT, rounding=ROUND_CEILING)
            # FINRA TAF is per share, fractional shares included, rounded up to the cent (min $0.01).
            items["finra_taf"] = min(Decimal(quantity) * r.finra_taf_per_share, r.finra_taf_max).quantize(
                CENT, rounding=ROUND_CEILING)
        return CostBreakdown(self.currency, {k: v.quantize(CENT) for k, v in items.items()})

    def slippage_bps(self, instrument: Instrument, side: Side) -> Decimal:
        return self.slippage_overrides.get(instrument.symbol, self.slippage_bps_default)


def cost_model_for(market: Market) -> CostModel:
    return IndiaCostModel() if market is Market.IN else USCostModel()
