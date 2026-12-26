"""Holdings maintenance without manual edits: corporate actions, symbol changes and frozen holdings.

Everything here runs inside the daily pipeline (settle / quality gate / planning), never as a
separate manual step:

* **Corporate actions (paper broker only).** Before the simulated open of ``session_date`` the settle
  step applies splits/bonuses (Indian bonus issues arrive as Yahoo splits) and cash dividends whose
  ex-date falls after the current holding streak began and on/before ``session_date``. Source: the
  ``corporate_actions`` attached to the bars by the data layer (Yahoo chart events, persisted in the
  bar store). Each action is applied to the paper broker, the OMS ledger and the risk engine's
  strategy books - every store atomically and idempotently on the same key - then alerted (INFO).
  Real brokers apply corporate actions themselves: they are only reported. Actions already
  applied under an earlier symbol of a renamed holding are never applied again under the new symbol. A
  held symbol whose bars come from a source without an event feed (Nasdaq/Alpaca, e.g. while Yahoo cannot
  serve it) is frozen at its last mark by the quality gate (core holdings block the run); if one still
  reaches settlement unfrozen, settlement fails closed (``CorporateActionsUnknownError``; retried).
* **Symbol changes (NSE).** Official ``symbolchange.csv``; a held (or open-order) symbol renamed with
  an effective date on/before ``session_date`` is migrated (position, mark, OMS ledger, risk books,
  frozen entry); its open orders are cancelled (reported). The U.S. has no free official rename feed:
  vanished U.S. symbols are frozen and reported instead.
* **Frozen holdings.** A held stock whose data fails the quality gate (stale/suspended/delisted) or that
  disappeared from the official listings (not explained by a rename) is *frozen* in
  ``<state_dir>/markets/<M>/frozen.json`` (reason + since) with a WARNING alert: its data failure no
  longer blocks the run, it is not an incumbent for the strategies, it is valued at its last mark (so
  the risk engine can price the book and does not block every buy) and no order is ever planned for
  it. It unfreezes automatically once it is listed and has clean, current data again. Core
  instruments (benchmark, sleeve ETFs, defensive fallback) are never frozen: their failure still
  blocks the run (fail closed).
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from trading_system.broker.paper import PaperBroker
from trading_system.core.models import Instrument, Market, OrderStatus
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import DataUnavailableError
from trading_system.data.symbol_changes import SymbolChange, atomic_write_json, read_json, rename_chain

log = logging.getLogger("trading_system.app.corporate_actions")
OPEN = frozenset({OrderStatus.NEW, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED})
REPORT_WINDOW = timedelta(days=7)
POSITIONS_TTL_SECONDS = 30.0


def _dec(value: Any) -> Decimal:
    return Decimal(repr(float(value))) if isinstance(value, float) else Decimal(str(value))


def _fmt(value: Decimal) -> str:
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


class Alerter:
    """Best-effort ``alerts.maintenance(level, title, body, market=, details=)``; never raises."""

    def __init__(self, alerts: Any | None, market: Market) -> None:
        self.alerts, self.market = alerts, market
        self.sent: list[tuple[str, str]] = []

    def __call__(self, level: str, title: str, body: str, details: Mapping[str, Any] | None = None) -> None:
        self.sent.append((level, title))
        log.log(logging.WARNING if level.upper() in ("WARNING", "ERROR", "CRITICAL") else logging.INFO,
                "%s: %s", title, body)
        if self.alerts is None:
            return
        try:
            self.alerts.maintenance(level, title, body, market=self.market.value, details=dict(details or {}))
        except Exception:
            log.exception("could not send alert %r", title)


class LazyAlerts:
    """Builds the real AlertManager only when the first alert is sent (keeps runs cheap)."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._built: Any = None

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Mapping[str, Any] | None = None) -> None:
        if self._built is None:
            self._built = self._factory()
        self._built.maintenance(level, title, body, market=market, details=details)


# --------------------------------------------------------------------------- frozen registry


