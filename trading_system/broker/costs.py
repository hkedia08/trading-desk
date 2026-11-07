"""Statutory/regulatory transaction cost models for Indian delivery equity and U.S. equities.

Rates are dated, sourced and overridable; they are *current-rate* estimates, not contract-note
reconstructions. Re-verify sources before relying on them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Protocol

from trading_system.core.models import Instrument, Market, Side

CENT = Decimal("0.01")
RUPEE = Decimal("1")


@dataclass(frozen=True)
class CostBreakdown:
    currency: str
    items: Mapping[str, Decimal] = field(default_factory=dict)

    @property
    def total(self) -> Decimal:
        return sum(self.items.values(), Decimal("0")).quantize(CENT)


class CostModel(Protocol):
    currency: str

    def fees(self, instrument: Instrument, side: Side, quantity: int, price: Decimal, *,
             first_sell_today: bool = True) -> CostBreakdown: ...

    def slippage_bps(self, instrument: Instrument, side: Side) -> Decimal: ...


class IndiaSecurityKind(Enum):
    STOCK = "stock"
    EQUITY_ETF = "equity_etf"
    NON_EQUITY_ETF = "non_equity_etf"


DEFAULT_INDIA_KINDS: Mapping[str, IndiaSecurityKind] = {
    **{s: IndiaSecurityKind.EQUITY_ETF for s in
       ("NIFTYBEES", "BANKBEES", "JUNIORBEES", "ITBEES", "PSUBNKBEES", "PHARMABEES")},
    **{s: IndiaSecurityKind.NON_EQUITY_ETF for s in ("MON100", "GOLDBEES", "LIQUIDBEES")},
}


@dataclass(frozen=True)
class IndiaRates:
    """Zerodha equity-delivery (CNC) schedule, mirroring honest-test/india_momentum.trade_cost."""

    as_of: date = date(2026, 11, 7)
    brokerage: Decimal = Decimal("0")
    stt_stock: Decimal = Decimal("0.001")            # 0.1% buy and sell
    stt_equity_etf_sell: Decimal = Decimal("0.00001")  # 0.001% sell only
    stamp_duty_buy: Decimal = Decimal("0.00015")     # 0.015% buy
    exchange_txn: Mapping[str, Decimal] = field(default_factory=lambda: {
        "NSE": Decimal("0.0000307"), "BSE": Decimal("0.0000375")})
    sebi_fee: Decimal = Decimal("0.000001")          # INR10 per crore
    ipft: Decimal = Decimal("0.0000000001")          # INR0.01 per crore (NSE)
    gst: Decimal = Decimal("0.18")
    dp_charge: Decimal = Decimal("13")               # per scrip per day on sell
    dp_overrides: Mapping[str, Decimal] = field(default_factory=lambda: {"LIQUIDBEES": Decimal("9.50")})
    sources: tuple[str, ...] = (
        "https://www.nse.in/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies",
        "https://zerodha.com/charges/",
        "https://support.zerodha.com/category/account-opening/resident-individual/ri-charges/articles/stt-etfs",
        "honest-test/README.md (cost sensitivity, checked 2026-11-07)",
    )


class IndiaCostModel:
    currency = "INR"

    def __init__(self, rates: IndiaRates | None = None, *,
                 security_kinds: Mapping[str, IndiaSecurityKind] | None = None,
                 default_kind: IndiaSecurityKind = IndiaSecurityKind.STOCK,
                 stock_slippage_bps: Decimal = Decimal("25"),
                 etf_slippage_bps: Decimal = Decimal("10"),
                 slippage_overrides: Mapping[str, Decimal] | None = None) -> None:
        self.rates = rates or IndiaRates()
        self.security_kinds = dict(DEFAULT_INDIA_KINDS if security_kinds is None else security_kinds)
        self.default_kind = default_kind
        self.stock_slippage_bps = stock_slippage_bps
        self.etf_slippage_bps = etf_slippage_bps
        self.slippage_overrides = dict(slippage_overrides or {})

    def kind(self, instrument: Instrument) -> IndiaSecurityKind:
        return self.security_kinds.get(instrument.symbol, self.default_kind)

    def fees(self, instrument: Instrument, side: Side, quantity: int, price: Decimal, *,
             first_sell_today: bool = True) -> CostBreakdown:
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
        brokerage = r.brokerage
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
    """Commission-free retail broker plus pass-through SEC Section 31 and FINRA TAF on sells."""

    as_of: date = date(2026, 11, 7)
    commission_per_order: Decimal = Decimal("0")
    sec_fee_per_million: Decimal = Decimal("20.60")   # effective 2026-04-04 (FY2026 order)
    finra_taf_per_share: Decimal = Decimal("0.000195")  # 2026 schedule
    finra_taf_max: Decimal = Decimal("9.79")
    sources: tuple[str, ...] = (
        "https://www.finra.org/rules-guidance/notices/information-notice-20260317",
        "SEC Order Making FY2026 Annual Adjustments to Transaction Fee Rates, 91 FR 10643 (FR Doc 2026-04233)",
        "https://www.finra.org/rules-guidance/rule-filings/sr-finra-2024-019/fee-adjustment-schedule",
    )


class USCostModel:
    currency = "USD"

    def __init__(self, rates: USRates | None = None, *, slippage_bps_default: Decimal = Decimal("5"),
                 slippage_overrides: Mapping[str, Decimal] | None = None) -> None:
        self.rates = rates or USRates()
        self.slippage_bps_default = slippage_bps_default
        self.slippage_overrides = dict(slippage_overrides or {})

    def fees(self, instrument: Instrument, side: Side, quantity: int, price: Decimal, *,
             first_sell_today: bool = True) -> CostBreakdown:
        if instrument.market is not Market.US:
            raise ValueError(f"USCostModel cannot price {instrument.market.value} instrument")
        if quantity < 0 or price < 0:
            raise ValueError("quantity and price must be non-negative")
        r = self.rates
        if quantity == 0:
            return CostBreakdown(self.currency, {})
        items = {"commission": r.commission_per_order, "sec_fee": Decimal("0"),
                 "finra_taf": Decimal("0")}
        if side is Side.SELL:
            notional = Decimal(quantity) * price
            # Brokers round both regulatory fees up to the next cent.
            items["sec_fee"] = (notional * r.sec_fee_per_million / Decimal(1_000_000)).quantize(
                CENT, rounding=ROUND_CEILING)
            items["finra_taf"] = min(Decimal(quantity) * r.finra_taf_per_share, r.finra_taf_max).quantize(
                CENT, rounding=ROUND_CEILING)
        return CostBreakdown(self.currency, {k: v.quantize(CENT) for k, v in items.items()})

    def slippage_bps(self, instrument: Instrument, side: Side) -> Decimal:
        return self.slippage_overrides.get(instrument.symbol, self.slippage_bps_default)


def cost_model_for(market: Market) -> CostModel:
    return IndiaCostModel() if market is Market.IN else USCostModel()
