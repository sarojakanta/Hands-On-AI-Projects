"""Rate limiters with one interface: ``hit(key) -> RateLimitResult``.

* ``SlidingWindowRateLimiter``: in memory, exact sliding window, one process.
* ``DatabaseRateLimiter``: counters in the database, shared by every API process that uses it
  (``RATE_LIMIT_STORE=database``). Sliding-window approximation over two fixed windows; the
  increment is one atomic upsert, so concurrent processes cannot both slip under the limit.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    retry_after_seconds: int


class SlidingWindowRateLimiter:
    def __init__(
        self,
        limit: int,
        window_seconds: float = 60.0,
        *,
        max_keys: int = 100_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, key: str) -> RateLimitResult:
        now = self._clock()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
                if len(self._hits) > self.max_keys:  # bound memory: drop least recently used key
                    self._hits.popitem(last=False)
            else:
                self._hits.move_to_end(key)
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                retry = max(1, int(hits[0] + self.window - now) + 1)
                return RateLimitResult(False, retry)
            hits.append(now)
            return RateLimitResult(True, 0)

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


class DatabaseRateLimiter:
    """Shared limiter. Counts the hit first (atomic upsert), then decides, so a hit that is refused
    still counts: a client hammering the endpoint stays blocked instead of getting through each window.

    Estimate = previous window's count x (share of it still inside the sliding window) + current count.
    Uses its own short transaction, so counting does not depend on the request succeeding.
    """

    def __init__(self, limit: int, window_seconds: float = 60.0, *,
                 session_factory: Callable[[], object] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._session_factory = session_factory

    def _session(self):  # type: ignore[no-untyped-def]
        if self._session_factory is not None:
            return self._session_factory()
        from database.session import get_session_factory

        return get_session_factory()()

    def hit(self, key: str) -> RateLimitResult:
        from sqlalchemy import select

        from models.system import RateLimitCounter

        now = self._clock()
        current = int(now // self.window)
        elapsed = (now % self.window) / self.window
        key = key[:160]
        session = self._session()
        try:
            dialect = session.get_bind().dialect.name
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            stmt = insert(RateLimitCounter).values(key=key, window=current, count=1)
            session.execute(stmt.on_conflict_do_update(index_elements=["key", "window"],
                                                       set_={"count": RateLimitCounter.count + 1}))
            counts = dict(session.execute(select(RateLimitCounter.window, RateLimitCounter.count).where(
                RateLimitCounter.key == key, RateLimitCounter.window.in_((current - 1, current)))).all())
            session.commit()
        finally:
            session.close()
        estimate = counts.get(current - 1, 0) * (1 - elapsed) + counts.get(current, 0)
        if estimate > self.limit:
            return RateLimitResult(False, max(1, int(self.window * (1 - elapsed)) + 1))
        return RateLimitResult(True, 0)

    def reset(self, key: str | None = None) -> None:
        from sqlalchemy import delete

        from models.system import RateLimitCounter

        session = self._session()
        try:
            stmt = delete(RateLimitCounter)
            if key is not None:
                stmt = stmt.where(RateLimitCounter.key == key[:160])
            session.execute(stmt)
            session.commit()
        finally:
            session.close()


def build_login_limiter(store: str, limit: int, window_seconds: float = 60.0):  # type: ignore[no-untyped-def]
    if store == "database":
        return DatabaseRateLimiter(limit, window_seconds)
    return SlidingWindowRateLimiter(limit, window_seconds)
