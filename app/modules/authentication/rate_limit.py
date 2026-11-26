"""In-process sliding-window rate limiter (no Redis).

LIMITATION: the counters live in the memory of one process. With several uvicorn workers or
several containers each process counts separately, so the effective limit is multiplied by the
number of processes. Run the API as a single process (the documented deployment) or replace this
class with a shared implementation later. A PostgreSQL-backed limiter would need a new table,
which is outside the B2 scope.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

_MAX_KEYS = 100_000


@dataclass(frozen=True)
class Rule:
    key: str
    limit: int
    window_seconds: int


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = {}

    def acquire(self, *rules: Rule) -> int | None:
        """Record one attempt for every rule, or none when any rule is exhausted.

        Returns ``None`` when allowed, otherwise the seconds to wait (at least 1).
        """
        with self._lock:
            now = self._clock()
            if len(self._events) > _MAX_KEYS:
                self._purge(now)
            retry_after = 0
            for rule in rules:
                events = self._events.get(rule.key)
                if events is None:
                    continue
                while events and events[0] <= now - rule.window_seconds:
                    events.popleft()
                if len(events) >= rule.limit:
                    wait = math.ceil(events[0] + rule.window_seconds - now)
                    retry_after = max(retry_after, wait, 1)
            if retry_after:
                return retry_after
            for rule in rules:
                self._events.setdefault(rule.key, deque()).append(now)
            return None

    def _purge(self, now: float) -> None:
        # Longest window used by the application is one hour.
        for key in [k for k, events in self._events.items() if not events or events[-1] <= now - 3600]:
            del self._events[key]
