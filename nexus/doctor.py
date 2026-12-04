"""Upstream and API-key health probing.

`nexus doctor` uses this to answer, for every configured upstream/key:
  - is the endpoint reachable?
  - does the key authenticate?
  - are the models we expect actually available?
  - is there a quota/billing signal we can read?

Everything is best-effort: a probe that cannot be answered is reported as
UNKNOWN rather than FAILED, so a provider that lacks an endpoint never looks
like a dead key.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .config import Config, Upstream
from .httpclient import HttpClient, HttpError


OK = "ok"
FAIL = "fail"
WARN = "warn"
UNKNOWN = "unknown"

_SYMBOL = {OK: "\u2713", FAIL: "\u2717", WARN: "!", UNKNOWN: "?"}


@dataclass
class ProbeResult:
    upstream: str
    key_hint: str
    status: str = UNKNOWN
    detail: str = ""
    latency_ms: float = 0.0
    model_count: int = 0
    models_sample: List[str] = field(default_factory=list)
    quota: Optional[str] = None

    @property
    def symbol(self) -> str:
        return _SYMBOL.get(self.status, "?")


@dataclass
class DoctorReport:
    results: List[ProbeResult] = field(default_factory=list)
    elapsed_s: float = 0.0

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)

    @property
    def worst(self) -> str:
        if self.count(FAIL):
            return FAIL
        if self.count(WARN):
            return WARN
        if self.count(UNKNOWN) == len(self.results) and self.results:
            return UNKNOWN
        return OK

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.worst,
            "elapsed_s": round(self.elapsed_s, 2),
            "summary": {
                "ok": self.count(OK),
                "warn": self.count(WARN),
                "fail": self.count(FAIL),
                "unknown": self.count(UNKNOWN),
                "total": len(self.results),
            },
            "results": [r.__dict__ for r in self.results],
        }


def _hint(key: str) -> str:
    return f"{key[:6]}***{key[-4:]}" if len(key) > 10 else "sk-***"


def _auth_headers(key: str, protocol: str) -> Dict[str, str]:
    if protocol == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}
    return {"Authorization": f"Bearer {key}"}


def _models_url(base: str) -> str:
    base = base.rstrip("/")
    return f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"


def probe_key(
    http: HttpClient,
    upstream: Upstream,
    key: str,
    timeout: float = 15.0,
) -> ProbeResult:
    """Probe one API key against its upstream's model listing endpoint."""
    res = ProbeResult(upstream=upstream.name, key_hint=_hint(key))
    url = _models_url(upstream.base_url)
    t0 = time.time()
    try:
        resp = http.request("GET", url, _auth_headers(key, upstream.protocol),
                            timeout=timeout)
    except HttpError as e:
        res.latency_ms = round((time.time() - t0) * 1000, 1)
        res.status = FAIL
        res.detail = f"连接失败: {e}"
        return res

    res.latency_ms = round((time.time() - t0) * 1000, 1)

    if resp.status == 200:
        res.status = OK
        try:
            data = resp.json()
            ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
            res.model_count = len(ids)
            res.models_sample = ids[:5]
            res.detail = f"{len(ids)} 个模型可用"
        except (ValueError, TypeError):
            res.status = WARN
            res.detail = "返回非 JSON（可能不是标准模型端点）"
        return res

    if resp.status in (401, 403):
        res.status = FAIL
        res.detail = f"密钥无效或无权限 (HTTP {resp.status})"
    elif resp.status == 404:
        # Endpoint may not exist on this provider; that is not a key failure.
        res.status = UNKNOWN
        res.detail = "模型端点不存在（无法判定密钥状态）"
    elif resp.status == 429:
        res.status = WARN
        res.detail = "被限流 (HTTP 429)"
    elif resp.status >= 500:
        res.status = WARN
        res.detail = f"上游服务端错误 (HTTP {resp.status})"
    else:
        res.status = WARN
        res.detail = f"意外状态码 HTTP {resp.status}"
    return res


