"""Tests for the health-probe / doctor subsystem."""

import json
import threading
import time

import pytest

from nexus.config import Config, Upstream
from nexus.doctor import (
    OK, FAIL, WARN, UNKNOWN,
    DoctorReport, ProbeResult, format_report, probe_key, run_doctor,
)
from nexus.httpclient import HttpClient


class _FakeResponse:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload
        self.body = json.dumps(payload).encode() if payload is not None else b""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeHttp:
    """Records the last URL and returns a canned response."""

    def __init__(self, response):
        self.response = response
        self.last_url = None
        self.last_headers = None

    def request(self, method, url, headers, body=None, timeout=None, stream=False):
        self.last_url = url
        self.last_headers = headers
        return self.response


def _up(protocol="openai", base="https://api.example.com/v1"):
    return Upstream("test", base, ["sk-abcdef123456"], protocol=protocol)


def test_probe_ok_with_models():
    fake = _FakeHttp(_FakeResponse(200, {"data": [
        {"id": "gpt-4o"}, {"id": "gpt-4o-mini"}, {"id": "o3"},
    ]}))
    r = probe_key(fake, _up(), "sk-abcdef123456")
    assert r.status == OK
    assert r.model_count == 3
    assert r.models_sample == ["gpt-4o", "gpt-4o-mini", "o3"]
    assert fake.last_url == "https://api.example.com/v1/models"
    assert fake.last_headers["Authorization"] == "Bearer sk-abcdef123456"


def test_probe_anthropic_uses_x_api_key():
    fake = _FakeHttp(_FakeResponse(200, {"data": [{"id": "claude-x"}]}))
    r = probe_key(fake, _up("anthropic", "https://api.anthropic.com"), "sk-ant-xyz123456")
    assert r.status == OK
    assert fake.last_url == "https://api.anthropic.com/v1/models"
    assert fake.last_headers["x-api-key"] == "sk-ant-xyz123456"
    assert fake.last_headers["anthropic-version"]


def test_probe_auth_failure_is_fail():
    fake = _FakeHttp(_FakeResponse(401, {"error": "bad key"}))
    r = probe_key(fake, _up(), "sk-dead00000000")
    assert r.status == FAIL
    assert "401" in r.detail


def test_probe_404_is_unknown_not_fail():
    """A provider without a models endpoint must not look like a dead key."""
    fake = _FakeHttp(_FakeResponse(404, None))
    r = probe_key(fake, _up(), "sk-abcdef123456")
    assert r.status == UNKNOWN


def test_probe_429_is_warn():
    fake = _FakeHttp(_FakeResponse(429, None))
    r = probe_key(fake, _up(), "sk-abcdef123456")
    assert r.status == WARN


def test_probe_500_is_warn():
    fake = _FakeHttp(_FakeResponse(503, None))
    r = probe_key(fake, _up(), "sk-abcdef123456")
    assert r.status == WARN


def test_base_url_without_v1_gets_v1_models():
    fake = _FakeHttp(_FakeResponse(200, {"data": []}))
    probe_key(fake, _up("anthropic", "https://api.anthropic.com"), "sk-ant-abcdef12")
    assert fake.last_url == "https://api.anthropic.com/v1/models"


def test_report_worst_severity():
    rep = DoctorReport()
    rep.results = [
        ProbeResult("a", "k1", status=OK),
        ProbeResult("a", "k2", status=UNKNOWN),
    ]
    assert rep.worst == OK
    rep.results.append(ProbeResult("a", "k3", status=WARN))
    assert rep.worst == WARN
    rep.results.append(ProbeResult("a", "k4", status=FAIL))
    assert rep.worst == FAIL


def test_report_counts_and_dict():
    rep = DoctorReport(elapsed_s=1.5)
    rep.results = [
        ProbeResult("u", "k1", status=OK, model_count=3),
        ProbeResult("u", "k2", status=FAIL),
    ]
    d = rep.to_dict()
    assert d["status"] == FAIL
    assert d["summary"] == {"ok": 1, "warn": 0, "fail": 1, "unknown": 0, "total": 2}


