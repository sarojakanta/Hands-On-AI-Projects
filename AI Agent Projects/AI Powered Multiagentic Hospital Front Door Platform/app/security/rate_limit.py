"""In-memory sliding-window rate limiter (single process).

For multi-instance deployments replace the store with Redis; the interface stays the same.
"""
import threading
import time
from collections import defaultdict, deque

from fastapi import Request

from app.core.config import get_settings
from app.core.errors import RateLimited


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window: float) -> None:
        """Record a hit; raise :class:`RateLimited` when over ``limit`` within ``window`` seconds."""
        t = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= t - window:
                q.popleft()
            if len(q) >= limit:
                raise RateLimited("Too many requests. Please slow down and try again shortly.",
                                  details={"retry_after_seconds": int(window - (t - q[0])) + 1})
            q.append(t)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindowLimiter()


def rate_limit(bucket: str):
    """FastAPI dependency factory: ``Depends(rate_limit('chat'))``."""

    def dependency(request: Request) -> None:
        s = get_settings()
        if not s.rate_limit_enabled:
            return
        limit = {"chat": s.rate_limit_chat, "auth": s.rate_limit_auth}.get(bucket, s.rate_limit_chat)
        client = request.client.host if request.client else "unknown"
        limiter.check(f"{bucket}:{client}", limit, s.rate_limit_window_seconds)

    return dependency
