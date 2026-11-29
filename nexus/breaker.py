"""A thread-safe circuit breaker implementation.

States: CLOSED -> OPEN -> HALF_OPEN -> CLOSED/OPEN.
Designed to wrap individual API keys so one dead key never poisons the pool.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional, TypeVar

T = TypeVar("T")


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(Exception):
    """Raised when a call is rejected because the circuit is open."""


@dataclass
class BreakerStats:
    state: BreakerState = BreakerState.CLOSED
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    last_failure_time: Optional[float] = None
    opened_at: Optional[float] = None
    total_successes: int = 0
    total_failures: int = 0
    total_rejected: int = 0
    half_open_in_flight: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state.value,
                "consecutive_failures": self.consecutive_failures,
                "consecutive_successes": self.consecutive_successes,
                "last_failure_time": self.last_failure_time,
                "opened_at": self.opened_at,
                "total_successes": self.total_successes,
                "total_failures": self.total_failures,
                "total_rejected": self.total_rejected,
            }


class CircuitBreaker:
    """Wrap a callable with circuit-breaker semantics.

    Parameters come from :class:`nexus.config.BreakerConfig`.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        success_threshold: int = 2,
        recovery_timeout: float = 30.0,
        half_open_max_calls: int = 1,
        name: str = "",
    ) -> None:
        self.failure_threshold = failure_threshold
        self.success_threshold = success_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = max(1, half_open_max_calls)
        self.name = name
        self.stats = BreakerStats()

    # ---- state helpers -------------------------------------------------
    def _now(self) -> float:
        return time.monotonic()

    def _before_call(self) -> None:
        st = self.stats
        with st._lock:
            if st.state is BreakerState.OPEN:
                elapsed = self._now() - (st.opened_at or 0.0)
                if elapsed >= self.recovery_timeout:
                    st.state = BreakerState.HALF_OPEN
                    st.half_open_in_flight = 0
                    st.consecutive_successes = 0
                else:
                    st.total_rejected += 1
                    raise CircuitOpenError(
                        f"circuit '{self.name}' open; "
                        f"retry in {self.recovery_timeout - elapsed:.1f}s"
                    )
            if st.state is BreakerState.HALF_OPEN:
                if st.half_open_in_flight >= self.half_open_max_calls:
                    st.total_rejected += 1
                    raise CircuitOpenError(
                        f"circuit '{self.name}' half-open probe limit reached"
                    )
                st.half_open_in_flight += 1

    def _on_success(self) -> None:
        st = self.stats
        with st._lock:
            st.consecutive_failures = 0
            st.consecutive_successes += 1
            st.total_successes += 1
            if st.state is BreakerState.HALF_OPEN:
                st.half_open_in_flight = max(0, st.half_open_in_flight - 1)
                if st.consecutive_successes >= self.success_threshold:
                    st.state = BreakerState.CLOSED
            # CLOSED stays closed.

    def _on_failure(self) -> None:
        st = self.stats
        with st._lock:
            st.consecutive_successes = 0
            st.consecutive_failures += 1
            st.total_failures += 1
            st.last_failure_time = self._now()
            if st.state is BreakerState.HALF_OPEN:
                st.half_open_in_flight = max(0, st.half_open_in_flight - 1)
                st.state = BreakerState.OPEN
                st.opened_at = st.last_failure_time
            elif st.state is BreakerState.CLOSED:
                if st.consecutive_failures >= self.failure_threshold:
                    st.state = BreakerState.OPEN
                    st.opened_at = st.last_failure_time

    # ---- public API ----------------------------------------------------
    def call(self, fn: Callable[[], T]) -> T:
        self._before_call()
        try:
            result = fn()
        except Exception:
            self._on_failure()
            raise
        self._on_success()
        return result

    def reset(self) -> None:
        st = self.stats
        with st._lock:
            st.state = BreakerState.CLOSED
            st.consecutive_failures = 0
            st.consecutive_successes = 0
            st.opened_at = None
            st.half_open_in_flight = 0

    def force_open(self) -> None:
        st = self.stats
        with st._lock:
            st.state = BreakerState.OPEN
            st.opened_at = self._now()
