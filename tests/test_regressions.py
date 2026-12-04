"""Regression tests for bugs found during the v1.0.1 code audit.

Each test pins a specific defect so it cannot silently return.
"""

import json
import time

import pytest

from nexus.config import Config, Upstream
from nexus.metrics import Metrics, RequestRecord
from nexus.pool import UpstreamPool


# ---------------------------------------------------------------------------
# Bug 1: pool.snapshot()["all_healthy"] was inverted (True only when the pool
# was completely dead). Health endpoints depend on this.
# ---------------------------------------------------------------------------
def test_all_healthy_true_when_every_key_usable():
    cfg = Config(upstreams=[Upstream("a", "https://a", ["sk-1", "sk-2"])])
    pool = UpstreamPool(cfg)
    snap = pool.snapshot()
    assert snap["healthy_keys"] == 2
    assert snap["total_keys"] == 2
    assert snap["all_healthy"] is True
    assert snap["exhausted"] is False


def test_all_healthy_false_when_a_key_is_down():
    cfg = Config(upstreams=[Upstream("a", "https://a", ["sk-1", "sk-2"])])
    pool = UpstreamPool(cfg)
    pool.report_failure(pool._slots[0], pool._slots[0].keys[0], status=403)
    snap = pool.snapshot()
    assert snap["all_healthy"] is False
    assert snap["exhausted"] is False


def test_exhausted_true_when_no_key_usable():
    cfg = Config(upstreams=[Upstream("a", "https://a", ["sk-1"])])
    pool = UpstreamPool(cfg)
    pool.report_failure(pool._slots[0], pool._slots[0].keys[0], status=403)
    snap = pool.snapshot()
    assert snap["healthy_keys"] == 0
    assert snap["all_healthy"] is False
    assert snap["exhausted"] is True


# ---------------------------------------------------------------------------
# Bug 2: percentile used int(p/100*N) which over-shoots; nearest-rank is correct.
# ---------------------------------------------------------------------------
def _fill(values):
    m = Metrics()
    for v in values:
        m.record(RequestRecord(
            ts=time.time(), method="POST", path="/x", protocol="openai",
            model="m", upstream="u", key_hint="k", status=200, latency_ms=v,
        ))
    return m


def test_percentile_uses_nearest_rank():
    m = _fill([10, 20, 30, 40])
    # nearest-rank: p50 -> rank 2 -> 20 ; p95 -> rank 4 -> 40
    assert m.snapshot()["latency_ms"]["p50"] == 20
    assert m.snapshot()["latency_ms"]["p95"] == 40
    assert m.snapshot()["latency_ms"]["p99"] == 40


def test_percentile_single_sample():
    m = _fill([42])
    assert m.snapshot()["latency_ms"]["p50"] == 42
    assert m.snapshot()["latency_ms"]["p99"] == 42


def test_percentile_empty():
    m = Metrics()
    assert m.snapshot()["latency_ms"]["p50"] == 0.0


# ---------------------------------------------------------------------------
# Bug 3: mid-stream upstream failures escaped as raw exceptions and were never
# reported to the pool or metrics.
# ---------------------------------------------------------------------------
def test_stream_failure_is_contained_and_reported():
    from nexus.gateway import Gateway

    cfg = Config(upstreams=[Upstream("m", "http://127.0.0.1:1/v1", ["sk-x"],
                                     models=["*"])])
    gw = Gateway(cfg)

    def broken():
        yield "data: {\"delta\":1}\n\n"
        raise ConnectionError("boom")

    out = list(gw._wrap_stream_metrics(
        broken(), "POST", "/v1/chat/completions", "openai", "m",
        {"upstream": "m", "key_hint": "k"},
    ))
    # Stream must terminate cleanly with an explicit error frame, not raise.
    assert any("[DONE]" in c for c in out)
    assert any("upstream stream interrupted" in c for c in out)
    # And the failure must be counted.
    assert gw.metrics.snapshot()["requests_total"] == 1


def test_stream_failure_emits_anthropic_error_event():
    from nexus.gateway import Gateway

    cfg = Config(upstreams=[Upstream("m", "http://127.0.0.1:1/v1", ["sk-x"])])
    gw = Gateway(cfg)

    def broken():
        raise ConnectionError("boom")
        yield  # pragma: no cover

    out = list(gw._wrap_stream_metrics(
        broken(), "POST", "/v1/messages", "anthropic", "m",
        {"upstream": "m", "key_hint": "k"},
    ))
    assert any(c.startswith("event: error") for c in out)


# ---------------------------------------------------------------------------
# Bug 4: health endpoint returned 200 as long as any key existed, ignoring
# the "exhausted" distinction, and exposed an unstable schema.
# ---------------------------------------------------------------------------
def test_healthz_reports_all_healthy_field():
    import threading
    import urllib.request
    from nexus.server import serve

    cfg = Config(listen_host="127.0.0.1", listen_port=18455,
                 upstreams=[Upstream("m", "http://127.0.0.1:1/v1", ["sk-x"])])
    t = threading.Thread(target=serve, args=(cfg,), daemon=True)
    t.start()
    time.sleep(0.4)
    try:
        with urllib.request.urlopen("http://127.0.0.1:18455/healthz", timeout=5) as r:
            body = json.loads(r.read())
            assert r.status == 200
        assert body["status"] == "ok"
        assert body["all_healthy"] is True
        assert body["total_keys"] == 1
    finally:
        pass