def probe_quota(
    http: HttpClient,
    upstream: Upstream,
    key: str,
    timeout: float = 12.0,
) -> Optional[str]:
    """Best-effort billing/quota read. Returns a human string or None."""
    base = upstream.base_url.rstrip("/")
    candidates = [
        f"{base}/dashboard/billing/subscription",
        f"{base}/v1/dashboard/billing/subscription",
    ]
    for url in candidates:
        try:
            resp = http.request("GET", url, _auth_headers(key, upstream.protocol),
                                timeout=timeout)
        except HttpError:
            continue
        if resp.status != 200:
            continue
        try:
            d = resp.json()
        except (ValueError, TypeError):
            continue
        hard = d.get("hard_limit_usd")
        soft = d.get("soft_limit_usd")
        if hard is None and soft is None:
            continue
        if hard is not None and isinstance(hard, (int, float)) and hard >= 1e6:
            return "占位无限额度（不可信）"
        return f"hard={hard} soft={soft}"
    return None


def probe_chat(
    http: HttpClient,
    upstream: Upstream,
    key: str,
    model: Optional[str] = None,
    timeout: float = 25.0,
) -> ProbeResult:
    """Probe with a real minimal completion.

    This is the only reliable health signal: a provider can serve /models from
    cache while the key has no quota (a very common relay behaviour). A real
    completion needs auth *and* balance, so it catches exhausted keys that a
    model listing happily reports as healthy.
    """
    res = ProbeResult(upstream=upstream.name, key_hint=_hint(key))
    res.detail = "chat probe"

    configured = list(upstream.models or [])
    candidate = model or (configured[0] if configured and "*" not in configured else None)
    if candidate is None:
        # Derive a model from the listing rather than guessing a vendor name.
        listing = probe_key(http, upstream, key, timeout=timeout)
        if listing.models_sample:
            candidate = listing.models_sample[0]
        else:
            res.status = UNKNOWN
            res.detail = "无法确定可用模型，跳过对话探测"
            return res

    base = upstream.base_url.rstrip("/")
    if upstream.protocol == "anthropic":
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        payload = {"model": candidate, "max_tokens": 8,
                   "messages": [{"role": "user", "content": "ping"}]}
        headers = _auth_headers(key, "anthropic")
    else:
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        payload = {"model": candidate, "max_tokens": 8,
                   "messages": [{"role": "user", "content": "ping"}]}
        headers = _auth_headers(key, "openai")
    headers["Content-Type"] = "application/json"

    t0 = time.time()
    try:
        resp = http.request("POST", url, headers,
                            body=json.dumps(payload).encode(), timeout=timeout)
    except HttpError as e:
        res.latency_ms = round((time.time() - t0) * 1000, 1)
        res.status = FAIL
        res.detail = f"对话请求失败: {e}"
        return res
    res.latency_ms = round((time.time() - t0) * 1000, 1)
    res.detail = f"model={candidate}"

    if resp.status == 200:
        res.status = OK
        try:
            d = resp.json()
        except (ValueError, TypeError):
            res.detail += " · 返回非 JSON"
            res.status = WARN
            return res
        # Some relays return 200 with an embedded error object.
        if isinstance(d, dict) and d.get("error"):
            err = d["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            res.status = FAIL
            res.detail += f" · 响应含错误: {str(msg)[:120]}"
            return res
        usage = d.get("usage") or {}
        tin = usage.get("input_tokens", usage.get("prompt_tokens", 0))
        tout = usage.get("output_tokens", usage.get("completion_tokens", 0))
        res.detail += f" · 真实对话成功 (in={tin} out={tout})"
        return res

    if resp.status in (401, 403):
        res.status = FAIL
        res.detail += f" · 密钥无效或无权限 (HTTP {resp.status})"
    elif resp.status == 402:
        res.status = FAIL
        res.detail += " · 余额不足 (HTTP 402)"
    elif resp.status == 429:
        res.status = WARN
        res.detail += " · 被限流 (HTTP 429)"
    elif resp.status == 404:
        res.status = UNKNOWN
        res.detail += " · 端点或模型不存在 (HTTP 404)"
    else:
        # Try to surface the provider's own quota message.
        note = ""
        try:
            d = resp.json()
            err = d.get("error") if isinstance(d, dict) else None
            if isinstance(err, dict):
                note = str(err.get("message", ""))[:120]
            elif err:
                note = str(err)[:120]
        except Exception:
            note = resp.text()[:120]
        quota_like = any(k in note.lower() for k in
                         ("quota", "insufficient", "balance", "expired", "欠费", "额度"))
        res.status = FAIL if quota_like else WARN
        res.detail += f" · HTTP {resp.status}" + (f" · {note}" if note else "")
    return res


def run_doctor(
    config: Config,
    check_quota: bool = False,
    timeout: float = 15.0,
    chat_probe: bool = False,
    model: Optional[str] = None,
) -> DoctorReport:
    """Probe every key of every enabled upstream.

    With ``chat_probe`` each key additionally performs one real minimal
    completion. That is the only check that catches a valid-looking key whose
    balance is exhausted (the usual relay failure mode).
    """
    http = HttpClient(timeout=timeout)
    report = DoctorReport()
    t0 = time.time()
    for up in config.upstreams:
        if not up.enabled:
            res = ProbeResult(upstream=up.name, key_hint="-")
            res.status = UNKNOWN
            res.detail = "上游已禁用，跳过"
            report.results.append(res)
            continue
        for key in up.api_keys:
            if chat_probe:
                r = probe_chat(http, up, key, model=model, timeout=timeout)
            else:
                r = probe_key(http, up, key, timeout=timeout)
            if check_quota and r.status == OK:
                r.quota = probe_quota(http, up, key, timeout=timeout)
            report.results.append(r)
    report.elapsed_s = time.time() - t0
    return report


def format_report(report: DoctorReport, color: bool = True) -> str:
    """Render a doctor report for the terminal."""
    C = {
        "ok": "\033[32m", "fail": "\033[31m", "warn": "\033[33m",
        "unknown": "\033[90m", "reset": "\033[0m", "bold": "\033[1m",
        "dim": "\033[2m",
    }

    def c(s: str, kind: str) -> str:
        if not color:
            return s
        return f"{C.get(kind, '')}{s}{C['reset']}"

    lines: List[str] = []
    lines.append(c("LLM Nexus 健康检查", "bold"))
    lines.append("=" * 62)
    for r in report.results:
        head = f"  {r.symbol} {r.upstream:20s} {r.key_hint:22s}"
        if r.status == OK:
            lines.append(c(head, "ok") + f" {r.latency_ms:6.0f}ms  {r.detail}")
        elif r.status == FAIL:
            lines.append(c(head, "fail") + f" {r.latency_ms:6.0f}ms  {r.detail}")
        elif r.status == WARN:
            lines.append(c(head, "warn") + f" {r.latency_ms:6.0f}ms  {r.detail}")
        else:
            lines.append(c(head, "unknown") + f" {r.latency_ms:6.0f}ms  {r.detail}")
        if r.models_sample:
            sample = ", ".join(r.models_sample)
            if r.model_count > len(r.models_sample):
                sample += f" … (+{r.model_count - len(r.models_sample)})"
            lines.append(c(f"      models: {sample}", "dim"))
        if r.quota:
            lines.append(c(f"      quota:  {r.quota}", "dim"))

    lines.append("=" * 62)
    s = report.summary if hasattr(report, "summary") else None
    summary = f"ok {report.count(OK)} · warn {report.count(WARN)} · " \
              f"fail {report.count(FAIL)} · unknown {report.count(UNKNOWN)}"
    worst = report.worst
    lines.append(c(f"结果: {worst.upper():8s} {summary}  用时 {report.elapsed_s:.2f}s",
                   "ok" if worst == OK else "fail" if worst == FAIL else "warn"))
    return "\n".join(lines)
