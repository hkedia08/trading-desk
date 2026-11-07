"""Guard: broker cost defaults come from the rate registry and still equal the original hard-coded values."""

from dataclasses import fields
from datetime import date
from decimal import Decimal

from trading_system.broker.costs import (
    INDIA_RATE_IDS,
    US_RATE_IDS,
    IndiaCostModel,
    IndiaRates,
    USCostModel,
    USRates,
)
from trading_system.reference import load_rates

# Values hard-coded in costs.py before the registry existed. Changing one is a deliberate act:
# update trading_system/reference/rates.toml (with verified_on and sources) AND this table.
ORIGINAL_INDIA = {
    "brokerage": Decimal("0"),
    "stt_stock": Decimal("0.001"),
    "stt_equity_etf_sell": Decimal("0.00001"),
    "stamp_duty_buy": Decimal("0.00015"),
    "exchange_txn": {"NSE": Decimal("0.0000307"), "BSE": Decimal("0.0000375")},
    "sebi_fee": Decimal("0.000001"),
    "ipft": Decimal("0.0000000001"),
    "gst": Decimal("0.18"),
    "dp_charge": Decimal("13"),
    "dp_overrides": {"LIQUIDBEES": Decimal("9.50")},
}
ORIGINAL_US = {
    "commission_per_order": Decimal("0"),
    "sec_fee_per_million": Decimal("20.60"),
    "finra_taf_per_share": Decimal("0.000195"),
    "finra_taf_max": Decimal("9.79"),
}
ORIGINAL_SLIPPAGE = {"in_stock": Decimal("25"), "in_etf": Decimal("10"), "us": Decimal("5")}


def test_india_defaults_equal_registry_and_original_values():
    reg = load_rates()
    r = IndiaRates()
    from_registry = {
        "brokerage": reg.value("india.brokerage.delivery"),
        "stt_stock": reg.value("india.stt.stock"),
        "stt_equity_etf_sell": reg.value("india.stt.equity_etf_sell"),
        "stamp_duty_buy": reg.value("india.stamp_duty.buy"),
        "exchange_txn": dict(reg["india.exchange_txn"].values),
        "sebi_fee": reg.value("india.sebi_fee"),
        "ipft": reg.value("india.ipft"),
        "gst": reg.value("india.gst"),
        "dp_charge": reg.value("india.dp_charge"),
        "dp_overrides": {"LIQUIDBEES": reg.value("india.dp_charge.liquidbees")},
    }
    numeric = {f.name for f in fields(IndiaRates)} - {"as_of", "sources"}
    assert numeric == set(ORIGINAL_INDIA)
    for name in numeric:
        actual = getattr(r, name)
        actual = dict(actual) if isinstance(actual, dict) else actual
        assert actual == from_registry[name] == ORIGINAL_INDIA[name], name


def test_us_defaults_equal_registry_and_original_values():
    reg = load_rates()
    r = USRates()
    from_registry = {
        "commission_per_order": reg.value("us.commission"),
        "sec_fee_per_million": reg.value("us.sec_section31_fee"),
        "finra_taf_per_share": reg.value("us.finra_taf", "per_share"),
        "finra_taf_max": reg.value("us.finra_taf", "max_per_trade"),
    }
    numeric = {f.name for f in fields(USRates)} - {"as_of", "sources"}
    assert numeric == set(ORIGINAL_US)
    for name in numeric:
        assert getattr(r, name) == from_registry[name] == ORIGINAL_US[name], name


def test_slippage_defaults_equal_registry_and_original_values():
    reg = load_rates()
    india, us = IndiaCostModel(), USCostModel()
    assert india.stock_slippage_bps == reg.value("slippage.india", "stock_bps") == ORIGINAL_SLIPPAGE["in_stock"]
    assert india.etf_slippage_bps == reg.value("slippage.india", "etf_bps") == ORIGINAL_SLIPPAGE["in_etf"]
    assert us.slippage_bps_default == reg.value("slippage.us", "default_bps") == ORIGINAL_SLIPPAGE["us"]


def test_as_of_and_sources_come_from_registry():
    reg = load_rates()
    assert IndiaRates().as_of == min(reg[i].verified_on for i in INDIA_RATE_IDS)
    assert USRates().as_of == min(reg[i].verified_on for i in US_RATE_IDS)
    assert IndiaRates().as_of <= date.today()
    for rates, ids in ((IndiaRates(), INDIA_RATE_IDS), (USRates(), US_RATE_IDS)):
        assert rates.sources
        assert all(s.startswith("https://") for s in rates.sources)
        assert set(rates.sources) == {u for i in ids for u in reg[i].urls}


def test_rates_remain_overridable_and_defaults_not_shared():
    custom = IndiaRates(stt_stock=Decimal("0.002"), exchange_txn={"NSE": Decimal("0.00004")})
    assert custom.stt_stock == Decimal("0.002")
    assert custom.exchange_txn == {"NSE": Decimal("0.00004")}
    a, b = IndiaRates(), IndiaRates()
    assert a.exchange_txn is not b.exchange_txn
    a.exchange_txn["NSE"] = Decimal("1")  # type: ignore[index]
    assert IndiaRates().exchange_txn["NSE"] == Decimal("0.0000307")
    assert USRates(sec_fee_per_million=Decimal("27.80")).sec_fee_per_million == Decimal("27.80")
    assert IndiaCostModel(stock_slippage_bps=Decimal("40")).stock_slippage_bps == Decimal("40")
