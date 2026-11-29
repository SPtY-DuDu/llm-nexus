"""Token-bucket rate limiter (thread-safe, zero dependencies)."""

from __future__ import annotations

import threading
import time


class RateLimiter:
    """Classic token bucket.

    capacity  = burst tokens
    refill    = rate tokens per second
    """

    def __init__(self, rate_per_minute: int = 0, burst: int = 0) -> None:
        self.rate = rate_per_minute / 60.0 if rate_per_minute > 0 else 0.0
        self.capacity = float(burst if burst > 0 else rate_per_minute)
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.rate > 0 and self.capacity > 0

    def _refill(self) -> None:
        now = time.monotonic()
        dt = now - self._last
        self._last = now
        if self.enabled:
            self._tokens = min(self.capacity, self._tokens + dt * self.rate)

    def allow(self, tokens: int = 1) -> bool:
        if not self.enabled:
            return True
        with self._lock:
            self._refill()
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False

    def retry_after(self, tokens: int = 1) -> float:
        """Seconds until `tokens` are available."""
        if not self.enabled:
            return 0.0
        with self._lock:
            self._refill()
            if self._tokens >= tokens:
                return 0.0
            need = tokens - self._tokens
            return round(need / self.rate, 2) if self.rate else 0.0

    def snapshot(self) -> dict:
        with self._lock:
            self._refill()
            return {
                "enabled": self.enabled,
                "rate_per_minute": round(self.rate * 60, 1),
                "capacity": self.capacity,
                "tokens_available": round(self._tokens, 2),
            }