def test_format_report_plain_has_no_ansi():
    rep = DoctorReport(elapsed_s=0.1)
    rep.results = [ProbeResult("up", "sk-abc***456", status=OK, detail="3 个模型可用")]
    out = format_report(rep, color=False)
    assert "\033[" not in out
    assert "up" in out
    assert "结果" in out


def test_disabled_upstream_is_skipped():
    cfg = Config(upstreams=[
        Upstream("off", "https://x/v1", ["sk-1"], enabled=False),
    ])
    rep = run_doctor(cfg)
    assert rep.results[0].status == UNKNOWN
    assert "禁用" in rep.results[0].detail


def test_run_doctor_against_live_server():
    """End-to-end: doctor against the in-repo mock upstream."""
    import sys
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tests.mock_upstream import start

    port = 18511
    start(port)
    time.sleep(0.2)
    cfg = Config(upstreams=[
        Upstream("mock", f"http://127.0.0.1:{port}/v1",
                 ["sk-GOOD111111", "sk-GOOD222222"]),
    ])
    rep = run_doctor(cfg, timeout=8.0)
    assert len(rep.results) == 2
    assert all(r.status == OK for r in rep.results)
    assert rep.results[0].model_count == 2
    assert rep.worst == OK


# ---------------------------------------------------------------------------
# Chat probe: the only check that catches an exhausted-balance key whose
# /models endpoint still answers 200 (standard relay failure mode).
# ---------------------------------------------------------------------------
def test_chat_probe_ok():
    from nexus.doctor import probe_chat
    fake = _FakeHttp(_FakeResponse(200, {
        "content": [{"type": "text", "text": "pong"}],
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }))
    up = Upstream("t", "https://api.anthropic.com", ["sk-ant-abcdef123"], protocol="anthropic")
    r = probe_chat(fake, up, "sk-ant-abcdef123", model="claude-x")
    assert r.status == OK
    assert "真实对话成功" in r.detail
    assert fake.last_url == "https://api.anthropic.com/v1/messages"


def test_chat_probe_detects_403_that_models_endpoint_hides():
    """Models listing says 200, real completion says 403 -> must be FAIL."""
    from nexus.doctor import probe_chat

    class Mixed(_FakeHttp):
        def request(self, method, url, headers, body=None, timeout=None, stream=False):
            self.last_url = url
            if url.endswith("/messages"):
                return _FakeResponse(403, {"error": {"message": "no permission"}})
            return _FakeResponse(200, {"data": [{"id": "claude-x"}]})

    fake = Mixed(None)
    up = Upstream("t", "https://api.relay.com", ["sk-relay-123456"], protocol="anthropic")
    r = probe_chat(fake, up, "sk-relay-123456", model="claude-x")
    assert r.status == FAIL
    assert "403" in r.detail


def test_chat_probe_402_insufficient_balance():
    from nexus.doctor import probe_chat
    fake = _FakeHttp(_FakeResponse(402, None))
    up = Upstream("t", "https://r/v1", ["sk-x123456789"], protocol="openai")
    r = probe_chat(fake, up, "sk-x123456789", model="gpt-x")
    assert r.status == FAIL
    assert "余额不足" in r.detail


def test_chat_probe_200_with_embedded_error_is_fail():
    from nexus.doctor import probe_chat
    fake = _FakeHttp(_FakeResponse(200, {
        "error": {"message": "user quota is not enough"},
    }))
    up = Upstream("t", "https://r/v1", ["sk-x123456789"], protocol="openai")
    r = probe_chat(fake, up, "sk-x123456789", model="gpt-x")
    assert r.status == FAIL
    assert "quota" in r.detail or "错误" in r.detail


def test_chat_probe_quota_message_in_body_is_fail():
    from nexus.doctor import probe_chat
    fake = _FakeHttp(_FakeResponse(400, {
        "error": {"message": "insufficient balance for this request"},
    }))
    up = Upstream("t", "https://r/v1", ["sk-x123456789"], protocol="openai")
    r = probe_chat(fake, up, "sk-x123456789", model="gpt-x")
    assert r.status == FAIL
