"""Stateless, in-memory Interactive Backtest Lab engine for NSE and U.S. equities.

Runs pure read-only simulations with zero mutation of SQLite ledgers or filesystem state:
* Strict ticker validation (SSRF defense) and polite 15-minute in-memory TTL cache over
  Yahoo Finance daily OHLCV bars, with an explicitly selected synthetic preview mode.
* Statutory 2026 India NSE delivery/intraday cost model (via ``trading_system.broker.costs``
  and ``trading_system/reference/rates.toml``) alongside U.S. zero-commission + SEC/FINRA fees.
* Five systematic strategies including a Multi-Timeframe SMA Regime + Momentum composer.
* Institutional tearsheet metrics, 500-path block-bootstrap Monte Carlo drawdown cones,
  monthly returns heatmap, and calibrated TradeGate ``policy.yaml`` export.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests

from trading_system.broker.costs import (
    CENT,
    DEFAULT_INDIA_KINDS,
    RUPEE,
    IndiaCostModel,
    IndiaRates,
    IndiaSecurityKind,
    USCostModel,
    USRates,
)
from trading_system.core.models import Instrument, Market, Side
from trading_system.ui.release import ENGINE_VERSION, KNOWN_ENGINE_VERSIONS, release_info

SYMBOL_RE = re.compile(r"^[A-Z0-9^.\-]{1,20}$")
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
TRADEGATE_URL = "https://hkedia08-tradegate.hf.space"
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

VALID_RANGES: tuple[str, ...] = ("1y", "2y", "5y")
RANGE_BARS: Mapping[str, int] = {"1y": 252, "2y": 504, "5y": 1260}
CACHE_TTL_S = 900.0  # 15 minutes
MAX_CACHE_ENTRIES = 128

QUICK_PICKS: tuple[dict[str, str], ...] = (
    {"symbol": "RELIANCE.NS", "label": "Reliance", "market": "IN", "kind": "stock"},
    {"symbol": "TCS.NS", "label": "TCS", "market": "IN", "kind": "stock"},
    {"symbol": "HDFCBANK.NS", "label": "HDFC Bank", "market": "IN", "kind": "stock"},
    {"symbol": "INFY.NS", "label": "Infosys", "market": "IN", "kind": "stock"},
    {"symbol": "^NSEI", "label": "Nifty 50", "market": "IN", "kind": "index"},
    {"symbol": "NIFTYBEES.NS", "label": "Nifty BeES", "market": "IN", "kind": "equity_etf"},
    {"symbol": "SPY", "label": "S&P 500", "market": "US", "kind": "etf"},
    {"symbol": "QQQ", "label": "Nasdaq-100", "market": "US", "kind": "etf"},
    {"symbol": "NVDA", "label": "NVIDIA", "market": "US", "kind": "stock"},
    {"symbol": "AAPL", "label": "Apple", "market": "US", "kind": "stock"},
    {"symbol": "MSFT", "label": "Microsoft", "market": "US", "kind": "stock"},
)

STRATEGIES: tuple[dict[str, str], ...] = (
    {
        "id": "mtf_regime_momentum",
        "name": "SMA Regime + Momentum (Multi-Timeframe)",
        "short": "MTF SMA + EMA",
        "description": "Weekly trend + adaptive 60-200 session SMA filter + daily fast/slow EMA crossover.",
    },
    {
        "id": "dual_ema",
        "name": "Dual-EMA Trend Following",
        "short": "Dual-EMA Trend",
        "description": "Long when fast EMA crosses above slow EMA; flat on bearish crossover or stop/target.",
    },
    {
        "id": "rsi_reversion",
        "name": "RSI Mean Reversion",
        "short": "RSI Reversion",
        "description": "Buys short-term oversold pullbacks (Wilder RSI <= oversold) and exits on overbought bounce.",
    },
    {
        "id": "bollinger_breakout",
        "name": "Bollinger Band Breakout",
        "short": "Bollinger Breakout",
        "description": "Enters on upper 2-sigma breakout above rolling mean; exits below midline or stop/target.",
    },
    {
        "id": "vol_target_trend",
        "name": "Volatility-Targeted Trend (15% Vol Target)",
        "short": "Vol-Target Trend",
        "description": (
            "Trend filter with dynamic 20-day inverse-volatility sizing that automatically de-risks in spikes."
        ),
    },
)
STRATEGY_IDS = frozenset(s["id"] for s in STRATEGIES)

COST_MODES: tuple[dict[str, str], ...] = (
    {
        "id": "india_delivery",
        "label": "India NSE Delivery (CNC · 2026 SEBI)",
        "market": "IN",
        "summary": "0.1% STT buy & sell, 0.015% stamp, NSE txn, SEBI fee, ₹13 DP, 18% GST + slippage",
    },
    {
        "id": "india_intraday",
        "label": "India NSE Intraday (MIS · 2026 SEBI)",
        "market": "IN",
        "summary": "₹20/0.03% brokerage, 0.025% sell STT, 0.003% stamp, NSE txn, SEBI fee, 18% GST + slippage",
    },
    {
        "id": "us_zero",
        "label": "U.S. Equities (Zero Commission · FY26 SEC/FINRA)",
        "market": "US",
        "summary": "$0 commission + FY2026 SEC Sec.31 ($20.60/M) + FINRA TAF + slippage",
    },
    {
        "id": "none",
        "label": "Zero Friction (Gross Benchmark Only)",
        "market": "ANY",
        "summary": "No fees or slippage (gross simulation)",
    },
)
COST_MODE_IDS = frozenset(c["id"] for c in COST_MODES)

# Baseline prices & annualized drift/vol profiles for explicitly selected synthetic previews.
_FALLBACK_PROFILES: Mapping[str, tuple[float, float, float]] = {
    "RELIANCE.NS": (1320.0, 0.14, 0.23),
    "TCS.NS": (3950.0, 0.11, 0.21),
    "HDFCBANK.NS": (1690.0, 0.12, 0.20),
    "INFY.NS": (1760.0, 0.12, 0.24),
    "^NSEI": (23800.0, 0.13, 0.15),
    "NIFTYBEES.NS": (268.0, 0.13, 0.15),
    "SPY": (560.0, 0.12, 0.16),
    "QQQ": (485.0, 0.16, 0.21),
    "NVDA": (124.0, 0.34, 0.44),
    "AAPL": (222.0, 0.15, 0.24),
    "MSFT": (428.0, 0.16, 0.23),
}


class LabValidationError(ValueError):
    """Raised when user-supplied backtest parameters fail strict validation."""


class LabDataUnavailable(Exception):
    """Market data failed; a synthetic preview requires a separate explicit request."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        super().__init__(
            f"Market data is unavailable for {symbol}. No new backtest was produced. "
            "Retry market data, check the ticker, or explicitly run a synthetic sample instead."
        )


@dataclass(frozen=True)
class LabParams:
    symbol: str = "RELIANCE.NS"
    strategy: str = "mtf_regime_momentum"
    range_key: str = "2y"
    market: str = "AUTO"
    cost_mode: str = "AUTO"
    capital: float | None = None
    fast_window: int = 20
    slow_window: int = 60
    rsi_period: int = 14
    rsi_oversold: float = 32.0
    rsi_overbought: float = 70.0
    stop_loss_pct: float = 8.0
    take_profit_pct: float = 22.0
    position_size_pct: float = 95.0
    slippage_bps: float | None = None
    benchmark: str = "AUTO"
    mc_paths: int = 500
    seed: int = 42
    offline: bool = False
    # Replays a saved synthetic window; never applies to market data.
    end_date: str | None = None


@dataclass(frozen=True)
class SeriesResult:
    symbol: str
    frame: pd.DataFrame
    source: str  # "live_yahoo" | "cached_yahoo" | "offline_fallback"
    badge: str  # "Live Market Data" | "Live Market Data · 15m Cache" | "Offline Synthetic Preview"
    note: str = ""


class LabCounters:
    """Thread-safe cookieless in-memory counters for Backtest Lab usage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._backtests = 0
        self._policy_exports = 0

    def inc_backtest(self) -> int:
        with self._lock:
            self._backtests += 1
            return self._backtests

    def inc_policy_export(self) -> int:
        with self._lock:
            self._policy_exports += 1
            return self._policy_exports

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "lab_backtests_run": self._backtests,
                "policy_exports": self._policy_exports,
            }


class MarketDataCache:
    """Bounded 15-minute in-memory TTL cache for Yahoo Finance daily OHLCV bars."""

    def __init__(self, *, ttl_s: float = CACHE_TTL_S, max_entries: int = MAX_CACHE_ENTRIES) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, str], tuple[float, pd.DataFrame]] = OrderedDict()

    def get(self, symbol: str, range_key: str) -> pd.DataFrame | None:
        key = (symbol, range_key)
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, frame = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return frame.copy()

    def put(self, symbol: str, range_key: str, frame: pd.DataFrame) -> None:
        key = (symbol, range_key)
        expires_at = time.monotonic() + self._ttl_s
        with self._lock:
            self._store[key] = (expires_at, frame.copy())
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def size(self) -> int:
        with self._lock:
            return len(self._store)


LAB_CACHE = MarketDataCache()
LAB_COUNTERS = LabCounters()


# --------------------------------------------------------------------------- Validation & helpers


def validate_symbol(raw: str, *, allow_none: bool = False) -> str:
    """Strictly validate a ticker symbol against ``^[A-Z0-9^.\\-]{1,20}$`` (SSRF-safe)."""
    stripped = (raw or "").strip()
    cleaned = stripped.upper()
    if allow_none and stripped.isascii() and cleaned in ("", "NONE", "OFF"):
        return ""
    if (not stripped.isascii() or not cleaned or ".." in cleaned or cleaned.startswith((".", "-"))
            or not SYMBOL_RE.fullmatch(cleaned)):
        raise LabValidationError(
            f"Invalid ticker {raw!r}. Use 1-20 chars matching ^[A-Z0-9^.-]{{1,20}}$ (e.g. RELIANCE.NS, ^NSEI, NVDA)."
        )
    return cleaned


def infer_market(symbol: str, requested: str = "AUTO") -> str:
    """The ticker's market; an explicit IN/US request must agree with it (fees, currency and policy follow it)."""
    sym = symbol.upper()
    if sym.endswith((".NS", ".BO")) or sym in ("^NSEI", "^BSESN", "^NSEBANK", "^CNXIT") or sym.startswith("NIFTY"):
        market = "IN"
    else:
        market = "US"
    req = (requested or "AUTO").strip().upper()
    if req in ("IN", "US") and req != market:
        raise LabValidationError(
            f"Market {req} does not match ticker {sym} ({market} listing). Use .NS or .BO for Indian listings, "
            "or leave the market on Auto."
        )
    return market


