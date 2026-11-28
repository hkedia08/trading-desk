"""Complex corporate actions on holdings: detection, review queue and the freeze policy.

Well-defined actions that the system books itself stay automatic (splits/bonuses/consolidations and cash
dividends from the bar feed's events, official NSE symbol changes). Everything else that changes what a
share *is* - mergers/amalgamations, demergers/spin-offs, rights issues, capital reductions, resolution
plans, U.S. delistings, changes of control and tender offers - has cash/stock terms this system must not
guess. When such an event is found for a held symbol it is written to a per-market review queue

    ``<state_dir>/markets/<M>/corporate_action_review.json``

with its official evidence (purpose text / filing, date, URL). Items with ``action == "freeze"`` freeze the
holding in the next daily run (the existing frozen-holdings mechanism: valued at its last mark, never
traded, excluded from the strategies) and stay frozen until an operator resolves them:

    python -m trading_system review-actions list
    python -m trading_system review-actions resolve --market IN --symbol XYZ --reason "checked terms; ..."

Resolving never books anything: if the action changed the position (new shares, cash), reconcile the paper
account by hand first. Items with ``action == "review"`` (buy-backs: a holder who does not tender is
unaffected; acquisitions completed by the issuer itself) are only alerted and listed.

Sources (all public, cached by ``reference_data_refresh`` / this module's job):

* India - BSE corporate actions (``bse.BseCorporateActionFeed`` cache), mapped to NSE symbols by ISIN
  (official ``EQUITY_L.csv``) and then by identical symbol. NSE symbol changes are handled by the
  automatic rename path and are not queued here.
* U.S. - SEC EDGAR filing history per held company (needs ``TS_SEC_CONTACT``): DEFM14A (definitive merger
  proxy), SC 14D9 (target's response to a tender offer) and 8-K item 5.01 (change in control) freeze;
  class-specific filings - Form 25-NSE/25 (delisting), 15-12B/G (deregistration), SC TO-T (tender offer,
  possibly for debt), 8-K 3.01 (delisting/compliance notice) - and 8-K 2.01 are listed for review. A real
  delisting of the held stock is frozen by the listings path anyway.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.layout import StateLayout
from trading_system.core.models import Market
from trading_system.data.symbol_changes import atomic_write_json

log = logging.getLogger("trading_system.app.action_review")


class ReviewQueueError(RuntimeError):
    """The review queue file exists but cannot be read; callers must fail safe (keep freezes, don't write)."""


FREEZE = "freeze"
REVIEW = "review"
PENDING = "pending"
RESOLVED = "resolved"

# BSE purpose kinds (trading_system.data.bse) -> policy.
BSE_POLICY: dict[str, str] = {"merger": FREEZE, "demerger": FREEZE, "rights": FREEZE,
                              "capital_reduction": FREEZE, "resolution_plan": FREEZE, "buyback": REVIEW}
# Form 25 / 15-12 / SC TO-T / 8-K 3.01 are class-specific (issuers file them for redeemed notes, preferreds,
# debt tender offers, compliance notices) and EDGAR's filing index does not say which class: review only.
# A real delisting of the held common stock is still frozen by the listings path (absent from the Nasdaq
# Trader directories / stale data). Equity mergers and changes of control freeze.
SEC_FORM_POLICY: dict[str, tuple[str, str]] = {
    "25-NSE": ("delisting", REVIEW), "25-NSE/A": ("delisting", REVIEW), "25": ("delisting", REVIEW),
    "25/A": ("delisting", REVIEW), "15-12B": ("deregistration", REVIEW), "15-12G": ("deregistration", REVIEW),
    "DEFM14A": ("merger", FREEZE), "SC 14D9": ("tender_offer", FREEZE), "SC 14D9/A": ("tender_offer", FREEZE),
    "SC TO-T": ("tender_offer", REVIEW), "SC TO-T/A": ("tender_offer", REVIEW),
}
SEC_8K_ITEMS: dict[str, tuple[str, str]] = {"3.01": ("delisting_notice", REVIEW),
                                            "5.01": ("change_in_control", FREEZE),
                                            "2.01": ("acquisition_or_disposition", REVIEW)}
INDIA_WINDOW_PAST = timedelta(days=30)
INDIA_WINDOW_FUTURE = timedelta(days=90)
SEC_WINDOW = timedelta(days=30)


def review_path(state_dir: Path, market: Market) -> Path:
    return StateLayout(state_dir).market(market).corporate_action_review


class ReviewStore:
    """The per-market review queue (JSON, atomic writes). Resolved items are kept as an audit trail."""

    def __init__(self, path: Path, market: Market) -> None:
        self.path = Path(path)
        self.market = market

    @classmethod
    def for_state_dir(cls, state_dir: Path, market: Market) -> ReviewStore:
        return cls(review_path(state_dir, market), market)

    def _load(self) -> dict[str, dict[str, Any]]:
        """The queue; ``{}`` only when the file does not exist. An unreadable/corrupt file raises
        :class:`ReviewQueueError` so nothing is released or overwritten on a bad read."""
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReviewQueueError(f"corporate-action review queue {self.path} unreadable: {exc}") from exc
        items = data.get("items", {}) if isinstance(data, dict) else None
        if not isinstance(items, dict):
            raise ReviewQueueError(f"corporate-action review queue {self.path} is malformed")
        return {str(k): dict(v) for k, v in items.items() if isinstance(v, dict)}

    def _save(self, items: Mapping[str, Any]) -> None:
        atomic_write_json(self.path, {"market": self.market.value, "items": dict(items)})

    def items(self) -> list[dict[str, Any]]:
        return [{"key": k, **v} for k, v in sorted(self._load().items())]

    def upsert(self, findings: Iterable[Mapping[str, Any]], *, now: datetime) -> list[dict[str, Any]]:
        """Add new findings (an existing key keeps its status/resolution). Returns the new items."""
        findings = list(findings)
        items = self._load()
        new: list[dict[str, Any]] = []
        for finding in findings:
            key = str(finding["key"])
            if key in items:
                current = items[key]
                current.update({k: v for k, v in finding.items() if k not in ("key", "status")})
                current["last_seen"] = now.isoformat()
                continue
            entry = {k: v for k, v in finding.items() if k != "key"}
            entry.update(status=PENDING, detected_at=now.isoformat(), last_seen=now.isoformat())
            items[key] = entry
            new.append({"key": key, **entry})
        if new or findings:
            self._save(items)
        return new

    def pending(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return [i for i in self.items() if i.get("status") == PENDING and (symbol is None or i["symbol"] == symbol)]

    def pending_freeze(self, symbol: str) -> list[dict[str, Any]]:
        return [i for i in self.pending(symbol) if i.get("action") == FREEZE]

    def resolve(self, symbol: str, reason: str, *, actor: str, now: datetime | None = None) -> list[str]:
        items = self._load()
        stamp = (now or datetime.now(UTC)).isoformat()
        done = []
        for key, item in items.items():
            if item.get("symbol") == symbol and item.get("status") == PENDING:
                item.update(status=RESOLVED, resolved_at=stamp, resolved_by=actor, resolved_reason=reason)
                done.append(key)
        if done:
            self._save(items)
        return done

    def rename(self, old: str, new: str) -> int:
        """Follow an automatic symbol change so pending items stay attached to the holding."""
        items = self._load()
        moved = 0
        for item in items.values():
            if item.get("symbol") == old and item.get("status") == PENDING:
                item["symbol"], item["renamed_from"] = new, old
                moved += 1
        if moved:
            self._save(items)
        return moved


def freeze_reason(items: list[dict[str, Any]]) -> str:
    first = items[0]
    more = f" (+{len(items) - 1} more)" if len(items) > 1 else ""
    return (f"corporate action under manual review: {first['kind']} ({first['source']}, {first.get('date')}): "
            f"{first.get('summary', '')}{more}; resolve with 'python -m trading_system review-actions resolve "
            f"--market <M> --symbol <S> --reason ...' after checking the terms")


# --------------------------------------------------------------------------- India (BSE)


def india_findings(actions: Iterable[Any], scrips: Iterable[Any], isins: Mapping[str, Iterable[str]],
                   held: Iterable[str], today: date) -> list[dict[str, Any]]:
    """Queue items for complex BSE actions on held NSE symbols with ex-dates near ``today``."""
    from trading_system.data.bse import map_to_nse

    held_set = {s.upper() for s in held}
    if not held_set:
        return []
    wanted = [a for a in actions if a.kind in BSE_POLICY
              and today - INDIA_WINDOW_PAST <= a.ex_date <= today + INDIA_WINDOW_FUTURE]
    mapped = map_to_nse(wanted, scrips, isins)
    out: list[dict[str, Any]] = []
    for info in mapped.informational:
        symbol = str(info.get("nse_symbol", "")).upper()
        if symbol not in held_set or info["kind"] not in BSE_POLICY:
            continue
        out.append({
            "key": f"IN:{symbol}:{info['kind']}:{info['ex_date']}:{info['scrip_code']}",
            "symbol": symbol, "kind": info["kind"], "action": BSE_POLICY[info["kind"]], "date": info["ex_date"],
            "date_kind": "ex_date", "source": "bse", "summary": info["purpose"][:300],
            "evidence": {"scrip_code": info["scrip_code"], "bse_symbol": info["bse_symbol"],
                         "name": info["name"], "mapped_by": info["mapped_by"]},
            "url": f"https://www.bseindia.com/stock-share-price/x/{info['bse_symbol'].lower()}/{info['scrip_code']}/"})
    return out


# --------------------------------------------------------------------------- U.S. (SEC)


def sec_findings(submissions: Mapping[str, Any], symbol: str, cik: int, today: date) -> list[dict[str, Any]]:
    """Queue items from one company's EDGAR ``submissions`` JSON (recent filings within ``SEC_WINDOW``)."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    items = recent.get("items") or [""] * len(forms)
    accessions = recent.get("accessionNumber") or [""] * len(forms)
    docs = recent.get("primaryDocument") or [""] * len(forms)
    out: list[dict[str, Any]] = []
    for i, form in enumerate(forms):
        try:
            filed = date.fromisoformat(str(dates[i]))
        except (ValueError, IndexError):
            continue
        if not today - SEC_WINDOW <= filed <= today:
            continue
        form = str(form).strip().upper()
        accession = str(accessions[i]) if i < len(accessions) else ""
        url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/"
               f"{docs[i] if i < len(docs) else ''}")
        hits: list[tuple[str, str, str]] = []
        if form in SEC_FORM_POLICY:
            kind, action = SEC_FORM_POLICY[form]
            hits.append((kind, action, f"SEC Form {form} filed {filed}"))
        if form in ("8-K", "8-K/A"):
            for item in str(items[i] if i < len(items) else "").split(","):
                item = item.strip()
                if item in SEC_8K_ITEMS:
                    kind, action = SEC_8K_ITEMS[item]
                    hits.append((kind, action, f"8-K item {item} filed {filed}"))
        for kind, action, summary in hits:
            out.append({"key": f"US:{symbol}:{kind}:{accession or filed.isoformat()}", "symbol": symbol,
                        "kind": kind, "action": action, "date": filed.isoformat(), "date_kind": "filed",
                        "source": "sec", "summary": summary, "url": url,
                        "evidence": {"cik": cik, "form": form, "accession": accession}})
    return out
