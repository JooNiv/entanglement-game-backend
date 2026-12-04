import time
from collections import deque


class RateLimiter:
    """Allows at most limit hits per window for each key."""

    def __init__(self, limit, window_seconds=60.0):
        self.limit = limit
        self.window = window_seconds
        self._hits = {}

    def allow(self, key, now=None):
        if self.limit <= 0:
            return True
        now = time.monotonic() if now is None else now
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def prune(self, now=None):
        now = time.monotonic() if now is None else now
        for key, hits in list(self._hits.items()):
            if not hits or hits[-1] <= now - self.window:
                del self._hits[key]