def _strip_exchange_suffix(symbol: str) -> str:
    upper = symbol.upper()
    for suffix in (".NS", ".BO"):
        if upper.endswith(suffix):
            return upper[: -len(suffix)]
    return upper


def _infer_india_kind(symbol: str) -> IndiaSecurityKind:
    base = _strip_exchange_suffix(symbol)
    if base in DEFAULT_INDIA_KINDS:
        return DEFAULT_INDIA_KINDS[base]
    if base.endswith("BEES") or "ETF" in base or base.startswith("^"):
        return IndiaSecurityKind.EQUITY_ETF
    return IndiaSecurityKind.STOCK


def _parse_int(raw: Any, default: int, lo: int, hi: int, name: str) -> int:
    if raw is None or raw == "":
        return default
    try:
        numeric = float(raw)
    except (TypeError, ValueError) as exc:
        raise LabValidationError(f"Parameter {name!r} must be an integer.") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise LabValidationError(f"Parameter {name!r} must be an integer.")
    val = int(numeric)
    if val < lo or val > hi:
        raise LabValidationError(f"Parameter {name!r} must be between {lo} and {hi}.")
    return val


def _parse_float(raw: Any, default: float, lo: float, hi: float, name: str) -> float:
    if raw is None or raw == "":
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise LabValidationError(f"Parameter {name!r} must be numeric.") from exc
    if not math.isfinite(val) or val < lo or val > hi:
        raise LabValidationError(f"Parameter {name!r} must be between {lo} and {hi}.")
    return val


def _check_cost_market(cost_mode: str, market: str) -> None:
    """Reject a cost model whose market/currency differs from the ticker's (e.g. Indian fees on AAPL)."""
    if not any(c["id"] == cost_mode and c["market"] in (market, "ANY") for c in COST_MODES):
        raise LabValidationError("Choose a matching market cost model for the ticker (Indian fees for .NS/.BO only).")


def parse_lab_params(query: Mapping[str, Any]) -> LabParams:
    """Parse and strictly validate query parameters for ``/api/lab/run``."""
    symbol = validate_symbol(str(query.get("symbol") or "RELIANCE.NS"))
    strategy = str(query.get("strategy") or "mtf_regime_momentum").strip().lower()
    if strategy not in STRATEGY_IDS:
        raise LabValidationError(f"Unknown strategy {strategy!r}. Choose one of: {', '.join(sorted(STRATEGY_IDS))}.")
    range_key = str(query.get("range") or query.get("range_key") or "2y").strip().lower()
    if range_key not in VALID_RANGES:
        raise LabValidationError(f"Unsupported range {range_key!r}. Choose one of: {', '.join(VALID_RANGES)}.")
    market = infer_market(symbol, str(query.get("market") or "AUTO"))

    raw_cost = str(query.get("cost_mode") or "AUTO").strip().lower()
    if raw_cost in ("", "auto"):
        cost_mode = "india_delivery" if market == "IN" else "us_zero"
    elif raw_cost in COST_MODE_IDS:
        cost_mode = raw_cost
    else:
        raise LabValidationError(f"Unknown cost_mode {raw_cost!r}.")
    _check_cost_market(cost_mode, market)

    default_capital = 1_000_000.0 if market == "IN" else 100_000.0
    capital = _parse_float(query.get("capital"), default_capital, 1_000.0, 1_000_000_000.0, "capital")
    fast_window = _parse_int(query.get("fast_window"), 20, 3, 120, "fast_window")
    slow_window = _parse_int(query.get("slow_window"), 60, 10, 300, "slow_window")
    if fast_window >= slow_window:
        slow_window = min(300, fast_window + 10)
    rsi_period = _parse_int(query.get("rsi_period"), 14, 5, 50, "rsi_period")
    rsi_oversold = _parse_float(query.get("rsi_oversold"), 32.0, 5.0, 48.0, "rsi_oversold")
    rsi_overbought = _parse_float(query.get("rsi_overbought"), 70.0, 52.0, 95.0, "rsi_overbought")
    stop_loss_pct = _parse_float(query.get("stop_loss_pct"), 8.0, 0.0, 50.0, "stop_loss_pct")
    take_profit_pct = _parse_float(query.get("take_profit_pct"), 22.0, 0.0, 200.0, "take_profit_pct")
    position_size_pct = _parse_float(query.get("position_size_pct"), 95.0, 10.0, 100.0, "position_size_pct")

    default_slip = 15.0 if cost_mode.startswith("india") else (5.0 if cost_mode == "us_zero" else 0.0)
    slippage_bps = _parse_float(query.get("slippage_bps"), default_slip, 0.0, 200.0, "slippage_bps")

    raw_bench = validate_symbol(str(query.get("benchmark") or "AUTO").strip() or "AUTO", allow_none=True)
    if raw_bench == "AUTO":
        benchmark = "^NSEI" if market == "IN" else "SPY"
        if benchmark == symbol:
            benchmark = ""
    else:
        benchmark = raw_bench

    mc_paths = _parse_int(query.get("mc_paths"), 500, 50, 1000, "mc_paths")
    seed = _parse_int(query.get("seed"), 42, 0, 2_147_483_647, "seed")
    offline_raw = str(query.get("offline") or "").strip().lower()
    offline = offline_raw in ("1", "true", "yes")
    end_date = parse_replay_end_date(query.get("end_date"), offline=offline)

    return LabParams(
        symbol=symbol,
        strategy=strategy,
        range_key=range_key,
        market=market,
        cost_mode=cost_mode,
        capital=capital,
        fast_window=fast_window,
        slow_window=slow_window,
        rsi_period=rsi_period,
        rsi_oversold=rsi_oversold,
        rsi_overbought=rsi_overbought,
        stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct,
        position_size_pct=position_size_pct,
        slippage_bps=slippage_bps,
        benchmark=benchmark,
        mc_paths=mc_paths,
        seed=seed,
        offline=offline,
        end_date=end_date,
    )


REPLAY_MIN_END = date(2000, 1, 3)


