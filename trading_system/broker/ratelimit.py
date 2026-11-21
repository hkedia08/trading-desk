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

