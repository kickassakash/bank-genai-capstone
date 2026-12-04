"""In-memory sliding-window rate limiter (single gateway instance; use Redis for horizontal scale)."""
import math
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int


class SlidingWindowRateLimiter:
    """Sliding-window log: at most `limit` requests per key in any `window_s` seconds.

    Keys are kept in LRU order and bounded by `max_keys` so memory cannot grow without limit.
    The gateway runs on one asyncio event loop, so no locking is required.
    """

    def __init__(self, limit: int, window_s: float = 60.0, max_keys: int = 50_000,
                 clock: Callable[[], float] = time.monotonic):
        self.limit = max(1, int(limit))
        self.window_s = window_s
        self.max_keys = max_keys
        self.clock = clock
        self._hits: OrderedDict[str, deque] = OrderedDict()

    def hit(self, key: str) -> RateDecision:
        now = self.clock()
        q = self._hits.get(key)
        if q is None:
            q = self._hits[key] = deque()
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
        else:
            self._hits.move_to_end(key)
        cutoff = now - self.window_s
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.limit:
            retry = max(1, math.ceil(q[0] + self.window_s - now))
            return RateDecision(False, self.limit, 0, retry)
        q.append(now)
        return RateDecision(True, self.limit, self.limit - len(q), 0)