class FrozenRegistry:
    """``frozen.json``: symbol -> {reason, kind ("data" | "delisted"), since, last_mark, updated}."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def entries(self) -> dict[str, dict[str, Any]]:
        data = read_json(self.path, {})
        return {str(k): dict(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def symbols(self) -> set[str]:
        return set(self.entries())

    def get(self, symbol: str) -> dict[str, Any] | None:
        return self.entries().get(symbol)

    def _save(self, entries: Mapping[str, Any]) -> None:
        atomic_write_json(self.path, dict(entries))

    def freeze(self, symbol: str, *, reason: str, kind: str, since: date, last_mark: Decimal | None) -> bool:
        """Freeze (or update the reason of) ``symbol``; True if it was not frozen before."""
        entries = self.entries()
        current = entries.get(symbol)
        entry = dict(current or {"since": since.isoformat()})
        entry.update(reason=reason, kind=kind, updated=since.isoformat())
        if last_mark is not None:
            entry["last_mark"] = str(last_mark)
        entries[symbol] = entry
        self._save(entries)
        return current is None

    def unfreeze(self, symbol: str) -> dict[str, Any] | None:
        entries = self.entries()
        entry = entries.pop(symbol, None)
        if entry is not None:
            self._save(entries)
        return entry

    def rename(self, old: str, new: str) -> bool:
        entries = self.entries()
        if old not in entries:
            return False
        entry = entries.pop(old)
        entry["renamed_from"] = old
        entries[new] = entry
        self._save(entries)
        return True

    def prune(self, keep: Iterable[str]) -> list[str]:
        """Drop entries for symbols no longer held (e.g. sold or migrated)."""
        wanted = set(keep)
        entries = self.entries()
        gone = sorted(s for s in entries if s not in wanted)
        if gone:
            self._save({s: v for s, v in entries.items() if s in wanted})
        return gone


# --------------------------------------------------------------------------- guard


class HoldingsGuard:
    """Policy shared by the quality gate, settle, strategies and the planner for held instruments."""

    def __init__(self, *, market: Market, broker: Any, registry: FrozenRegistry, core_symbols: Iterable[str],
                 symbol_changes: Any | None = None, listings: Any | None = None,
                 alert: Alerter | None = None, review: Any | None = None) -> None:
        self.market, self.broker, self.registry = market, broker, registry
        self.core = set(core_symbols)
        self.symbol_changes, self.listings = symbol_changes, listings
        self.alert = alert or Alerter(None, market)
        self.review = review
        self._changes: list[SymbolChange] | None = None
        self._removed: dict[str, dict[str, Any]] | None = None
        self._positions: tuple[float, dict[str, Any]] | None = None

    # -- inputs
    def positions(self) -> dict[str, Any]:
        # Real brokers answer over HTTP: cache briefly (invalidated after every local adjustment).
        if not isinstance(self.broker, PaperBroker) and self._positions is not None \
                and time.monotonic() - self._positions[0] < POSITIONS_TTL_SECONDS:
            return dict(self._positions[1])
        positions = {p.instrument.symbol: p for p in self.broker.get_account().positions
                     if p.quantity and p.instrument.market is self.market}
        self._positions = (time.monotonic(), positions)
        return dict(positions)

    def invalidate(self) -> None:
        self._positions = None

    def held(self) -> set[str]:
        return set(self.positions())

    def changes(self) -> list[SymbolChange]:
        if self._changes is None:
            self._changes = []
            if self.symbol_changes is not None:
                try:
                    self._changes = list(self.symbol_changes.changes(self.market))
                except Exception as exc:  # never fatal: renames are then detected on a later run
                    log.warning("symbol-change list unavailable: %s", exc)
        return self._changes

    def removed(self) -> dict[str, dict[str, Any]]:
        if self._removed is None:
            self._removed = {}
            if self.listings is not None:
                try:
                    self._removed = dict(self.listings.removed())
                except Exception as exc:
                    log.warning("listing removals unavailable: %s", exc)
        return self._removed

    def opened_on(self, symbol: str) -> date | None:
        fn = getattr(self.broker, "position_opened_on", None)
        return fn(symbol) if fn is not None else None

    # -- renames
    def rename_chain(self, symbol: str, session_date: date, *, after: date | None = None) -> list[SymbolChange]:
        if after is None:
            opened = self.opened_on(symbol)
            after = (opened - timedelta(days=1)) if opened is not None else session_date - REPORT_WINDOW
        return rename_chain(self.changes(), symbol, after=after, upto=session_date)

    def pending_rename(self, instrument: Instrument, session_date: date) -> Instrument | None:
        """New instrument for a held symbol renamed on/before ``session_date`` (not migrated yet)."""
        if instrument.symbol not in self.held():
            return None
        chain = self.rename_chain(instrument.symbol, session_date)
        return replace(instrument, symbol=chain[-1].new) if chain else None

    # -- frozen
    def frozen(self) -> set[str]:
        return self.registry.symbols() & self.held()

    def freezable(self) -> set[str]:
        return self.held() - self.core

    def mark(self, symbol: str) -> Decimal | None:
        marks = getattr(self.broker, "marks", None)
        if marks is not None:
            with contextlib.suppress(Exception):
                value = marks().get(symbol)
                if value is not None and value > 0:
                    return Decimal(value)
        entry = self.registry.get(symbol) or {}
        if entry.get("last_mark"):
            return Decimal(str(entry["last_mark"]))
        position = self.positions().get(symbol)
        return position.avg_cost if position is not None and position.avg_cost > 0 else None

    def listing_problem(self, symbol: str) -> str | None:
        if symbol not in self.freezable():
            return None
        entry = self.removed().get(symbol)
        if entry is None or entry.get("renamed_to"):
            return None
        return (f"absent from the official {self.market.value} listings since {entry.get('removed_on')} "
                "(delisted/suspended?); no rename on record")

    def corporate_action_problem(self, symbol: str) -> str | None:
        """Reason to freeze a held, non-core symbol with complex corporate actions awaiting manual review."""
        if self.review is None or symbol not in self.freezable():
            return None
        try:
            pending = self.review.pending_freeze(symbol)
        except Exception as exc:  # an unreadable queue never blocks the run (logged)
            log.warning("corporate-action review queue unreadable: %s", exc)
            return None
        if not pending:
            return None
        from trading_system.app.action_review import freeze_reason

        return freeze_reason(pending)

    def freeze(self, symbol: str, reason: str, *, kind: str, session_date: date) -> bool:
        """Freeze a held, non-core symbol; returns False if it may not be frozen (fail closed)."""
        if symbol not in self.freezable():
            return False
        reason = reason.removeprefix(f"{symbol}: ")
        current = self.registry.get(symbol) or {}
        if current.get("kind") == "corporate_action" and kind != "corporate_action":
            kind = "corporate_action"  # a manual-review freeze is only lifted by resolving the review item
            reason = str(current.get("reason", reason))
        new = self.registry.freeze(symbol, reason=reason, kind=kind, since=session_date, last_mark=self.mark(symbol))
        if new:
            hint = ("" if self.market is Market.IN else
                    " The U.S. has no free official rename feed: if it was renamed, migrate it manually.")
            if kind == "corporate_action":
                tail = ("It stays frozen until the review item is resolved (python -m trading_system review-actions "
                        "list / resolve); nothing is booked automatically.")
            else:
                tail = f"unfreezes automatically once it trades again with clean data.{hint}"
            self.alert("WARNING", f"Holding {symbol} frozen", f"{symbol}: {reason}. It is valued at its last mark "
                       f"({self.mark(symbol)}), excluded from trading and {tail}",
                       {"symbol": symbol, "reason": reason, "kind": kind, "since": session_date.isoformat()})
        return True

    def release(self, symbol: str, session_date: date) -> bool:
        current = self.registry.get(symbol)
        if current is None:
            return False
        if current.get("kind") == "corporate_action" and self.review is not None:
            try:
                pending = self.review.pending_freeze(symbol)
            except Exception as exc:  # unreadable queue: keep the manual-review freeze (fail safe)
                log.warning("corporate-action review queue unreadable; %s stays frozen: %s", symbol, exc)
                return False
            if pending:
                return False
        entry = self.registry.unfreeze(symbol)
        if entry is None:
            return False
        self.alert("INFO", f"Holding {symbol} unfrozen",
                   f"{symbol} has clean, current data again ({session_date}); frozen since {entry.get('since')} "
                   f"({entry.get('reason')}).", {"symbol": symbol, "entry": entry})
        return True


# --------------------------------------------------------------------------- corporate actions in settle


class CorporateActionsUnknownError(DataUnavailableError):
    """A held instrument's bars came from a source without a corporate-action feed.

    Splits cannot be ruled out, and a missed split values the pre-split quantity at post-split prices
    (a fake loss feeding risk/drawdown), so settlement fails closed and the run is retried.
    """


def frame_actions(frame: Any) -> list[CorporateAction] | None:
    """Corporate actions attached to a bar frame; ``None`` when the source declares it has no event feed."""
    attrs = getattr(frame, "attrs", {})
    if "corporate_actions" in attrs and attrs["corporate_actions"] is None:
        return None
    return _actions(frame)


def _actions(frame: Any) -> list[CorporateAction]:
    raw = getattr(frame, "attrs", {}).get("corporate_actions") or []
    out: list[CorporateAction] = []
    for item in raw:
        if isinstance(item, CorporateAction):
            out.append(item)
        elif isinstance(item, Mapping):
            with contextlib.suppress(KeyError, ValueError, TypeError):
                ex = item["ex_date"]
                out.append(CorporateAction(str(item.get("symbol", "")),
                                           ex if isinstance(ex, date) else date.fromisoformat(str(ex)[:10]),
                                           str(item["kind"]), float(item["value"]), str(item.get("source", ""))))
    return out


def action_key(market: Market, action: CorporateAction, symbol: str) -> str:
    """Value-free key: a provider re-adjusting the amount later must not re-apply the action."""
    return f"{market.value}:{action.kind}:{symbol}:{action.ex_date.isoformat()}"


class CorporateActionProcessor:
    """Applies symbol changes and corporate actions to paper holdings; reports them for real brokers."""

    def __init__(self, oms: Any, provider: Any, *, market: Market, guard: HoldingsGuard,
                 alert: Alerter | None = None, lookback_days: int = 10) -> None:
        self.oms, self.provider, self.market, self.guard = oms, provider, market, guard
        self.alert = alert or guard.alert
        self.lookback_days = lookback_days

    @property
    def paper(self) -> bool:
        return isinstance(self.oms.broker, PaperBroker)

    def _instruments(self) -> dict[str, Instrument]:
        out = {r.order.instrument.symbol: r.order.instrument for r in self.oms.store.orders(OPEN)
               if r.order.instrument.market is self.market}
        out.update({s: p.instrument for s, p in self.guard.positions().items()})
        return out

    def _cancel_open(self, symbol: str, reason: str) -> list[str]:
        cancelled: list[str] = []
        for record in self.oms.store.orders(OPEN):
            if record.order.instrument.symbol != symbol:
                continue
            try:
                self.oms.cancel(record.client_order_id, reason)
                cancelled.append(record.client_order_id)
            except Exception as exc:
                log.warning("could not cancel %s: %s", record.client_order_id, exc)
        return cancelled

    def process(self, session_date: date, *, latest: date | None = None) -> dict[str, Any]:
        """``latest``: the session being settled when ``session_date`` is an earlier, replayed one."""
        out: dict[str, Any] = {"renames": [], "actions": [], "cancelled": []}
        if self.paper:
            self._renames(session_date, out)
            self._corporate_actions(session_date, out, latest or session_date)
        else:
            self._report_only(session_date, out)
        return {k: v for k, v in out.items() if v}

    # -- renames
    def _renames(self, session_date: date, out: dict[str, Any]) -> None:
        held = self.guard.positions()
        for symbol, inst in sorted(self._instruments().items()):
            after = None
            if symbol not in held:  # open orders only: they were created on the previous session
                created = [r.order.created_at.date() for r in self.oms.store.orders(OPEN)
                           if r.order.instrument.symbol == symbol]
                after = min(created) - timedelta(days=1) if created else session_date - REPORT_WINDOW
            current = inst
            for change in self.guard.rename_chain(symbol, session_date, after=after):
                new = replace(current, symbol=change.new)
                reason = f"symbol changed {change.old} -> {change.new} effective {change.effective}"
                cancelled = self._cancel_open(change.old, reason)
                applied = self.oms.broker.rename_symbol(change.key, change.old, new, effective=change.effective)
                self.oms.apply_symbol_change(change.key, current, new)
                moved = self.guard.registry.rename(change.old, change.new)
                if self.guard.review is not None:
                    with contextlib.suppress(Exception):
                        self.guard.review.rename(change.old, change.new)
                current = new
                self.guard.invalidate()
                out["cancelled"].extend(cancelled)
                if applied is None:
                    continue
                record = {**change.to_dict(), "quantity": applied.get("quantity"), "cancelled_orders": cancelled,
                          "frozen_entry_moved": moved}
                out["renames"].append(record)
                self.alert("INFO", f"Symbol change applied: {change.old} -> {change.new}",
                           f"{change.name or change.old}: official NSE symbol change effective {change.effective}. "
                           f"Paper position ({applied.get('quantity')} shares), mark, OMS ledger and risk books "
                           f"migrated; {len(cancelled)} open order(s) cancelled.", record)

    # -- splits / bonuses / dividends
    def _frame(self, inst: Instrument, session_date: date) -> Any | None:
        try:
            return self.provider.get_daily_bars(inst, session_date - timedelta(days=self.lookback_days),
                                                session_date)
        except Exception as exc:
            log.info("no bars for corporate actions of %s: %s", inst.symbol, exc)
            return None

    @staticmethod
    def _close_on(frame: Any, session_date: date) -> Decimal | None:
        if frame is None or len(frame) == 0 or frame.index[-1].date() != session_date:
            return None
        with contextlib.suppress(TypeError, ValueError, KeyError):
            close = float(frame["close"].iloc[-1])
            if close > 0:
                return Decimal(str(round(close, 6)))
        return None

    def _dividend_factor(self, inst: Instrument, dividend: CorporateAction, actions: list[CorporateAction],
                         session_date: date, latest: date,
                         applied: Callable[[CorporateAction], bool]) -> Decimal | None:
        """Shares-per-current-share multiplier for a dividend amount stated per post-split share.

        Yahoo restates past dividends for every split known when fetched (up to ``latest``). The paper
        broker credits the *current* quantity, so the amount is scaled by each later split not yet applied
        to the position. A replay of an earlier session only sees events up to that session, so later ones
        come from a fetch up to ``latest``; ``None`` (deferred) if those cannot be known.
        """
        splits = {a.ex_date: a for a in actions if a.kind == SPLIT and dividend.ex_date < a.ex_date <= session_date}
        if latest > session_date:
            try:
                ref = frame_actions(self.provider.get_daily_bars(inst, dividend.ex_date, latest))
            except Exception as exc:
                log.info("no later events for the dividend of %s: %s", inst.symbol, exc)
                ref = None
            if ref is None:
                return None
            splits.update({a.ex_date: a for a in ref
                           if a.kind == SPLIT and dividend.ex_date < a.ex_date <= latest and a.ex_date not in splits})
        factor = Decimal(1)
        for split in splits.values():
            ratio = _dec(split.value)
            if ratio > 0 and ratio != 1 and not applied(split):
                factor *= ratio
        return factor

    def _corporate_actions(self, session_date: date, out: dict[str, Any], latest: date | None = None) -> None:
        latest = max(latest or session_date, session_date)
        broker = self.oms.broker
        unknown: list[str] = []
        frozen = self.guard.frozen()
        for symbol, position in sorted(self.guard.positions().items()):
            opened = self.guard.opened_on(symbol)
            if opened is None:
                continue
            frame = self._frame(position.instrument, session_date)
            known = frame_actions(frame)
            if known is None:
                if symbol not in frozen:  # frozen holdings catch up once they have clean data again
                    unknown.append(symbol)
                continue
            actions = known
            # A renamed holding's new-symbol history repeats the actions already applied under its old symbol.
            predecessors = broker.rename_predecessors(symbol)
            due = sorted((a for a in actions if opened < a.ex_date <= session_date and a.kind in (SPLIT, DIVIDEND)),
                         key=lambda a: (a.ex_date, 0 if a.kind == SPLIT else 1))
            for action in due:
                key = action_key(self.market, action, symbol)
                if any(broker.adjustment(action_key(self.market, action, old)) is not None for old in predecessors):
                    continue
                inst = position.instrument
                if action.kind == SPLIT:
                    ratio = _dec(action.value)
                    if ratio <= 0 or ratio == 1:
                        continue
                    close = self._close_on(frame, session_date) if action.ex_date == session_date else None
                    mark = self.guard.mark(symbol)  # last (pre-split) mark
                    price = close or (mark / ratio if mark is not None else None)
                    if price is None or price <= 0:
                        log.warning("no price for the cash-in-lieu of %s; split deferred", key)
                        continue
                    reason = f"{symbol} split/bonus x{_fmt(ratio)} ex {action.ex_date}: open orders cancelled"
                    cancelled = self._cancel_open(symbol, reason) if broker.adjustment(key) is None else []
                    applied = broker.apply_split(key, symbol, ratio, price, effective=action.ex_date)
                    self.oms.apply_split(key, inst, ratio, price)
                    out["cancelled"].extend(cancelled)
                    if applied is not None:
                        record = {**applied, "cancelled_orders": cancelled, "source": action.source}
                        out["actions"].append(record)
                        self.alert("INFO", f"Split/bonus applied: {symbol} x{_fmt(ratio)}",
                                   f"{symbol} ex {action.ex_date}: {applied['old_quantity']} -> "
                                   f"{applied['new_quantity']} shares, avg cost {applied['old_avg_cost']} -> "
                                   f"{applied['new_avg_cost']}, cash-in-lieu {applied['cash_in_lieu']}; "
                                   f"{len(cancelled)} open order(s) cancelled.", record)
                    self.guard.invalidate()
                    position = self.guard.positions().get(symbol, position)
                else:
                    credited = broker.adjustment(key)
                    if credited is None:
                        def is_applied(split: CorporateAction, symbol: str = symbol,
                                       olds: Any = predecessors) -> bool:
                            return any(broker.adjustment(action_key(self.market, split, s)) is not None
                                       for s in (symbol, *olds))

                        factor = self._dividend_factor(inst, action, actions, session_date, latest, is_applied)
                        if factor is None:
                            # Fail closed (retried next run): crediting later would use a later day's quantity.
                            raise CorporateActionsUnknownError(
                                f"dividend {key} replayed for {session_date}: splits up to {latest} cannot be "
                                "known (event source unavailable), so the as-traded amount is unknown; not "
                                "settling (retried)")
                        amount = _dec(action.value) * factor
                    else:
                        # Already credited at the broker: the OMS ledger (retry after a partial failure) must use
                        # exactly the broker's per-share amount.
                        amount = _dec(credited.get("amount_per_share", action.value))
                    applied = broker.apply_cash_dividend(key, symbol, amount, effective=action.ex_date)
                    self.oms.apply_cash_dividend(key, inst, amount)
                    if applied is not None:
                        record = {**applied, "source": action.source}
                        out["actions"].append(record)
                        self.alert("INFO", f"Dividend credited: {symbol}",
                                   f"{symbol} ex {action.ex_date}: {applied['quantity']} x {_fmt(amount)} = "
                                   f"{applied['credit']} credited to paper cash (gross; taxes not modelled).", record)
        if unknown:
            raise CorporateActionsUnknownError(
                f"corporate actions unknown for held {', '.join(unknown)} on {session_date}: the bars came from a "
                "source without an event feed, so a split/dividend cannot be ruled out; not settling (retried when "
                "the event source is back)")

    # -- real brokers: report only
    def _report_only(self, session_date: date, out: dict[str, Any]) -> None:
        reported: list[dict[str, Any]] = []
        for symbol, position in sorted(self.guard.positions().items()):
            items: list[tuple[str, dict[str, Any]]] = []
            for change in self.guard.rename_chain(symbol, session_date, after=session_date - REPORT_WINDOW):
                items.append((change.key, change.to_dict()))
            for action in _actions(self._frame(position.instrument, session_date)):
                if session_date - REPORT_WINDOW < action.ex_date <= session_date:
                    items.append((action_key(self.market, action, symbol),
                                  {"symbol": symbol, "kind": action.kind, "ex_date": action.ex_date.isoformat(),
                                   "value": action.value, "source": action.source}))
            for key, record in items:
                marker = f"ca_reported:{key}"
                if self.oms.store.meta(marker):
                    continue
                self.oms.store.set_meta(marker, session_date.isoformat())
                reported.append(record)
                self.alert("INFO", f"Corporate action on held {symbol} (broker-handled)",
                           f"{record}. The broker applies it; nothing was changed locally. If reconciliation "
                           "breaks afterwards, verify at the broker and re-baseline the OMS ledger.", record)
        out["reported"] = reported


def guard_prices(prices: Mapping[str, Decimal], instruments: Iterable[Instrument], guard: HoldingsGuard | None,
                 used: dict[str, Decimal] | None = None) -> dict[str, Decimal]:
    """Value frozen holdings at their last good mark (documented valuation choice).

    A frozen symbol's current close is not trusted (e.g. an unapplied split under unknown corporate actions),
    so the last mark replaces it; the current price is kept only when no mark is known.
    """
    out = dict(prices)
    if guard is None:
        return out
    frozen = guard.frozen()
    for inst in instruments:
        if inst.symbol in frozen:
            mark = guard.mark(inst.symbol)
            if mark is not None:
                out[inst.symbol] = mark
                if used is not None:
                    used[inst.symbol] = mark
    return out


def describe_frozen(guard: HoldingsGuard) -> dict[str, Any]:
    entries = guard.registry.entries()
    return {s: {k: entries[s].get(k) for k in ("reason", "kind", "since", "last_mark")}
            for s in sorted(guard.frozen())}
