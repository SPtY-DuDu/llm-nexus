"""Tests for circuit breaker, pool rotation, and rate limiting."""

import time

import pytest

from nexus.breaker import CircuitBreaker, CircuitOpenError, BreakerState
from nexus.config import Config, Upstream
from nexus.pool import UpstreamPool
from nexus.ratelimit import RateLimiter


def test_breaker_opens_and_recovers():
    cb = CircuitBreaker(failure_threshold=2, success_threshold=2,
                        recovery_timeout=0.05, name="t")

    def ok():
        return 1

    def bad():
        raise RuntimeError("fail")

    assert cb.call(ok) == 1
    for _ in range(2):
        with pytest.raises(RuntimeError):
            cb.call(bad)
    assert cb.stats.snapshot()["state"] == BreakerState.OPEN.value

    with pytest.raises(CircuitOpenError):
        cb.call(ok)

    time.sleep(0.08)
    assert cb.call(ok) == 1
    assert cb.stats.snapshot()["state"] == BreakerState.HALF_OPEN.value
    assert cb.call(ok) == 1
    assert cb.stats.snapshot()["state"] == BreakerState.CLOSED.value


def test_breaker_reset():
    cb = CircuitBreaker(failure_threshold=1, name="t")
    with pytest.raises(RuntimeError):
        cb.call(lambda: (_ for _ in ()).throw(RuntimeError()))
    assert cb.stats.snapshot()["state"] == "open"
    cb.reset()
    assert cb.stats.snapshot()["state"] == "closed"


def build_pool():
    cfg = Config(upstreams=[
        Upstream("a", "https://a", ["sk-111111111111", "sk-222222222222"],
                 rotation="round_robin"),
        Upstream("b", "https://b", ["sk-333333333333"], protocol="anthropic"),
    ])
    return UpstreamPool(cfg)


def test_pool_round_robin():
    pool = build_pool()
    picked = [pool.first("gpt-4o")[1].hint for _ in range(4)]
    assert len(set(picked)) >= 2  # rotates across keys


def test_pool_auth_failure_cooldown():
    pool = build_pool()
    slots = pool._slots
    key = slots[0].keys[0]
    pool.report_failure(slots[0], key, status=403)
    assert key not in slots[0].healthy_keys()
    assert key.snapshot()["cooldown_remaining"] > 0


def test_pool_snapshot():
    pool = build_pool()
    snap = pool.snapshot()
    assert snap["total_keys"] == 3
    assert snap["healthy_keys"] == 3


def test_rate_limiter():
    rl = RateLimiter(rate_per_minute=60, burst=2)
    assert rl.allow() is True
    assert rl.allow() is True
    assert rl.allow() is False
    assert rl.retry_after() > 0


def test_rate_limiter_disabled():
    rl = RateLimiter(0, 0)
    assert all(rl.allow() for _ in range(100))
    assert rl.snapshot()["enabled"] is False
