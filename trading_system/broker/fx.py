"""USD -> base-currency FX rate for the IBKR adapter's ``fx_mode = "convert_base"`` (e.g. an INR paper account).

Order of sources (first usable wins; each quote carries its source, observation date and fetch time):

1. **IBKR** - the account's own ``ExchangeRate`` value for ``USD`` (base units per 1 USD); passed in by the
   adapter. Free-trial paper sessions often send no ``ExchangeRate`` rows, hence the fallbacks.
2. **ECB** euro foreign exchange reference rates (official, daily ~16:00 CET, no key):
   ``https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml``; ``<CCY>/USD = (CCY per EUR) / (USD per EUR)``.
3. **Yahoo** chart quote ``<CCY>=X`` (e.g. ``INR=X``; market data, unofficial) - last resort.

A quote whose observation date is older than ``max_age`` (default 5 days, covers weekends and holidays) is
rejected. Successful network quotes are cached in ``<cache_dir>/USD_<CCY>.json``; a fresh cache (fetched within
``refresh_after``) is reused without network, and an older cached quote is used only if every source fails and it
is still within ``max_age``. If nothing usable exists, :class:`FxRateUnavailableError` explains what was tried.
"""

from __future__ import annotations

import json
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

from .errors import BrokerError

ECB_DAILY_URL: Final = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
YAHOO_CHART_URL: Final = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1d"
DEFAULT_MAX_AGE: Final = timedelta(days=5)
DEFAULT_REFRESH_AFTER: Final = timedelta(hours=6)

Fetcher = Callable[[str], bytes]


class FxRateUnavailableError(BrokerError):
    """No FX rate within the staleness bound from any source (the message lists what was tried)."""


@dataclass(frozen=True)
class FxQuote:
    currency: str          # base currency, e.g. "INR"
    rate: Decimal          # base-currency units per 1 USD
    as_of: date            # observation (publication) date of the rate
    source: str            # "ibkr" | "ecb" | "yahoo" (+ " (cached)")
    url: str
    fetched_at: datetime

    def provenance(self) -> dict[str, str]:
        return {"currency": self.currency, "rate": str(self.rate), "as_of": self.as_of.isoformat(),
                "source": self.source, "url": self.url, "fetched_at": self.fetched_at.isoformat()}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def default_fetcher(url: str, *, timeout: float = 20.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (trading-system fx)"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 - fixed https hosts
        return bytes(resp.read())


def _positive(value: object, what: str) -> Decimal:
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{what}: not a number: {value!r}") from exc
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"{what}: not a positive rate: {value!r}")
    return rate


def parse_ecb(raw: bytes, currency: str) -> tuple[Decimal, date]:
    """``(CCY per USD, reference date)`` from the ECB daily XML."""
    root = ET.fromstring(raw)  # noqa: S314 - trusted official feed over https
    for cube in root.iter():
        if cube.tag.endswith("Cube") and cube.get("time"):
            rates = {c.get("currency"): c.get("rate") for c in cube if c.get("currency")}
            if "USD" not in rates or currency not in rates:
                raise ValueError(f"ECB feed has no USD/{currency} rate")
            usd = _positive(rates["USD"], "ECB USD")
            ccy = _positive(rates[currency], f"ECB {currency}")
            return (ccy / usd).quantize(Decimal("0.000001")), date.fromisoformat(str(cube.get("time")))
    raise ValueError("ECB feed has no dated rate cube")


def parse_yahoo(raw: bytes, currency: str) -> tuple[Decimal, date]:
    """``(CCY per USD, quote date UTC)`` from a Yahoo chart payload for ``<CCY>=X``."""
    meta = json.loads(raw)["chart"]["result"][0]["meta"]
    if str(meta.get("currency", currency)).upper() != currency:
        raise ValueError(f"Yahoo quote currency {meta.get('currency')!r} is not {currency}")
    rate = _positive(meta.get("regularMarketPrice"), f"Yahoo {currency}=X")
    stamp = datetime.fromtimestamp(int(meta["regularMarketTime"]), tz=UTC)
    return rate, stamp.date()


