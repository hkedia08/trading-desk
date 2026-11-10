"""Sliding-window rate limiter kept strictly below SEBI's 10 orders/second algo threshold."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable

SEBI_ORDERS_PER_SECOND_THRESHOLD = 10
DEFAULT_MAX_PER_SECOND = 8


class RateLimiter:
    """Allow at most ``max_per_second`` acquisitions in any rolling ``window`` (>= 1 s) seconds.

    Both ``max_per_second < 10`` and ``window >= 1`` are enforced, so no configuration can exceed
    SEBI's 10 orders/second threshold in any one-second span.
    """

    def __init__(self, max_per_second: int = DEFAULT_MAX_PER_SECOND, *, window: float = 1.0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if max_per_second < 1:
            raise ValueError("max_per_second must be >= 1")
        if max_per_second >= SEBI_ORDERS_PER_SECOND_THRESHOLD:
            raise ValueError(
                f"max_per_second must stay below the SEBI threshold of "
                f"{SEBI_ORDERS_PER_SECOND_THRESHOLD}/s"
            )
        if window < 1.0:
            raise ValueError("window must be >= 1 second so bursts cannot exceed the per-second cap")
        self.max_per_second = max_per_second
        self.window = window
        self._clock = clock
        self._sleep = sleep
        self._stamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Block until a slot is free; return seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                while self._stamps and now - self._stamps[0] >= self.window:
                    self._stamps.popleft()
                if len(self._stamps) < self.max_per_second:
                    self._stamps.append(now)
                    return waited
                delay = self.window - (now - self._stamps[0])
            delay = max(delay, 1e-6)
            self._sleep(delay)
            waited += delay


class MultiWindowRateLimiter:
    """Several sliding windows at once, e.g. 8/s + 200/min + 900/h + 6500/day (per process).

    An acquisition succeeds only when every window has room, so the tightest window always wins. The
    one-second window is mandatory and must stay below SEBI's 10 orders/second threshold.
    """

    def __init__(self, limits: tuple[tuple[int, float], ...], *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not limits:
            raise ValueError("at least one (count, window) limit is required")
        per_second = [count for count, window in limits if window == 1.0]
        if not per_second or min(per_second) >= SEBI_ORDERS_PER_SECOND_THRESHOLD:
            raise ValueError(f"a (count < {SEBI_ORDERS_PER_SECOND_THRESHOLD}, 1.0 s) window is required")
        for count, window in limits:
            if count < 1 or window < 1.0:
                raise ValueError(f"invalid limit {count}/{window}s: count >= 1 and window >= 1 s required")
        self.limits = tuple(limits)
        self._clock = clock
        self._sleep = sleep
        self._stamps: list[deque[float]] = [deque() for _ in limits]
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Block until every window has a free slot; return seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                delay = 0.0
                for (count, window), stamps in zip(self.limits, self._stamps, strict=True):
                    while stamps and now - stamps[0] >= window:
                        stamps.popleft()
                    if len(stamps) >= count:
                        delay = max(delay, window - (now - stamps[0]))
                if delay <= 0:
                    for stamps in self._stamps:
                        stamps.append(now)
                    return waited
            delay = max(delay, 1e-6)
            self._sleep(delay)
            waited += delay
