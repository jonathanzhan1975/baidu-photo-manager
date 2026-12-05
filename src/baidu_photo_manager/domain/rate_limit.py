"""Deterministic rate-limiter with random jitter and exponential backoff."""
from __future__ import annotations

import random

from .protocols import ClockProtocol


class RateLimiter:
    def __init__(
        self,
        clock: ClockProtocol,
        min_interval: float = 0.5,
        max_interval: float = 1.5,
        max_backoff: float = 60.0,
        seed: int | None = None,
    ) -> None:
        self._clock = clock
        self._min_interval = max(0.0, min_interval)
        self._max_interval = max(self._min_interval, max_interval)
        self._max_backoff = max(1.0, max_backoff)
        self._rng = random.Random(seed)
        self._last_request_at: float | None = None
        self._consecutive_rate_limits = 0

    def wait_slot(self) -> float:
        """Sleep to respect [min_interval, max_interval] pacing since previous call."""
        now = self._clock.now()
        slept = 0.0
        if self._last_request_at is not None and self._max_interval > 0:
            target_gap = self._rng.uniform(self._min_interval, self._max_interval)
            elapsed = now - self._last_request_at
            if elapsed < target_gap:
                slept = target_gap - elapsed
                self._clock.sleep(slept)
        self._last_request_at = self._clock.now()
        return slept

    def record_success(self) -> None:
        self._consecutive_rate_limits = 0

    def backoff_for_rate_limit(self) -> float:
        """Compute exponential backoff with jitter and sleep via clock."""
        self._consecutive_rate_limits += 1
        base = min(self._max_backoff, (2.0 ** self._consecutive_rate_limits))
        jitter = self._rng.uniform(0.0, min(2.0, base * 0.25))
        delay = min(self._max_backoff, base + jitter)
        self._clock.sleep(delay)
        self._last_request_at = self._clock.now()
        return delay

    @property
    def consecutive_rate_limits(self) -> int:
        return self._consecutive_rate_limits