class FxRateProvider:
    """USD -> ``currency`` rates with provenance, staleness bound and a small JSON cache."""

    def __init__(self, cache_dir: str | Path | None = None, *, fetcher: Fetcher | None = None,
                 max_age: timedelta = DEFAULT_MAX_AGE, refresh_after: timedelta = DEFAULT_REFRESH_AFTER,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._fetch = fetcher if fetcher is not None else default_fetcher
        self.max_age = max_age
        self.refresh_after = refresh_after
        self._clock = clock

    def _fresh_enough(self, as_of: date) -> bool:
        return self._clock().date() - as_of <= timedelta(days=self.max_age.days)

    def _cache_path(self, currency: str) -> Path | None:
        return None if self.cache_dir is None else self.cache_dir / f"USD_{currency}.json"

    def _read_cache(self, currency: str) -> FxQuote | None:
        path = self._cache_path(currency)
        if path is None or not path.is_file():
            return None
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            return FxQuote(d["currency"], Decimal(d["rate"]), date.fromisoformat(d["as_of"]), d["source"], d["url"],
                           datetime.fromisoformat(d["fetched_at"]))
        except (OSError, ValueError, KeyError, InvalidOperation):
            return None

    def _write_cache(self, quote: FxQuote) -> None:
        path = self._cache_path(quote.currency)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {**asdict(quote), "rate": str(quote.rate), "as_of": quote.as_of.isoformat(),
                "fetched_at": quote.fetched_at.isoformat()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def usd_rate(self, currency: str, *, ibkr_rate: Decimal | None = None,
                 ibkr_as_of: date | None = None) -> FxQuote:
        """Base-currency units per 1 USD (``currency`` is the account's base currency, e.g. ``"INR"``)."""
        currency = currency.upper()
        now = self._clock()
        if currency == "USD":
            return FxQuote("USD", Decimal(1), now.date(), "identity", "", now)
        if ibkr_rate is not None and ibkr_rate > 0:
            return FxQuote(currency, ibkr_rate, ibkr_as_of or now.date(), "ibkr", "IBKR account value ExchangeRate",
                           now)
        tried: list[str] = ["ibkr: no ExchangeRate value for USD in the account data"]
        cached = self._read_cache(currency)
        if cached is not None and self._fresh_enough(cached.as_of) and now - cached.fetched_at <= self.refresh_after:
            return cached
        sources: list[tuple[str, str, Callable[[bytes, str], tuple[Decimal, date]]]] = [
            ("ecb", ECB_DAILY_URL, parse_ecb),
            ("yahoo", YAHOO_CHART_URL.format(symbol=f"{currency}=X"), parse_yahoo),
        ]
        for name, url, parse in sources:
            try:
                rate, as_of = parse(self._fetch(url), currency)
            except Exception as exc:  # network, HTTP, parse errors: try the next source
                tried.append(f"{name}: {type(exc).__name__}: {str(exc)[:160]}")
                continue
            if not self._fresh_enough(as_of):
                tried.append(f"{name}: rate dated {as_of} is older than {self.max_age.days} days")
                continue
            quote = FxQuote(currency, rate, as_of, name, url, now)
            self._write_cache(quote)
            return quote
        if cached is not None and self._fresh_enough(cached.as_of):
            return FxQuote(cached.currency, cached.rate, cached.as_of, f"{cached.source} (cached)", cached.url,
                           cached.fetched_at)
        if cached is not None:
            tried.append(f"cache: {cached.source} rate dated {cached.as_of} is older than {self.max_age.days} days")
        raise FxRateUnavailableError(f"no USD/{currency} rate within {self.max_age.days} days: " + "; ".join(tried))


__all__ = ["ECB_DAILY_URL", "FxQuote", "FxRateProvider", "FxRateUnavailableError", "parse_ecb", "parse_yahoo"]
