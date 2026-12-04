"""In-memory brute-force protection for /auth/login.

After `max_attempts` consecutive failed logins for a username within `window_seconds`, that username
is locked for `window_seconds`. Keyed by username (known or not) so the response never reveals
whether an account exists. State is per process (single uvicorn worker by contract); a shared store
such as Redis would be needed for horizontal scaling.
"""
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

MAX_TRACKED_USERNAMES = 10_000


@dataclass
class _Entry:
    failures: list[float] = field(default_factory=list)
    locked_until: float = 0.0


class LoginLockout:
    def __init__(self, max_attempts: int = 5, window_seconds: int = 300,
                 clock: Callable[[], float] = time.monotonic):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def retry_after(self, username: str) -> int:
        """Seconds until the username may try again (0 = not locked)."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(username)
            if entry is None or entry.locked_until <= now:
                return 0
            return max(1, int(entry.locked_until - now + 0.999))

    def register_failure(self, username: str) -> bool:
        """Record a failed attempt. Returns True if this failure triggered a lock."""
        now = self._clock()
        with self._lock:
            self._prune(now)
            entry = self._entries.setdefault(username, _Entry())
            entry.failures = [t for t in entry.failures if now - t < self.window_seconds]
            entry.failures.append(now)
            if len(entry.failures) >= self.max_attempts:
                entry.locked_until = now + self.window_seconds
                entry.failures.clear()
                return True
            return False

    def reset(self, username: str) -> None:
        with self._lock:
            self._entries.pop(username, None)

    def _prune(self, now: float) -> None:
        """Bound memory: drop idle entries, and the oldest ones if still over capacity."""
        if len(self._entries) < MAX_TRACKED_USERNAMES:
            return
        for key in [k for k, e in self._entries.items()
                    if e.locked_until <= now and all(now - t >= self.window_seconds for t in e.failures)]:
            del self._entries[key]
        while len(self._entries) >= MAX_TRACKED_USERNAMES:
            self._entries.pop(next(iter(self._entries)))
