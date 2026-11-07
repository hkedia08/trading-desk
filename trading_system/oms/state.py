"""Order lifecycle state machine over ``core.models.OrderStatus``.

NEW --> SUBMITTED --> PARTIALLY_FILLED --> FILLED
 |          |  \\            |  \\
 |          |   +--> EXPIRED  |   +--> EXPIRED
 |          +--> REJECTED     +--> CANCELLED
 +--> REJECTED / CANCELLED    (SUBMITTED --> FILLED / CANCELLED directly is also legal)

Terminal: FILLED, CANCELLED, REJECTED, EXPIRED. Self-transitions are idempotent no-ops.
"""

from __future__ import annotations

from trading_system.core.models import OrderStatus

S = OrderStatus

TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    S.NEW: frozenset({S.SUBMITTED, S.REJECTED, S.CANCELLED}),
    S.SUBMITTED: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED}),
    S.PARTIALLY_FILLED: frozenset({S.FILLED, S.CANCELLED, S.EXPIRED}),
    S.FILLED: frozenset(),
    S.CANCELLED: frozenset(),
    S.REJECTED: frozenset(),
    S.EXPIRED: frozenset(),
}
TERMINAL = frozenset(status for status, nxt in TRANSITIONS.items() if not nxt)
OPEN = frozenset({S.SUBMITTED, S.PARTIALLY_FILLED})


class InvalidTransitionError(Exception):
    def __init__(self, current: OrderStatus, target: OrderStatus) -> None:
        super().__init__(f"Illegal order transition {current.value} -> {target.value}")
        self.current = current
        self.target = target


def can_transition(current: OrderStatus, target: OrderStatus) -> bool:
    return current is target or target in TRANSITIONS[current]


def check_transition(current: OrderStatus, target: OrderStatus) -> bool:
    """Return True if a state change is needed, False for a no-op; raise if illegal."""
    if current is target:
        return False
    if target not in TRANSITIONS[current]:
        raise InvalidTransitionError(current, target)
    return True


def is_terminal(status: OrderStatus) -> bool:
    return status in TERMINAL
