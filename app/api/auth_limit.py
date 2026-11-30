import math
import threading
import time
from collections import deque

OVERFLOW = "overflow"


class FailureLimiter:
    """Sliding-window cap on failed authentication attempts per client.

    State is in memory (the API runs as one process). When the table is full, new clients
    share one overflow bucket instead of growing memory or being refused outright.
    """

    def __init__(self, limit=10, window=60.0, max_clients=10_000, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self.max_clients = max_clients
        self.clock = clock
        self.failures: dict[str, deque[float]] = {}
        self.lock = threading.Lock()

    def _slot(self, key):
        return key if key in self.failures or len(self.failures) < self.max_clients else OVERFLOW

    def _recent(self, key):
        recent = self.failures.get(key)
        cutoff = self.clock() - self.window
        while recent and recent[0] <= cutoff:
            recent.popleft()
        if recent is not None and not recent:
            del self.failures[key]
            return None
        return recent

    def retry_after(self, key):
        """Seconds until `key` may try again, or 0 when it is not blocked."""
        with self.lock:
            recent = self._recent(self._slot(key))
            if recent is None or len(recent) < self.limit:
                return 0
            return max(1, math.ceil(recent[0] + self.window - self.clock()))

    def record(self, key):
        with self.lock:
            slot = self._slot(key)
            self._recent(slot)
            self.failures.setdefault(slot, deque()).append(self.clock())
