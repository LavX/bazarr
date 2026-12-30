# coding=utf-8
"""Growing-delay login rate limiter keyed on (ip, username).

Never permanently locks any account across addresses: each (ip, username) pair
accumulates a bounded growing backoff delay that resets on successful sign-in
or after an idle window.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict

from app.auth.keys import normalize_username

logger = logging.getLogger(__name__)

# Growing backoff delays in seconds after consecutive failures from one address
# for one username. The first four failures incur no wait so typos are forgiving;
# from the fifth failure onward delays grow smoothly and cap at 300 seconds.
DEFAULT_DELAY_SCHEDULE: tuple[int, ...] = (0, 0, 0, 0, 2, 5, 10, 30, 60, 120, 300)
DEFAULT_IDLE_RESET_SECONDS = 900  # 15 minutes
DEFAULT_MAX_ENTRIES = 10000


class LoginRateLimiter:
    """Thread-safe bounded LRU backoff limiter keyed by ``(ip, username_key)``."""

    def __init__(
        self,
        *,
        delay_schedule: tuple[int, ...] = DEFAULT_DELAY_SCHEDULE,
        idle_reset_seconds: int = DEFAULT_IDLE_RESET_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        clock=time.monotonic,
    ) -> None:
        self._schedule = delay_schedule
        self._idle_reset = idle_reset_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (fail_count, next_allowed_at, last_fail_at)
        self._entries: OrderedDict[tuple[str, str], tuple[int, float, float]] = (
            OrderedDict()
        )

    @staticmethod
    def _key(ip: str | None, username: str | None) -> tuple[str, str]:
        return (str(ip or ""), normalize_username(str(username or "")))

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    def check_retry_after(
        self, ip: str | None, username: str | None, *, now: float | None = None
    ) -> int:
        """Return positive Retry-After seconds if currently throttled, else 0."""
        key = self._key(ip, username)
        current = self._now(now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return 0
            _count, next_allowed_at, last_fail_at = entry
            if current - last_fail_at > self._idle_reset:
                del self._entries[key]
                return 0
            remaining = next_allowed_at - current
            if remaining <= 0:
                return 0
            self._entries.move_to_end(key)
            return max(1, int(math.ceil(remaining)))

    def record_failure(
        self, ip: str | None, username: str | None, *, now: float | None = None
    ) -> int:
        """Record a failed attempt and return the delay applied in seconds."""
        key = self._key(ip, username)
        current = self._now(now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and (current - entry[2]) <= self._idle_reset:
                count = entry[0] + 1
            else:
                count = 1
            idx = min(count - 1, len(self._schedule) - 1)
            delay = int(self._schedule[idx])
            self._entries[key] = (count, current + delay, current)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        if delay > 0:
            logger.warning(
                "Auth audit: sign-in slow-down applied for user %r from %s "
                "(failures=%s, retry_after=%ss)",
                key[1] or "<unknown>",
                key[0] or "<unknown>",
                count,
                delay,
            )
        return delay

    def clear(self, ip: str | None, username: str | None) -> None:
        """Reset failures for one ``(ip, username)`` pair after a successful sign-in."""
        key = self._key(ip, username)
        with self._lock:
            self._entries.pop(key, None)

    def clear_all(self) -> None:
        """Clear all tracked rate-limit entries."""
        with self._lock:
            self._entries.clear()


login_rate_limiter = LoginRateLimiter()