def parse_replay_end_date(raw: Any, *, offline: bool, today: date | None = None) -> str | None:
    """Validate the optional saved end date used to replay a synthetic offline window."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return None
    if not offline:
        raise LabValidationError(
            "end_date replay is only for synthetic offline runs; market data always ends at the latest session."
        )
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise LabValidationError("end_date must be a calendar date in YYYY-MM-DD format.")
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise LabValidationError(f"end_date {text!r} is not a real calendar date.") from exc
    if day > (today or datetime.now(UTC).date()):
        raise LabValidationError("end_date cannot be in the future.")
    if day < REPLAY_MIN_END:
        raise LabValidationError(f"end_date must be on or after {REPLAY_MIN_END.isoformat()}.")
    if day.weekday() >= 5:
        raise LabValidationError("end_date must be a weekday session; saved synthetic runs always end on a weekday.")
    return text


# --------------------------------------------------------------------------- Market data fetcher + explicit preview


def generate_offline_series(symbol: str, range_key: str, *, end_day: date | None = None) -> pd.DataFrame:
    """Deterministic generated OHLCV for explicitly selected synthetic previews."""
    n_bars = RANGE_BARS.get(range_key, 504)
    digest = hashlib.sha256(f"trading-desk-v3:{symbol}:{range_key}".encode()).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))

    default_profile = (1200.0 if symbol.endswith(".NS") else 180.0, 0.12, 0.24)
    base_px, ann_drift, ann_vol = _FALLBACK_PROFILES.get(symbol, default_profile)
    dt = 1.0 / 252.0
    daily_vol = ann_vol * math.sqrt(dt)
    daily_drift = ann_drift * dt

    # Regime-switching GARCH-like returns (bull / consolidation / drawdown waves) for realistic strategies.
    closes = np.empty(n_bars, dtype=np.float64)
    opens = np.empty(n_bars, dtype=np.float64)
    highs = np.empty(n_bars, dtype=np.float64)
    lows = np.empty(n_bars, dtype=np.float64)
    volumes = np.empty(n_bars, dtype=np.float64)

    vol_state = daily_vol
    regime = 1.0
    px = float(base_px) * 0.78
    for i in range(n_bars):
        if i % 63 == 0:
            regime = float(rng.choice([-0.8, 0.4, 1.3, 1.8], p=[0.20, 0.25, 0.35, 0.20]))
        shock = float(rng.standard_normal())
        vol_state = math.sqrt(0.88 * vol_state * vol_state + 0.12 * (daily_vol * (1.0 + 0.55 * abs(shock))) ** 2)
        gap = float(rng.normal(0.0, vol_state * 0.35))
        ret = daily_drift * regime + vol_state * shock
        op = max(1.0, px * math.exp(gap))
        cl = max(1.0, px * math.exp(ret))
        intra = abs(float(rng.normal(0.0, vol_state * 0.7))) + 0.003
        hi = max(op, cl) * (1.0 + intra)
        lo = max(0.5, min(op, cl) * (1.0 - intra))
        opens[i], highs[i], lows[i], closes[i] = op, hi, lo, cl
        volumes[i] = float(rng.integers(450_000, 6_500_000))
        px = cl

    # Anchor end date cleanly to a deterministic business day (or latest weekday <= today).
    anchor = end_day or datetime.now(UTC).date()
    while anchor.weekday() >= 5:
        anchor -= timedelta(days=1)
    idx = pd.bdate_range(end=anchor, periods=n_bars)
    return pd.DataFrame(
        {
            "open": np.round(opens, 4),
            "high": np.round(highs, 4),
            "low": np.round(lows, 4),
            "close": np.round(closes, 4),
            "volume": volumes,
        },
        index=idx,
    )


YAHOO_EXCHANGES = {
    "IN": ["NSI", "BSE"],
    "US": ["NMS", "NGM", "NCM", "NYQ", "PCX", "ASE", "BTS", "SNP", "DJI", "NIM", "WCB"],
}


def _decode_yahoo_payload(payload: dict[str, Any]) -> pd.DataFrame:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise ValueError(f"Yahoo chart error: {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise ValueError("Yahoo returned empty result")
    res = results[0]
    timestamps = res.get("timestamp") or []
    indicators = res.get("indicators") or {}
    quotes = (indicators.get("quote") or [{}])[0]
    adj_list = (indicators.get("adjclose") or [{}])[0].get("adjclose")
    if len(timestamps) < 30:
        raise ValueError("Insufficient daily bars returned")

    opens = np.array([np.nan if v is None else float(v) for v in (quotes.get("open") or [])], dtype=np.float64)
    highs = np.array([np.nan if v is None else float(v) for v in (quotes.get("high") or [])], dtype=np.float64)
    lows = np.array([np.nan if v is None else float(v) for v in (quotes.get("low") or [])], dtype=np.float64)
    closes = np.array([np.nan if v is None else float(v) for v in (quotes.get("close") or [])], dtype=np.float64)
    volumes = np.array(
        [0.0 if v is None else float(v) for v in (quotes.get("volume") or [0.0] * len(timestamps))], dtype=np.float64
    )

    if any(len(values) != len(timestamps) for values in (opens, highs, lows, closes, volumes)):
        raise ValueError("Mismatched OHLCV array lengths")

    # Apply split/dividend adjustment ratio cleanly when adjclose is present.
    if adj_list and len(adj_list) == len(timestamps):
        adj = np.array([np.nan if v is None else float(v) for v in adj_list], dtype=np.float64)
        valid_ratio = np.isfinite(adj) & np.isfinite(closes) & (closes > 0) & (adj > 0)
        ratio = np.where(valid_ratio, adj / np.where(closes > 0, closes, 1.0), 1.0)
        opens = opens * ratio
        highs = highs * ratio
        lows = lows * ratio
        closes = np.where(valid_ratio, adj, closes)

    dates = pd.to_datetime(timestamps, unit="s", utc=True, errors="coerce").normalize().tz_localize(None)
    if dates.isna().any():
        raise ValueError("Invalid daily bar timestamp")
    frame = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=pd.DatetimeIndex(dates, name="date"),
    )
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    if (not np.isfinite(frame.to_numpy()).all()
            or (frame[["open", "high", "low", "close"]] <= 0).any().any()
            or (frame["volume"] < 0).any()
            or (frame["high"] < frame[["open", "low", "close"]].max(axis=1)).any()
            or (frame["low"] > frame[["open", "high", "close"]].min(axis=1)).any()):
        raise ValueError("Invalid daily OHLCV prices or volume")
    frame = frame.loc[~frame.index.duplicated(keep="last")].sort_index()
    if len(frame) < 30:
        raise ValueError("Too few valid OHLCV bars after cleaning")
    meta = res.get("meta") or {}
    frame.attrs["instrument"] = {
        "symbol": meta.get("symbol"), "currency": meta.get("currency"), "exchange": meta.get("exchangeName"),
    }
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start, end, quote_time = regular.get("start"), regular.get("end"), meta.get("regularMarketTime")
    if (isinstance(start, int) and isinstance(end, int) and isinstance(quote_time, int)
            and start <= quote_time < end and pd.Timestamp(start, unit="s").normalize() == frame.index[-1]):
        frame.attrs["provisional_date"] = frame.index[-1].date().isoformat()
    return frame


def _instrument(frame: pd.DataFrame, symbol: str, market: str) -> dict[str, str]:
    identity = frame.attrs.get("instrument", {})
    if (identity.get("symbol") != symbol or identity.get("exchange") not in YAHOO_EXCHANGES[market]
            or identity.get("currency") != ("INR" if market == "IN" else "USD")):
        raise LabValidationError(
            f"Unsupported or missing Yahoo identity for {symbol}. Check the ticker, exchange and currency "
            f"for the selected market ({market}); only Indian INR and US USD listings are supported."
        )
    return identity


def fetch_daily_bars(
    symbol: str,
    range_key: str,
    *,
    cache: MarketDataCache = LAB_CACHE,
    offline: bool = False,
    timeout: float = 5.0,
    end_day: date | None = None,
) -> SeriesResult:
    """Fetch daily bars with a 15-minute cache; generated prices require explicit offline mode."""
    sym = validate_symbol(symbol)
    if offline:
        # Only pass end_day when set, so the default call stays generate_offline_series(symbol, range_key).
        frame = (generate_offline_series(sym, range_key) if end_day is None
                 else generate_offline_series(sym, range_key, end_day=end_day))
        return SeriesResult(
            symbol=sym,
            frame=frame,
            source="offline_fallback",
            badge="Offline Synthetic Preview",
            note="Deterministic offline series used (offline preview mode).",
        )

    cached = cache.get(sym, range_key)
    if cached is not None:
        return SeriesResult(
            symbol=sym,
            frame=cached,
            source="cached_yahoo",
            badge="Live Market Data · 15m Cache",
            note="Served from polite 15-minute in-memory market data cache.",
        )

    # Hardcoded Yahoo Finance host + strictly validated & URL-encoded symbol (zero SSRF surface).
    url = YAHOO_CHART_URL.format(symbol=quote(sym, safe=""))
    try:
        resp = requests.get(
            url,
            params={"range": range_key, "interval": "1d", "includeAdjustedClose": "true"},
            headers={"User-Agent": "Mozilla/5.0 (compatible; TradingDeskLab/3.0)", "Accept": "application/json"},
            timeout=timeout,
            allow_redirects=False,
        )
        if resp.status_code != 200:
            raise ValueError(f"HTTP {resp.status_code}")
        frame = _decode_yahoo_payload(resp.json())
        _instrument(frame, sym, infer_market(sym))
        cache.put(sym, range_key, frame)
        return SeriesResult(
            symbol=sym,
            frame=frame,
            source="live_yahoo",
            badge="Live Market Data",
            note=f"Live daily adjusted OHLCV bars from Yahoo Finance ({len(frame)} sessions).",
        )
    except LabValidationError:
        raise
    except (
        requests.RequestException, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError,
    ) as exc:
        raise LabDataUnavailable(sym) from exc


# --------------------------------------------------------------------------- Cost engine


class LabCostCalculator:
    """Wrapper over ``IndiaCostModel`` / ``USCostModel`` + 2026 India Intraday (MIS) schedule."""

    def __init__(self, cost_mode: str, symbol: str, market: str, slippage_bps: float) -> None:
        self.cost_mode = cost_mode
        self.symbol = symbol
        self.market = market
        self.slippage_bps = max(0.0, slippage_bps)
        self.currency = "INR" if (cost_mode.startswith("india") or (cost_mode == "none" and market == "IN")) else "USD"
        self._in_rates = IndiaRates()
        self._in_model = IndiaCostModel(
            rates=self._in_rates,
            default_kind=_infer_india_kind(symbol),
        )
        self._us_model = USCostModel(rates=USRates())
        base_sym = _strip_exchange_suffix(symbol)
        self._instrument = Instrument(
            symbol=base_sym,
            market=Market.IN if self.currency == "INR" else Market.US,
            exchange="NSE" if self.currency == "INR" else "NYSE",
            currency=self.currency,
        )

    def trade_cost(self, side: Side, qty: float, raw_price: float, *,
                   first_sell_today: bool = True) -> tuple[float, dict[str, float]]:
        """Return ``(execution_price, itemized_fees_including_slippage)``.

        ``first_sell_today`` is False for a later sell of the same scrip in one session (no second DP charge).
        """
        if qty <= 0 or raw_price <= 0:
            return raw_price, {}
        if self.cost_mode == "none":
            return raw_price, {"slippage": 0.0}

        slip_mult = self.slippage_bps / 10_000.0
        exec_price = raw_price * (1.0 + slip_mult) if side is Side.BUY else raw_price * (1.0 - slip_mult)
        slippage_cost = abs(exec_price - raw_price) * qty

        if self.cost_mode == "india_delivery":
            bd = self._in_model.fees(
                self._instrument,
                side,
                Decimal(str(round(qty, 6))),
                Decimal(str(round(exec_price, 4))),
                first_sell_today=first_sell_today,
            )
            items = {k: float(v) for k, v in bd.items.items()}
            items["slippage"] = round(slippage_cost, 2)
            return exec_price, items

        if self.cost_mode == "india_intraday":
            # 2026 SEBI / Zerodha equity intraday (MIS) schedule:
            # Brokerage: min(₹20, 0.03% of notional); STT: 0.025% sell only; Stamp: 0.003% buy only;
            # NSE txn & SEBI & IPFT & 18% GST sourced from rates.toml via IndiaRates.
            r = self._in_rates
            notional = Decimal(str(round(qty * exec_price, 4)))
            brokerage = min(Decimal("20"), notional * Decimal("0.0003"))
            stt = (
                (notional * Decimal("0.00025")).quantize(RUPEE, rounding=ROUND_HALF_UP)
                if side is Side.SELL
                else Decimal("0")
            )
            stamp = notional * Decimal("0.00003") if side is Side.BUY else Decimal("0")
            exchange = notional * r.exchange_txn["NSE"]
            sebi = notional * r.sebi_fee
            ipft = notional * r.ipft
            gst = r.gst * (brokerage + exchange + sebi + ipft)
            raw_items = {
                "brokerage": brokerage,
                "stt": stt,
                "stamp_duty": stamp,
                "exchange_txn": exchange,
                "sebi_fee": sebi,
                "ipft": ipft,
                "dp_charge": Decimal("0"),
                "gst": gst,
            }
            items = {k: float(v.quantize(CENT, rounding=ROUND_HALF_UP)) for k, v in raw_items.items()}
            items["slippage"] = round(slippage_cost, 2)
            return exec_price, items

        # U.S. zero-commission + FY2026 SEC Sec 31 & FINRA TAF via USCostModel
        bd = self._us_model.fees(
            self._instrument,
            side,
            Decimal(str(round(qty, 6))),
            Decimal(str(round(exec_price, 4))),
        )
        items = {k: float(v) for k, v in bd.items.items()}
        items["slippage"] = round(slippage_cost, 2)
        return exec_price, items


# --------------------------------------------------------------------------- Strategy signal engine


def _wilder_rsi(close: pd.Series, period: int) -> pd.Series:
    """Wilder RSI: seed with the simple average of the first ``period`` moves, then Wilder-smooth."""
    values = close.to_numpy(dtype=np.float64)
    rsi = np.full(len(values), 50.0)
    if len(values) <= period:
        return pd.Series(rsi, index=close.index)
    delta = np.diff(values)
    gain = np.clip(delta, 0.0, None)
    loss = np.clip(-delta, 0.0, None)
    avg_gain = float(gain[:period].mean())
    avg_loss = float(loss[:period].mean())
    for i in range(period, len(values)):
        if i > period:
            avg_gain = (avg_gain * (period - 1) + gain[i - 1]) / period
            avg_loss = (avg_loss * (period - 1) + loss[i - 1]) / period
        if avg_loss > 0.0:
            rsi[i] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
        elif avg_gain > 0.0:
            rsi[i] = 100.0
    return pd.Series(rsi, index=close.index)


def _causal_regime_sma(close: pd.Series) -> np.ndarray:
    """Per-bar SMA whose window depends only on bars seen so far, so appending data never rewrites history."""
    values = close.to_numpy(dtype=np.float64)
    csum = np.concatenate(([0.0], np.cumsum(values)))
    out = np.full(len(values), np.nan)
    for i in range(len(values)):
        seen = i + 1
        window = min(200, max(60, seen // 3), seen)
        if window >= 50:
            out[i] = (csum[seen] - csum[seen - window]) / window
    return out


def compute_target_weights(frame: pd.DataFrame, params: LabParams) -> tuple[np.ndarray, dict[str, Any]]:
    """Compute end-of-day target long weights ``[0.0, position_size]`` (zero lookahead: filled at next open)."""
    close = frame["close"].astype(float)
    n = len(close)
    max_w = params.position_size_pct / 100.0
    weights = np.zeros(n, dtype=np.float64)
    warmup = {
        "dual_ema": params.slow_window,
        "mtf_regime_momentum": max(params.slow_window, 60),
        "rsi_reversion": params.rsi_period,
        "bollinger_breakout": params.fast_window,
        "vol_target_trend": params.slow_window,
    }[params.strategy]
    # First eligible close is at index warmup; its order fills one session later.
    meta: dict[str, Any] = {"strategy": params.strategy, "required_sessions": warmup + 2}

    if params.strategy == "dual_ema":
        ema_fast = close.ewm(span=params.fast_window, adjust=False).mean()
        ema_slow = close.ewm(span=params.slow_window, adjust=False).mean()
        signal = (ema_fast > ema_slow).to_numpy(copy=True)
        signal[:warmup] = False
        weights = np.where(signal, max_w, 0.0)
        meta["rule"] = f"EMA({params.fast_window}) > EMA({params.slow_window})"

    elif params.strategy == "rsi_reversion":
        rsi = _wilder_rsi(close, params.rsi_period).to_numpy()
        in_pos = False
        for i in range(warmup, n):
            if not in_pos and rsi[i] <= params.rsi_oversold:
                in_pos = True
            elif in_pos and rsi[i] >= params.rsi_overbought:
                in_pos = False
            weights[i] = max_w if in_pos else 0.0
        meta["rule"] = (
            f"RSI({params.rsi_period}) <= {params.rsi_oversold:.0f} buy / >= {params.rsi_overbought:.0f} exit"
        )

    elif params.strategy == "bollinger_breakout":
        mid = close.rolling(params.fast_window, min_periods=params.fast_window).mean()
        std = close.rolling(params.fast_window, min_periods=params.fast_window).std(ddof=0)
        upper = mid + 2.0 * std
        c_arr = close.to_numpy()
        u_arr = upper.to_numpy()
        m_arr = mid.to_numpy()
        in_pos = False
        for i in range(warmup, n):
            if np.isnan(u_arr[i]) or np.isnan(m_arr[i]):
                continue
            if not in_pos and c_arr[i] > u_arr[i]:
                in_pos = True
            elif in_pos and c_arr[i] < m_arr[i]:
                in_pos = False
            weights[i] = max_w if in_pos else 0.0
        meta["rule"] = f"Close > BB_Upper({params.fast_window}, 2SD) / Exit < SMA({params.fast_window})"

    elif params.strategy == "mtf_regime_momentum":
        # Multi-Timeframe Composer:
        # 1) Weekly resampled trend (W-FRI close > weekly EMA(8)), forward-filled without lookahead (shifted 1 week)
        # 2) Macro regime: Close > SMA(min(200, max(60, bars_seen // 3))), sized from bars seen so far
        # 3) Daily momentum: EMA(fast) > EMA(slow)
        weekly_close = close.resample("W-FRI").last().dropna()
        weekly_ema = weekly_close.ewm(span=8, adjust=False).mean()
        weekly_bull = (weekly_close > weekly_ema).shift(1, fill_value=False)
        weekly_daily = weekly_bull.reindex(close.index, method="ffill").fillna(False)

        regime_win = min(200, max(60, n // 3))
        sma_regime = _causal_regime_sma(close)
        ema_fast = close.ewm(span=params.fast_window, adjust=False).mean()
        ema_slow = close.ewm(span=params.slow_window, adjust=False).mean()

        aligned = (weekly_daily & (close > sma_regime) & (ema_fast > ema_slow)).to_numpy(copy=True)
        aligned[:warmup] = False
        weights = np.where(aligned, max_w, 0.0)
        meta["rule"] = (
            f"Weekly EMA(8) Bull + Close > SMA({regime_win}) + Daily EMA({params.fast_window}/{params.slow_window})"
        )
        meta["timeframes"] = ["Weekly (W-FRI)", f"Macro {regime_win}-DMA", "Daily Momentum"]

    elif params.strategy == "vol_target_trend":
        ema_fast = close.ewm(span=params.fast_window, adjust=False).mean()
        ema_slow = close.ewm(span=params.slow_window, adjust=False).mean()
        sma_slow = close.rolling(params.slow_window, min_periods=params.slow_window).mean()
        daily_ret = close.pct_change().fillna(0.0)
        ann_vol = (daily_ret.rolling(20, min_periods=10).std(ddof=0) * math.sqrt(252.0)).to_numpy()
        trend = ((ema_fast > ema_slow) & (close > sma_slow)).to_numpy()
        target_vol = 0.15
        for i in range(warmup, n):
            if trend[i] and np.isfinite(ann_vol[i]) and ann_vol[i] > 1e-4:
                weights[i] = min(max_w, max(0.15, target_vol / ann_vol[i]) * max_w)
            elif trend[i]:
                weights[i] = max_w
        meta["rule"] = f"EMA({params.fast_window}/{params.slow_window}) Trend + 15% Target Vol Scaling"

    return weights, meta


# --------------------------------------------------------------------------- Simulation & Monte Carlo


def _monthly_heatmap(dates: list[str], equity: np.ndarray) -> dict[str, Any]:
    month_end: dict[tuple[int, int], float] = {}
    first_val: float | None = None
    for d_str, eq in zip(dates, equity, strict=False):
        y, m = int(d_str[:4]), int(d_str[5:7])
        if first_val is None:
            first_val = float(eq)
        month_end[(y, m)] = float(eq)
    if not month_end or first_val is None:
        return {"years": [], "months": MONTH_NAMES, "data": []}
    keys = sorted(month_end)
    years = sorted({y for y, _ in keys})
    data = []
    prev = first_val
    for y, m in keys:
        cur = month_end[(y, m)]
        if prev > 0:
            data.append([m - 1, years.index(y), round((cur / prev - 1.0) * 100.0, 2)])
        prev = cur
    return {"years": [str(y) for y in years], "months": MONTH_NAMES, "data": data}


def _monte_carlo_cones(
    dates: list[str],
    net_equity: np.ndarray,
    *,
    n_paths: int,
    seed: int,
) -> dict[str, Any]:
    """500-path block-bootstrap Monte Carlo simulation over strategy daily returns."""
    n = len(net_equity)
    if n < 15:
        return {
            "paths": n_paths,
            "seed": seed,
            "p5_return_pct": 0.0,
            "p50_return_pct": 0.0,
            "p95_return_pct": 0.0,
            "p50_drawdown_pct": 0.0,
            "p95_drawdown_pct": 0.0,
            "p99_drawdown_pct": 0.0,
            "bands": {"dates": dates, "p5": [], "p25": [], "p50": [], "p75": [], "p95": [], "actual": []},
        }

    rets = np.diff(net_equity) / np.maximum(net_equity[:-1], 1e-9)
    n_steps = len(rets)
    block = 5  # 1 trading week block preserves volatility clustering
    n_blocks = (n_steps + block - 1) // block
    rng = np.random.default_rng(seed)

    max_start = max(1, n_steps - block + 1)
    starts = rng.integers(0, max_start, size=(n_paths, n_blocks))
    offsets = np.arange(block)[None, None, :]
    idx = np.clip(starts[:, :, None] + offsets, 0, n_steps - 1).reshape(n_paths, -1)[:, :n_steps]

    sampled = rets[idx]
    growth = np.cumprod(1.0 + sampled, axis=1)
    paths = np.concatenate([np.ones((n_paths, 1), dtype=np.float64), growth], axis=1) * 100.0

    # Max drawdown per simulated path
    peaks = np.maximum.accumulate(paths, axis=1)
    dds = (paths / np.maximum(peaks, 1e-9) - 1.0) * 100.0
    worst_dds = np.min(dds, axis=1)  # negative percentages
    final_rets = paths[:, -1] - 100.0

    # Downsample curves to <=120 points for fast responsive ECharts fan rendering
    step = max(1, n // 110)
    sample_idx = list(range(0, n, step))
    if sample_idx[-1] != n - 1:
        sample_idx.append(n - 1)
    sub = paths[:, sample_idx]
    actual_idx = (net_equity[sample_idx] / max(float(net_equity[0]), 1e-9)) * 100.0

    q5, q25, q50, q75, q95 = np.percentile(sub, [5, 25, 50, 75, 95], axis=0)
    sub_dates = [dates[i] for i in sample_idx]

    return {
        "paths": n_paths,
        "seed": seed,
        "block_days": block,
        "p5_return_pct": round(float(np.percentile(final_rets, 5)), 2),
        "p50_return_pct": round(float(np.percentile(final_rets, 50)), 2),
        "p95_return_pct": round(float(np.percentile(final_rets, 95)), 2),
        "p50_drawdown_pct": round(float(np.percentile(worst_dds, 50)), 2),
        "p95_drawdown_pct": round(float(np.percentile(worst_dds, 5)), 2),  # 5th percentile of negative DD = 95% worst
        "p99_drawdown_pct": round(float(np.percentile(worst_dds, 1)), 2),
        "bands": {
            "dates": sub_dates,
            "p5": [round(float(v), 2) for v in q5],
            "p25": [round(float(v), 2) for v in q25],
            "p50": [round(float(v), 2) for v in q50],
            "p75": [round(float(v), 2) for v in q75],
            "p95": [round(float(v), 2) for v in q95],
            "actual": [round(float(v), 2) for v in actual_idx],
        },
    }


# Minimum target-weight change (fraction of equity) that triggers resizing a held position: 20% of the held
# weight, capped at 5 points for large weights and floored at 0.5 points so small caps/targets still resize.
REBALANCE_BAND = 0.05
# The result's trade log lists only the newest closed round trips; totals always cover every trade.
TRADE_LOG_LIMIT = 100
REBALANCE_BAND_RELATIVE = 0.2
REBALANCE_BAND_FLOOR = 0.005


def _rebalance_band(held_weight: float) -> float:
    return min(REBALANCE_BAND, max(REBALANCE_BAND_FLOOR, REBALANCE_BAND_RELATIVE * held_weight))


def _simulate_single(
    frame: pd.DataFrame,
    target_weights: np.ndarray,
    params: LabParams,
    calc: LabCostCalculator,
    *,
    apply_costs: bool,
    attribution: dict[str, Any] | None = None,
) -> tuple[np.ndarray, list[dict[str, Any]], dict[str, float], int, dict[str, int]]:
    """Run a realistic daily next-open simulation with stop-loss, take-profit, and exact statutory fees.

    When ``attribution`` is given it receives the unrounded closed round-trip net P&L and, if a position is
    still held after the last session, its open round trip marked at that session's close (no exit fill).
    """
    capital = float(params.capital or (1_000_000.0 if params.market == "IN" else 100_000.0))
    opens = frame["open"].to_numpy(dtype=np.float64)
    highs = frame["high"].to_numpy(dtype=np.float64)
    lows = frame["low"].to_numpy(dtype=np.float64)
    closes = frame["close"].to_numpy(dtype=np.float64)
    dates = [d.strftime("%Y-%m-%d") for d in frame.index]
    n = len(closes)

    whole_shares = calc.currency == "INR"
    stop_pct = params.stop_loss_pct / 100.0
    tp_pct = params.take_profit_pct / 100.0

    cash = capital
    qty = 0.0
    entry_price = 0.0
    entry_date = ""
    entry_bar = 0
    held_w = 0.0
    # Round-trip totals across every buy/sell leg (entry, resizes, exit). Each round trip is one trade record
    # with total quantity, average entry/exit fill prices and P&L that reconcile across partial resizes.
    trip_bought_qty = trip_bought_value = trip_sold_qty = trip_sold_value = trip_fees = 0.0
    closed_net = 0.0
    pending_target = 0.0
    dp_charged_bar = -1
    exposed_days = 0
    entries = {"attempted": 0, "filled": 0, "unaffordable": 0, "rounded_to_zero": 0}
    effective_costs = apply_costs and calc.cost_mode != "none"
    # Reserve a tiny fee buffer so cash never goes negative on delivery STT/stamp duty.
    buffer_mult = 0.994 if effective_costs else 1.0

    equity = np.empty(n, dtype=np.float64)
    fee_totals: dict[str, float] = {}
    trades: list[dict[str, Any]] = []

    def _add_fees(items: Mapping[str, float]) -> float:
        total = 0.0
        for k, v in items.items():
            fee_totals[k] = round(fee_totals.get(k, 0.0) + v, 2)
            total += v
        return total

    def _floor_qty(raw: float) -> float:
        if whole_shares:
            return float(math.floor(raw))
        # Floor, never round up, so a fill can never cost more than its allocation.
        return math.floor(raw * 10_000 + 1e-6) / 10_000

    def _fill(side: Side, shares: float, px: float, *, first_sell_today: bool = True,
              ) -> tuple[float, float, Mapping[str, float]]:
        if not effective_costs:
            return px, 0.0, {}
        fill_px, items = calc.trade_cost(side, shares, px, first_sell_today=first_sell_today)
        return fill_px, sum(v for k, v in items.items() if k != "slippage"), items

    def _buy(shares: float, fill_px: float, statutory: float, items: Mapping[str, float]) -> None:
        nonlocal cash, qty, entry_price, trip_bought_qty, trip_bought_value, trip_fees
        _add_fees(items)
        cash -= shares * fill_px + statutory
        entry_price = (entry_price * qty + fill_px * shares) / (qty + shares)
        qty += shares
        trip_bought_qty += shares
        trip_bought_value += shares * fill_px
        trip_fees += statutory

    def _sell(i: int, shares: float, px: float) -> None:
        nonlocal cash, qty, trip_sold_qty, trip_sold_value, trip_fees, dp_charged_bar
        # The depository (DP) charge applies once per scrip per session, however many sell legs fill that day.
        fill_px, statutory, items = _fill(Side.SELL, shares, px, first_sell_today=dp_charged_bar != i)
        if items.get("dp_charge", 0.0) > 0:
            dp_charged_bar = i
        _add_fees(items)
        cash += shares * fill_px - statutory
        qty -= shares
        trip_sold_qty += shares
        trip_sold_value += shares * fill_px
        trip_fees += statutory

    def _close_position(i: int, px: float, reason: str) -> None:
        nonlocal qty, entry_price, held_w, trip_bought_qty, trip_bought_value, trip_sold_qty, trip_sold_value
        nonlocal trip_fees, closed_net
        _sell(i, qty, px)
        gross = trip_sold_value - trip_bought_value
        closed_net += gross - trip_fees
        trades.append(
            {
                "entry_date": entry_date,
                "exit_date": dates[i],
                "hold_days": max(1, i - entry_bar),
                "qty": round(trip_bought_qty, 4) if not whole_shares else int(trip_bought_qty),
                "entry_price": round(trip_bought_value / trip_bought_qty, 2),
                "exit_price": round(trip_sold_value / trip_sold_qty, 2),
                "gross_pnl": round(gross, 2),
                "fees": round(trip_fees, 2),
                "net_pnl": round(gross - trip_fees, 2),
                "return_pct": round(gross / max(trip_bought_value, 1e-9) * 100.0, 2),
                "reason": reason,
            }
        )
        qty = entry_price = held_w = 0.0
        trip_bought_qty = trip_bought_value = trip_sold_qty = trip_sold_value = trip_fees = 0.0

    for i in range(n):
        op, hi, lo, cl = opens[i], highs[i], lows[i], closes[i]

        # 1) Execute previous close's target weight at today's open (zero lookahead).
        if qty == 0.0 and pending_target > 0.0 and op > 0:
            entries["attempted"] += 1
            buy_qty = _floor_qty(cash * pending_target * buffer_mult / op)
            if buy_qty > 0:
                fill_px, statutory, items = _fill(Side.BUY, buy_qty, op)
                notional = buy_qty * fill_px
                if notional + statutory <= cash:
                    entries["filled"] += 1
                    _buy(buy_qty, fill_px, statutory, items)
                    entry_date = dates[i]
                    entry_bar = i
                    held_w = pending_target
                else:
                    entries["unaffordable"] += 1
            else:
                entries["rounded_to_zero"] += 1
        elif qty > 0.0 and pending_target <= 0.0 and op > 0:
            _close_position(i, op, "signal")
        elif qty > 0.0 and op > 0 and abs(pending_target - held_w) > _rebalance_band(held_w):
            # Resize a held position to a changed target weight (e.g. volatility targeting).
            equity_open = cash + qty * op
            if pending_target < held_w:
                target_qty = _floor_qty(equity_open * pending_target / op)
                if target_qty <= 0:
                    # A reduction that floors to zero shares exits rather than silently keeping the old size.
                    _close_position(i, op, "signal")
                else:
                    if target_qty < qty:
                        _sell(i, qty - target_qty, op)
                    held_w = pending_target
            else:
                add_qty = _floor_qty(equity_open * pending_target * buffer_mult / op) - qty
                if add_qty <= 0:
                    held_w = pending_target
                else:
                    fill_px, statutory, items = _fill(Side.BUY, add_qty, op)
                    if add_qty * fill_px + statutory <= cash:
                        _buy(add_qty, fill_px, statutory, items)
                        held_w = pending_target

        # 2) Stop-loss / take-profit. An opening gap through either level fills at the open first;
        #    otherwise the intrabar stop is checked before the take-profit (conservative).
        if qty > 0.0:
            stop_px = entry_price * (1.0 - stop_pct) if stop_pct > 0 else 0.0
            tp_px = entry_price * (1.0 + tp_pct) if tp_pct > 0 else float("inf")
            if stop_pct > 0 and op <= stop_px:
                _close_position(i, op, "stop_loss")
            elif tp_pct > 0 and op >= tp_px:
                _close_position(i, op, "take_profit")
            elif stop_pct > 0 and lo <= stop_px:
                _close_position(i, stop_px, "stop_loss")
            elif tp_pct > 0 and hi >= tp_px:
                _close_position(i, tp_px, "take_profit")

        if qty > 0.0:
            exposed_days += 1
        equity[i] = cash + qty * cl
        pending_target = float(target_weights[i])

    if attribution is not None:
        attribution["closed_net"] = closed_net
        attribution["open"] = None
        if qty > 0.0 and n:
            mark = float(closes[-1])
            attribution["open"] = {
                "entry_date": entry_date,
                "qty": qty,
                "bought_qty": trip_bought_qty,
                "bought_value": trip_bought_value,
                "sold_value": trip_sold_value,
                "fees": trip_fees,
                "mark_date": dates[-1],
                "mark_price": mark,
                # Net of every fee and slippage already paid on this round trip; no exit fill is simulated.
                "net": trip_sold_value + qty * mark - trip_bought_value - trip_fees,
            }
    return equity, trades, fee_totals, exposed_days, entries


def _pnl_attribution(
    attribution: Mapping[str, Any], trades: list[dict[str, Any]], total_net: float, currency: str,
) -> dict[str, Any]:
    """Split the net result into closed round trips and any position still held, from simulation cash flows."""
    held = attribution.get("open")
    open_position = None
    if held:
        qty = int(held["qty"]) if currency == "INR" else round(held["qty"], 4)
        open_position = {
            "entry_date": held["entry_date"],
            "qty": qty,
            "avg_entry_price": round(held["bought_value"] / held["bought_qty"], 2),
            "resized": held["bought_qty"] != held["qty"] or held["sold_value"] > 0,
            "fees_paid": round(held["fees"], 2),
            "mark_date": held["mark_date"],
            "mark_price": round(held["mark_price"], 2),
            "market_value": round(held["qty"] * held["mark_price"], 2),
            # Bought, sold and current-mark value of the open round trip net of fees paid. Proceeds of any
            # partial sells are already realized, so this is only "unrealized" when ``resized`` is false.
            "round_trip_net_pnl": round(held["net"], 2),
        }
    return {
        "basis": "simulation cash flows",
        "closed_trades": len(trades),
        "trades_listed": min(len(trades), TRADE_LOG_LIMIT),
        "closed_net_pnl": round(attribution["closed_net"], 2),
        "open_position": open_position,
        "total_net_pnl": round(total_net, 2),
    }


def _compute_metrics(
    net_eq: np.ndarray,
    gross_eq: np.ndarray,
    bench_eq: np.ndarray | None,
    trades: list[dict[str, Any]],
    fee_totals: dict[str, float],
    exposed_days: int,
    capital: float,
    mc: dict[str, Any],
) -> dict[str, Any]:
    n = len(net_eq)
    years = max(n / 252.0, 1.0 / 252.0)
    net_end = float(net_eq[-1])
    gross_end = float(gross_eq[-1])
    net_ret = (net_end / capital) - 1.0
    gross_ret = (gross_end / capital) - 1.0
    cagr = (max(net_end, 1.0) / capital) ** (1.0 / years) - 1.0

    daily_rets = np.diff(net_eq) / np.maximum(net_eq[:-1], 1e-9) if n > 1 else np.array([0.0])
    mean_d = float(np.mean(daily_rets))
    std_d = float(np.std(daily_rets, ddof=1)) if len(daily_rets) > 1 else 0.0
    ann_vol = std_d * math.sqrt(252.0)
    sharpe = (mean_d / std_d * math.sqrt(252.0)) if std_d > 1e-9 else 0.0

    downside = daily_rets[daily_rets < 0]
    down_std = float(np.sqrt(np.mean(downside * downside))) if len(downside) > 0 else 0.0
    sortino = (mean_d / down_std * math.sqrt(252.0)) if down_std > 1e-9 else 0.0

    peaks = np.maximum.accumulate(net_eq)
    dd_series = net_eq / np.maximum(peaks, 1e-9) - 1.0
    max_dd = float(np.min(dd_series))  # negative
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-6 else 0.0

    bench_ret: float | None = None
    excess_ret: float | None = None
    if bench_eq is not None and len(bench_eq) > 1 and bench_eq[0] > 0:
        bench_ret = float(bench_eq[-1] / bench_eq[0] - 1.0)
        excess_ret = net_ret - bench_ret

    wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
    losses = [abs(t["net_pnl"]) for t in trades if t["net_pnl"] < 0]
    win_rate = (len(wins) / len(trades)) * 100.0 if trades else 0.0
    profit_factor = (sum(wins) / sum(losses)) if losses else (float("inf") if wins else 0.0)
    if not math.isfinite(profit_factor):
        profit_factor = 9.99
    avg_hold = float(np.mean([t["hold_days"] for t in trades])) if trades else 0.0
    exposure_pct = (exposed_days / max(n, 1)) * 100.0

    statutory_fees = sum(v for k, v in fee_totals.items() if k != "slippage")
    slippage_est = fee_totals.get("slippage", 0.0)
    # Derive displayed totals from displayed (cent-rounded) components so the cost identities reconcile exactly;
    # rounding the unrounded difference instead can drift a cent from the difference of the rounded figures.
    cost_drag_amount = round(round(gross_end, 2) - round(net_end, 2), 2)
    direct_costs = round(round(statutory_fees, 2) + round(slippage_est, 2), 2)
    cost_drag_pct = (gross_ret - net_ret) * 100.0

    return {
        "initial_capital": round(capital, 2),
        "final_equity_net": round(net_end, 2),
        "final_equity_gross": round(gross_end, 2),
        "net_return_pct": round(net_ret * 100.0, 2),
        "gross_return_pct": round(gross_ret * 100.0, 2),
        "cost_drag_pct": round(cost_drag_pct, 2),
        "cost_drag_amount": cost_drag_amount,
        "statutory_fees_total": round(statutory_fees, 2),
        "slippage_total": round(slippage_est, 2),
        "direct_costs_total": direct_costs,
        "path_effect_amount": round(cost_drag_amount - direct_costs, 2),
        "cagr_pct": round(cagr * 100.0, 2),
        "benchmark_return_pct": round(bench_ret * 100.0, 2) if bench_ret is not None else None,
        "excess_return_pct": round(excess_ret * 100.0, 2) if excess_ret is not None else None,
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "annual_vol_pct": round(ann_vol * 100.0, 2),
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "mc_p95_drawdown_pct": mc["p95_drawdown_pct"],
        "win_rate_pct": round(win_rate, 1),
        "profit_factor": round(profit_factor, 2),
        "trade_count": len(trades),
        "avg_hold_days": round(avg_hold, 1),
        "exposure_pct": round(exposure_pct, 1),
    }


def _rebased_series(dates: list[str], values: np.ndarray) -> list[list[Any]]:
    base = float(values[0]) if len(values) and values[0] > 0 else 1.0
    return [[d, round(float(v) / base * 100.0, 2)] for d, v in zip(dates, values, strict=False)]


def _drawdown_series(dates: list[str], values: np.ndarray) -> list[list[Any]]:
    peaks = np.maximum.accumulate(values)
    dds = (values / np.maximum(peaks, 1e-9) - 1.0) * 100.0
    return [[d, round(float(v), 2)] for d, v in zip(dates, dds, strict=False)]


# --------------------------------------------------------------------------- TradeGate policy.yaml export


def build_tradegate_policy(
    *,
    symbol: str,
    market: str,
    strategy: str,
    capital: float,
    position_size_pct: float,
    stop_loss_pct: float,
    annual_vol_pct: float,
    max_drawdown_pct: float,
    mc_p95_drawdown_pct: float,
    cost_mode: str = "AUTO",
    basis: str | None = None,
) -> dict[str, Any]:
    """Derive a paper-only TradeGate v1 policy calibrated from backtest risk.

    ``basis`` records the engine, price data and cost rates of the run as a YAML comment, so a policy file stays
    traceable to its simulation without changing what TradeGate parses.
    """
    sym = validate_symbol(symbol)
    mkt = infer_market(sym, market)
    is_in = mkt == "IN"
    cost_mode = cost_mode.strip().lower()
    if cost_mode in ("", "auto"):
        cost_mode = "india_delivery" if is_in else "us_zero"
    _check_cost_market(cost_mode, mkt)
    currency = "INR" if is_in else "USD"
    profile = "india-research" if is_in else "us-research"
    clean_sym = _strip_exchange_suffix(sym)
    if not all(math.isfinite(value) for value in (
        capital, position_size_pct, stop_loss_pct, annual_vol_pct, max_drawdown_pct, mc_p95_drawdown_pct,
    )) or capital <= 0 or not 10 <= position_size_pct <= 100 or annual_vol_pct < 0:
        raise LabValidationError("Policy calibration requires finite risk metrics, positive capital and valid sizing.")

    observed_dd = max(abs(max_drawdown_pct), abs(mc_p95_drawdown_pct), 5.0)
    kill_dd = min(25.0, max(8.0, observed_dd * 1.15)) / 100.0
    daily_vol = max(annual_vol_pct, 8.0) / math.sqrt(252.0)
    daily_loss = min(3.0, max(1.5, daily_vol * 2.2)) / 100.0
    # Cap single-name exposure at 20% and reduce it for volatile or deep-drawdown runs.
    exposure = min(0.20, position_size_pct / 100.0) * min(1.0, 15.0 / max(observed_dd, annual_vol_pct))
    exposure = max(0.0001, math.floor(exposure * 10_000) / 10_000)
    order_cap = exposure / 2
    cash_buffer = daily_loss * 2
    basis_line = " ".join((basis or "supplied risk metrics only; not tied to a verified Lab run").split())
    yaml_text = (
        "# TradeGate v1 research policy (no live mode)\n"
        f"# {sym} / {json.dumps(strategy)} / {json.dumps(cost_mode)}; reference capital {capital:.2f} {currency}\n"
        f"# Run sizing {position_size_pct:.2f}%; stop {stop_loss_pct:.2f}%; annual volatility {annual_vol_pct:.2f}%\n"
        f"# Historical drawdown {max_drawdown_pct:.2f}%; bootstrap P95 drawdown {mc_p95_drawdown_pct:.2f}%\n"
        f"# Basis: {basis_line}\n"
        f"# Review in TradeGate: {TRADEGATE_URL}\n"
        "version: 1\n"
        "allowed_modes: [BACKTEST, PAPER, SANDBOX]\n"
        "limits:\n"
        f'  max_position_weight: "{exposure:.4f}"\n'
        f'  max_gross_exposure: "{exposure:.4f}"\n'
        f'  max_order_pct_equity: "{order_cap:.5f}"\n'
        f'  cash_buffer_pct: "{cash_buffer:.4f}"\n'
        "  max_orders_per_day: 4\n"
        "  allow_downsize: true\n"
        "restricted:\n"
        f'  allowed: ["{mkt}:{sym}"]\n'
        "  allow_reducing_sells: true\n"
        "portfolio:\n"
        f'  daily_loss_limit_pct: "{daily_loss:.4f}"\n'
        "  drawdown_levels:\n"
        f'    - drawdown: "{kill_dd / 2:.4f}"\n'
        f'      max_gross_exposure: "{exposure * 0.75:.6f}"\n'
        "      kill_switch: false\n"
        f'    - drawdown: "{kill_dd * 0.75:.4f}"\n'
        f'      max_gross_exposure: "{exposure / 2:.6f}"\n'
        "      kill_switch: false\n"
        f'    - drawdown: "{kill_dd:.4f}"\n'
        '      max_gross_exposure: "0"\n'
        "      kill_switch: true\n"
    )
    if strategy == "vol_target_trend":
        yaml_text += '  vol_target:\n    enabled: true\n    target_annual_vol: "0.15"\n'

    return {
        "profile": profile,
        "symbol": sym,
        "market": mkt,
        "currency": currency,
        "filename": f"tradegate-{clean_sym.lower()}-{profile}.yaml",
        "tradegate_url": TRADEGATE_URL,
        "basis": basis,
        "calibration": {
            "max_position_weight": exposure,
            "max_order_pct_equity": order_cap,
            "daily_loss_limit_pct": round(daily_loss, 4),
            "kill_drawdown": round(kill_dd, 4),
        },
        "yaml": yaml_text,
    }


# --------------------------------------------------------------------------- Main orchestrator


def _check_ticker_prices(series: SeriesResult) -> None:
    if series.source == "offline_fallback":
        return
    frame = series.frame
    flagged = frame.index[
        (frame["volume"] == 0) & (frame["high"] == frame["low"]) & (frame["close"] == frame["close"].shift())
    ].strftime("%Y-%m-%d").tolist()
    if flagged:
        raise LabValidationError(
            f"{series.symbol} has unresolved flat, zero-volume prices on {', '.join(flagged)}. "
            "No simulation was run. Try a lookback or ticker with valid prices, "
            "or use Offline for a synthetic preview. "
            "Turning off the benchmark does not fix ticker prices."
        )


def run_backtest(
    params: LabParams,
    *,
    cache: MarketDataCache = LAB_CACHE,
    counters: LabCounters | None = LAB_COUNTERS,
    require_verified_inputs: bool = False,
    end_day: date | None = None,
) -> dict[str, Any]:
    """Execute a complete stateless in-memory backtest and return tearsheet + chart specs + TradeGate YAML.

    ``end_day`` pins the last bar of an offline synthetic series (e.g. a demo snapshot) instead of the wall clock.
    """
    t0 = time.perf_counter()
    replay_end_date = parse_replay_end_date(params.end_date, offline=params.offline)
    if replay_end_date:
        replay_day = date.fromisoformat(replay_end_date)
        if end_day is not None and end_day != replay_day:
            raise LabValidationError(
                f"end_date {replay_end_date} conflicts with the pinned window ending {end_day.isoformat()}."
            )
        end_day = replay_day
    sym = validate_symbol(params.symbol)
    market = infer_market(sym, params.market)
    cost_mode = (
        ("india_delivery" if market == "IN" else "us_zero")
        if params.cost_mode in ("", "AUTO", "auto")
        else params.cost_mode
    )
    _check_cost_market(cost_mode, market)
    slippage_bps = (
        (15.0 if cost_mode.startswith("india") else (5.0 if cost_mode == "us_zero" else 0.0))
        if params.slippage_bps is None
        else float(params.slippage_bps)
    )
    capital = float(params.capital if params.capital is not None else (1_000_000.0 if market == "IN" else 100_000.0))
    raw_bench = validate_symbol(params.benchmark, allow_none=True)
    if raw_bench == "AUTO":
        benchmark = "^NSEI" if market == "IN" else "SPY"
        if benchmark == sym:
            benchmark = ""
    else:
        benchmark = raw_bench

    resolved = LabParams(
        symbol=sym,
        strategy=params.strategy,
        range_key=params.range_key,
        market=market,
        cost_mode=cost_mode,
        capital=capital,
        fast_window=params.fast_window,
        slow_window=params.slow_window,
        rsi_period=params.rsi_period,
        rsi_oversold=params.rsi_oversold,
        rsi_overbought=params.rsi_overbought,
        stop_loss_pct=params.stop_loss_pct,
        take_profit_pct=params.take_profit_pct,
        position_size_pct=params.position_size_pct,
        slippage_bps=slippage_bps,
        benchmark=benchmark,
        mc_paths=params.mc_paths,
        seed=params.seed,
        offline=params.offline,
        end_date=replay_end_date,
    )

    bench_series: SeriesResult | None = None
    if resolved.benchmark and not resolved.offline:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sym_fut = pool.submit(fetch_daily_bars, resolved.symbol, resolved.range_key, cache=cache, offline=False)
            bench_fut = pool.submit(
                fetch_daily_bars, resolved.benchmark, resolved.range_key, cache=cache, offline=False
            )
            series = sym_fut.result()
            _check_ticker_prices(series)
            bench_series = bench_fut.result()
    else:
        series = fetch_daily_bars(resolved.symbol, resolved.range_key, cache=cache, offline=resolved.offline,
                                  end_day=end_day)
        _check_ticker_prices(series)
        if resolved.benchmark:
            bench_series = fetch_daily_bars(
                resolved.benchmark, resolved.range_key, cache=cache, offline=resolved.offline, end_day=end_day
            )

    frame = series.frame
    instrument = benchmark_instrument = None
    if not resolved.offline:
        instrument = _instrument(frame, sym, market)
        if bench_series:
            benchmark_instrument = _instrument(bench_series.frame, resolved.benchmark, market)
    dates = [d.strftime("%Y-%m-%d") for d in frame.index]

    bench_aligned: np.ndarray | None = None
    missing_dates = None
    if bench_series is not None:
        missing_dates = frame.index.difference(bench_series.frame.index).strftime("%Y-%m-%d").tolist()
        if require_verified_inputs and missing_dates:
            raise LabValidationError(
                f"{resolved.benchmark} lacks valid prices for {', '.join(missing_dates)}. "
                "Choose a complete benchmark or explicitly select NONE."
            )
        # Never back-fill from a later session; an incomplete benchmark gets no return, excess or curve.
        if not missing_dates:
            reindexed = bench_series.frame["close"].reindex(frame.index)
            if len(reindexed) == len(frame) and not reindexed.isna().any():
                bench_aligned = reindexed.to_numpy(dtype=np.float64)

    target_weights, strat_meta = compute_target_weights(frame, resolved)
    if len(frame) < strat_meta["required_sessions"]:
        raise LabValidationError(
            f"{resolved.strategy} needs {strat_meta['required_sessions']} sessions for warm-up and a next-open fill; "
            f"got {len(frame)}."
        )
    calc = LabCostCalculator(
        cost_mode=resolved.cost_mode,
        symbol=resolved.symbol,
        market=resolved.market,
        slippage_bps=slippage_bps,
    )

    attribution: dict[str, Any] = {}
    net_eq, trades, fee_totals, exposed_days, entries = _simulate_single(
        frame, target_weights, resolved, calc, apply_costs=True, attribution=attribution,
    )
    gross_eq, _, _, _, _ = _simulate_single(frame, target_weights, resolved, calc, apply_costs=False)

    mc = _monte_carlo_cones(dates, net_eq, n_paths=resolved.mc_paths, seed=resolved.seed)
    metrics = _compute_metrics(net_eq, gross_eq, bench_aligned, trades, fee_totals, exposed_days, capital, mc)
    heatmap = _monthly_heatmap(dates, net_eq)

    release = release_info()
    data_fingerprint = hashlib.sha256(frame.to_json(date_format="iso").encode()).hexdigest()
    rates_as_of = str(IndiaRates().as_of if calc.currency == "INR" else USRates().as_of)
    basis_cost = next((c for c in COST_MODES if c["id"] == resolved.cost_mode), COST_MODES[0])
    basis = (
        f"engine {ENGINE_VERSION}; {series.source} prices {dates[0]}..{dates[-1]} ({len(dates)} sessions), "
        f"sha256 {data_fingerprint[:16]}; costs {resolved.cost_mode} ({basis_cost['label']}), "
        f"{float(slippage_bps):.1f} bps slippage, cost rates as of {rates_as_of}; "
        f"starting capital {float(capital):.2f} {calc.currency}; "
        f"release {release['short'] or 'unidentified'}"
    )
    policy = build_tradegate_policy(
        symbol=resolved.symbol,
        market=resolved.market,
        strategy=resolved.strategy,
        capital=capital,
        position_size_pct=resolved.position_size_pct,
        stop_loss_pct=resolved.stop_loss_pct,
        annual_vol_pct=metrics["annual_vol_pct"],
        max_drawdown_pct=metrics["max_drawdown_pct"],
        mc_p95_drawdown_pct=metrics["mc_p95_drawdown_pct"],
        cost_mode=resolved.cost_mode,
        basis=basis,
    )

    if counters is not None:
        counters.inc_backtest()

    # Build ECharts-ready data series
    eq_series: list[dict[str, Any]] = [
        {"name": "Net of Costs", "data": _rebased_series(dates, net_eq)},
        {"name": "Gross (Zero Friction)", "data": _rebased_series(dates, gross_eq)},
    ]
    dd_series: list[dict[str, Any]] = [
        {"name": "Strategy Net DD", "data": _drawdown_series(dates, net_eq)},
    ]
    if bench_aligned is not None:
        bench_label = f"{resolved.benchmark} (Buy & Hold)"
        eq_series.append({"name": bench_label, "data": _rebased_series(dates, bench_aligned)})
        dd_series.append({"name": resolved.benchmark, "data": _drawdown_series(dates, bench_aligned)})

    cost_labels = {
        "stt": "STT (SEBI)",
        "stamp_duty": "Stamp Duty",
        "exchange_txn": "NSE Exchange Fee",
        "sebi_fee": "SEBI Turnover Fee",
        "ipft": "NSE IPFT",
        "dp_charge": "CDSL/DP Charge",
        "gst": "GST (18%)",
        "brokerage": "Brokerage",
        "commission": "Commission",
        "sec_fee": "SEC Section 31",
        "finra_taf": "FINRA TAF",
        "slippage": f"Slippage ({slippage_bps:.0f} bps)",
    }
    cost_breakdown = [
        {"key": k, "label": cost_labels.get(k, k), "amount": round(v, 2)}
        for k, v in sorted(fee_totals.items(), key=lambda kv: -kv[1])
        if v > 0
    ]

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    cost_info = next((c for c in COST_MODES if c["id"] == resolved.cost_mode), COST_MODES[0])
    strat_info = next((s for s in STRATEGIES if s["id"] == resolved.strategy), STRATEGIES[0])

    return {
        "ok": True,
        "read_only": True,
        "stateless": True,
        "elapsed_ms": elapsed_ms,
        "symbol": resolved.symbol,
        "market": resolved.market,
        "currency": calc.currency,
        "range": resolved.range_key,
        "sessions": len(dates),
        "start_date": dates[0],
        "end_date": dates[-1],
        "replay_end_date": replay_end_date,
        "data_source": series.source,
        "instrument": instrument,
        "benchmark_instrument": benchmark_instrument,
        "data_badge": series.badge,
        "data_note": series.note,
        "engine_version": ENGINE_VERSION,
        "release_commit": release["commit"],
        "data_fingerprint": data_fingerprint,
        "benchmark_fingerprint": (
            hashlib.sha256(bench_series.frame.to_json(date_format="iso").encode()).hexdigest()
            if bench_series else None
        ),
        "benchmark": resolved.benchmark or None,
        "benchmark_source": bench_series.source if bench_series else None,
        "benchmark_covers_sessions": bench_aligned is not None and missing_dates == [],
        "benchmark_missing_dates": missing_dates,
        "provisional_date": frame.attrs.get("provisional_date"),
        "benchmark_provisional_date": bench_series.frame.attrs.get("provisional_date") if bench_series else None,
        "flat_zero_volume_dates": [],
        "strategy": {
            "id": strat_info["id"],
            "name": strat_info["name"],
            "short": strat_info["short"],
            "rule": strat_meta.get("rule", ""),
            "required_sessions": strat_meta["required_sessions"],
            "timeframes": strat_meta.get("timeframes", ["Daily"]),
        },
        "cost_model": {
            "id": cost_info["id"],
            "label": cost_info["label"],
            "summary": cost_info["summary"],
            "slippage_bps": slippage_bps,
            "rates_as_of": rates_as_of,
            "breakdown": cost_breakdown,
        },
        "params": {
            "symbol": resolved.symbol,
            "strategy": resolved.strategy,
            "range": resolved.range_key,
            "market": resolved.market,
            "cost_mode": resolved.cost_mode,
            "capital": capital,
            "fast_window": resolved.fast_window,
            "slow_window": resolved.slow_window,
            "rsi_period": resolved.rsi_period,
            "rsi_oversold": resolved.rsi_oversold,
            "rsi_overbought": resolved.rsi_overbought,
            "stop_loss_pct": resolved.stop_loss_pct,
            "take_profit_pct": resolved.take_profit_pct,
            "position_size_pct": resolved.position_size_pct,
            "slippage_bps": slippage_bps,
            "benchmark": resolved.benchmark or "NONE",
            "mc_paths": resolved.mc_paths,
            "seed": resolved.seed,
        },
        "metrics": metrics,
        "entries": entries,
        "monte_carlo": mc,
        "charts": {
            "lab-equity": {"type": "line", "y": "index", "series": eq_series},
            "lab-drawdown": {"type": "line", "y": "pct", "area": True, "series": dd_series},
            "lab-heatmap": {"type": "heatmap", **heatmap},
        },
        "trades": trades[-TRADE_LOG_LIMIT:][::-1],
        "pnl_attribution": _pnl_attribution(attribution, trades, float(net_eq[-1]) - capital, calc.currency),
        "tradegate_policy": policy,
        "stats": counters.snapshot() if counters is not None else {},
    }


def lab_catalog() -> dict[str, Any]:
    """Static catalog + instant offline default tearsheet for SSR first paint on ``/lab``."""
    return {
        "quick_picks": list(QUICK_PICKS),
        "strategies": list(STRATEGIES),
        "cost_modes": list(COST_MODES),
        "yahoo_exchanges": YAHOO_EXCHANGES,
        "ranges": list(VALID_RANGES),
        "tradegate_url": TRADEGATE_URL,
        "engine_version": ENGINE_VERSION,
        "known_engine_versions": list(KNOWN_ENGINE_VERSIONS),
        "stats": LAB_COUNTERS.snapshot(),
    }
