"""Upstream pool with API-key rotation and per-key circuit breakers.

This is the component that solves the "my key burned out" problem: each key is
independently breaker-protected; exhausted/invalid keys are skipped and the
pool transparently fails over to healthy keys and upstreams.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .breaker import CircuitBreaker, CircuitOpenError
from .config import BreakerConfig, Config, Upstream


@dataclass
class KeySlot:
    """One API key with its own breaker and health counters."""

    key: str
    breaker: CircuitBreaker
    use_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    total_latency_ms: float = 0.0
    last_used: float = 0.0
    disabled_until: float = 0.0  # epoch seconds; cooldown for auth failures
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def hint(self) -> str:
        if len(self.key) <= 10:
            return "sk-***"
        return f"{self.key[:6]}***{self.key[-4:]}"

    @property
    def avg_latency_ms(self) -> float:
        with self._lock:
            return round(self.total_latency_ms / self.success_count, 1) if self.success_count else 0.0

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "hint": self.hint,
                "use_count": self.use_count,
                "success_count": self.success_count,
                "failure_count": self.failure_count,
                "avg_latency_ms": self.avg_latency_ms,
                "cooldown_remaining": round(max(0.0, self.disabled_until - time.time()), 1),
                **self.breaker.stats.snapshot(),
            }

    def mark_used(self) -> None:
        with self._lock:
            self.use_count += 1
            self.last_used = time.time()

    def mark_success(self, latency_ms: float) -> None:
        with self._lock:
            self.success_count += 1
            self.total_latency_ms += latency_ms

    def mark_failure(self) -> None:
        with self._lock:
            self.failure_count += 1

    def cooldown(self, seconds: float) -> None:
        with self._lock:
            self.disabled_until = time.time() + seconds


@dataclass
class UpstreamSlot:
    upstream: Upstream
    keys: List[KeySlot]
    rr_index: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def name(self) -> str:
        return self.upstream.name

    def healthy_keys(self) -> List[KeySlot]:
        now = time.time()
        result = []
        for k in self.keys:
            if k.disabled_until > now:
                continue
            try:
                # probe breaker state without consuming a half-open slot
                st = k.breaker.stats.snapshot()
                if st["state"] == "open":
                    continue
            except Exception:
                continue
            result.append(k)
        return result

    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "base_url": self.upstream.base_url,
            "protocol": self.upstream.protocol,
            "rotation": self.upstream.rotation,
            "enabled": self.upstream.enabled,
            "key_count": len(self.keys),
            "healthy_keys": len(self.healthy_keys()),
            "keys": [k.snapshot() for k in self.keys],
        }


class UpstreamPool:
    """Selects healthy (upstream, key) pairs using a pluggable strategy."""

    def __init__(self, config: Config, auth_cooldown: float = 300.0) -> None:
        self.config = config
        self.auth_cooldown = auth_cooldown
        self._lock = threading.RLock()
        self._rr_cursor = 0  # global round-robin cursor across all keys
        self._slots: List[UpstreamSlot] = []
        bc = config.breaker
        for up in config.upstreams:
            if not up.enabled:
                continue
            keys = [
                KeySlot(
                    key=k,
                    breaker=CircuitBreaker(
                        failure_threshold=bc.failure_threshold,
                        success_threshold=bc.success_threshold,
                        recovery_timeout=bc.recovery_timeout,
                        half_open_max_calls=bc.half_open_max_calls,
                        name=f"{up.name}/{k[:6]}",
                    ),
                )
                for k in up.api_keys
            ]
            self._slots.append(UpstreamSlot(upstream=up, keys=keys))

    # ---- selection -----------------------------------------------------
    def _select_key(self, slot: UpstreamSlot, model: str = "") -> Optional[KeySlot]:
        healthy = [k for k in slot.healthy_keys()
                   if not slot.upstream.models or model in slot.upstream.models
                   or "*" in slot.upstream.models]
        if not healthy:
            healthy = slot.healthy_keys()
        if not healthy:
            return None
        rot = slot.upstream.rotation
        with slot._lock:
            if rot == "round_robin":
                k = healthy[slot.rr_index % len(healthy)]
                slot.rr_index += 1
                return k
            if rot == "random":
                return random.choice(healthy)
            if rot == "least_latency":
                return min(healthy, key=lambda x: (x.avg_latency_ms, x.use_count))
            if rot == "weighted":
                pool = []
                for k in healthy:
                    repeat = max(1, int(slot.upstream.weight * 10))
                    pool.extend([k] * repeat)
                return random.choice(pool)
        return healthy[0]

    def candidates(self, model: str = "", exclude: Optional[set] = None) -> List[tuple]:
        """Return ordered list of (UpstreamSlot, KeySlot) candidates.

        Order is rotated by a global cursor so that round-robin spreads calls
        across every healthy key in the entire pool, not just within one
        upstream. The rotation keeps configuration order stable (no shuffle),
        which makes weighted/least-latency strategies deterministic.
        """
        exclude = exclude or set()
        result: List[tuple] = []
        with self._lock:
            slots = list(self._slots)
            cursor = self._rr_cursor
            self._rr_cursor += 1
        # Rotate the upstream list by cursor for fair distribution.
        if slots:
            offset = cursor % len(slots)
            slots = slots[offset:] + slots[:offset]
        for slot in slots:
            key = self._select_key(slot, model)
            if key and id(key) not in exclude:
                result.append((slot, key))
        return result

    def first(self, model: str = "") -> Optional[tuple]:
        c = self.candidates(model)
        return c[0] if c else None

    # ---- feedback ------------------------------------------------------
    @staticmethod
    def key_hint(key: str) -> str:
        return f"{key[:6]}***{key[-4:]}" if len(key) > 10 else "sk-***"

    def report_success(self, slot: UpstreamSlot, key: KeySlot, latency_ms: float) -> None:
        key.mark_used()
        key.mark_success(latency_ms)
        try:
            key.breaker.call(lambda: True)
        except Exception:
            pass

    def report_failure(
        self,
        slot: UpstreamSlot,
        key: KeySlot,
        status: int = 0,
        cooldown: Optional[float] = None,
    ) -> None:
        key.mark_used()
        key.mark_failure()
        # Feed the breaker (call always raises to register failure)
        try:
            def _fail():
                raise RuntimeError("upstream failure")
            key.breaker.call(_fail)
        except Exception:
            pass
        if status in (401, 403) and cooldown is None:
            cooldown = self.auth_cooldown
        if cooldown:
            key.cooldown(cooldown)

    # ---- observability -------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            slots = [s.snapshot() for s in self._slots]
        healthy = sum(s["healthy_keys"] for s in slots)
        total = sum(s["key_count"] for s in slots)
        return {
            "upstreams": slots,
            "healthy_keys": healthy,
            "total_keys": total,
            # True only when every configured key is currently usable.
            "all_healthy": total > 0 and healthy == total,
            # True when nothing can serve traffic (drives /healthz 503).
            "exhausted": total == 0 or healthy == 0,
        }
