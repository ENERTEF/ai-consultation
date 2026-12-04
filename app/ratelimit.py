"""Per-client rate limits for the endpoints that cost money or fill queues (SEC-04, SEC-06).

Sliding window per key: the authenticated subject when there is one,
otherwise the client IP. Behind a reverse proxy the client IP is only
correct when uvicorn trusts the proxy's X-Forwarded-For (FORWARDED_ALLOW_IPS,
see docs/deployment.md).

shortcut: counters live in process memory, so limits hold only with a single
app process; move them to Redis together with the session store before
running a second replica.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from app.auth import AuthenticatedUser, get_current_user
from app.config import settings

logger = logging.getLogger(__name__)


class RateLimiter:
    """At most *limit* hits per key within *window_seconds*; a limit of 0 disables it."""

    def __init__(self, scope: str, limit: int, window_seconds: float) -> None:
        self.scope = scope
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()  # sync routes run concurrently in the threadpool
        self._last_sweep = 0.0

    def check(self, key: str) -> None:
        """Record a hit for *key*, or raise 429 with Retry-After when over the limit."""
        if self.limit <= 0:
            return
        now = time.monotonic()
        with self._lock:
            self._sweep(now)
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                retry_after = int(self.window - (now - hits[0])) + 1
                logger.warning("Rate limit exceeded", extra={"event": "rate_limited", "scope": self.scope})
                raise HTTPException(
                    status_code=429, detail="Too many requests", headers={"Retry-After": str(retry_after)}
                )
            hits.append(now)

    def _sweep(self, now: float) -> None:
        """Forget keys idle for a whole window, so memory stays bounded by recent clients."""
        if now - self._last_sweep < self.window:
            return
        self._last_sweep = now
        for key, hits in list(self._hits.items()):
            if not hits or now - hits[-1] >= self.window:
                del self._hits[key]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


CHAT = RateLimiter("chat", settings.rate_limit_chat_per_minute, 60)
SUBMISSIONS = RateLimiter("submissions", settings.rate_limit_submissions_per_hour, 3600)
PROFILE_WRITES = RateLimiter("profile_writes", settings.rate_limit_profile_writes_per_hour, 3600)
ALL = (CHAT, SUBMISSIONS, PROFILE_WRITES)


def rate_limit(limiter: RateLimiter) -> Callable[..., None]:
    """FastAPI dependency applying *limiter* to the caller."""

    def dependency(
        request: Request,
        user: Annotated[AuthenticatedUser | None, Depends(get_current_user)],
    ) -> None:
        if user is not None:
            limiter.check(f"sub:{user.sub}")
        else:
            limiter.check(f"ip:{request.client.host if request.client else 'unknown'}")

    return dependency
