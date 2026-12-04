"""Core gateway: request lifecycle, failover, retries, translation, streaming."""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .config import Config
from .httpclient import HttpClient, HttpResponse
from .metrics import Metrics, RequestRecord
from .pool import KeySlot, UpstreamPool, UpstreamSlot
from .protocol import (
    OPENAI_CHAT,
    ANTHROPIC_MESSAGES,
    anthropic_models_to_openai,
    anthropic_to_openai,
    anthropic_to_openai_response,
    detect_protocol,
    openai_models_to_anthropic,
    openai_to_anthropic,
    openai_to_anthropic_response,
)
from .ratelimit import RateLimiter
from .stream import (
    anthropic_stream_to_openai,
    openai_stream_to_anthropic,
    passthrough,
)


@dataclass
class GatewayResult:
    status: int
    headers: Dict[str, str]
    body: bytes = b""
    stream: Optional[Iterator[str]] = None
    meta: Optional[Dict[str, Any]] = None

    def is_stream(self) -> bool:
        return self.stream is not None


class Gateway:
    """Stateless request router; shares pool + metrics + rate limiter."""

    def __init__(self, config: Config) -> None:
        config.validate()
        self.config = config
        self.pool = UpstreamPool(config)
        self.metrics = Metrics()
        self.rate_limiter = RateLimiter(
            config.rate_limit.requests_per_minute, config.rate_limit.burst
        )
        self.http = HttpClient()

    # ---- header/body helpers ------------------------------------------
    def _auth_headers(self, key: KeySlot, protocol: str, extra: Dict[str, str]) -> Dict[str, str]:
        h = dict(extra)
        for k in list(h.keys()):
            if k.lower() in ("host", "content-length", "authorization",
                             "x-api-key", "connection", "transfer-encoding"):
                h.pop(k, None)
        if protocol == "anthropic":
            h["x-api-key"] = key.key
            h.setdefault("anthropic-version", "2023-06-01")
        else:
            h["Authorization"] = f"Bearer {key.key}"
        return h

    def _retry_after(self, resp: HttpResponse) -> Optional[float]:
        v = resp.headers.get("retry-after") or resp.headers.get("x-ratelimit-reset-after")
        if not v:
            return None
        try:
            return float(v)
        except ValueError:
            return None

    # ---- main entry ----------------------------------------------------
    def handle(
        self,
        method: str,
        path: str,
        headers: Dict[str, str],
        body: bytes,
    ) -> GatewayResult:
        start = time.time()
        try:
            parsed_body = json.loads(body) if body else None
        except (ValueError, TypeError):
            parsed_body = None
        proto_in = detect_protocol(path, headers, parsed_body)
        is_models = path.rstrip("/").endswith("/v1/models")

        # --- rate limit ---
        if not self.rate_limiter.allow():
            retry = self.rate_limiter.retry_after()
            return self._empty_result(
                429,
                {"Retry-After": str(retry), "Content-Type": "application/json"},
                json.dumps({"error": {"type": "rate_limit_error",
                                      "message": "gateway rate limit exceeded",
                                      "retry_after": retry}}).encode(),
            )

        # --- gateway key auth ---
        if self.config.gateway_key:
            supplied = (
                headers.get("Authorization", "").removeprefix("Bearer ")
                or headers.get("x-api-key", "")
            )
            if supplied != self.config.gateway_key:
                return self._empty_result(
                    401, {"Content-Type": "application/json"},
                    json.dumps({"error": {"message": "invalid gateway key"}}).encode(),
                )

        try:
            payload = json.loads(body) if body else {}
        except (ValueError, TypeError):
            return self._empty_result(
                400, {"Content-Type": "application/json"},
                json.dumps({"error": {"message": "invalid JSON body"}}).encode(),
            )

        model = payload.get("model", "")
        stream = bool(payload.get("stream"))
        result = self._dispatch(
            method, path, headers, payload, body, proto_in, model, stream, is_models
        )

        # --- record metrics (stream metrics recorded on first chunk via wrapper) ---
        if not result.is_stream():
            self._record(
                method, path, proto_in, model, result.meta, result.status,
                (time.time() - start) * 1000,
            )
        return result

    def _dispatch(
        self,
        method: str,
        path: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        raw_body: bytes,
        proto_in: str,
        model: str,
        stream: bool,
        is_models: bool,
    ) -> GatewayResult:
        cfg = self.config
        retry = cfg.retry
        tried: set = set()
        last_status = 502
        last_body = b'{"error":{"message":"no healthy upstream"}}'
        last_headers: Dict[str, str] = {"Content-Type": "application/json"}

        for attempt in range(retry.max_attempts):
            candidates = self.pool.candidates(model, exclude=tried)
            if not candidates:
                break

            for slot, key in candidates:
                tried.add(id(key))
                proto_up = slot.upstream.protocol

                # translate request body
                if is_models:
                    upstream_body = b""
                else:
                    if proto_in == proto_up or not cfg.translation:
                        upstream_body = raw_body
                    elif proto_in == "openai":
                        upstream_body = json.dumps(
                            openai_to_anthropic(payload), ensure_ascii=False
                        ).encode()
                    else:
                        upstream_body = json.dumps(
                            anthropic_to_openai(payload), ensure_ascii=False
                        ).encode()

                # Rewrite the request path to match the upstream's protocol.
                # An Anthropic client hitting /v1/messages must be forwarded to
                # /v1/chat/completions when the upstream speaks OpenAI, and vice
                # versa. base_url may or may not already include a /v1 segment:
                # OpenAI bases usually end in /v1, Anthropic bases do not.
                base = slot.upstream.base_url.rstrip("/")
                if is_models:
                    fwd_path = "/models" if base.endswith("/v1") else "/v1/models"
                elif proto_up == "openai":
                    fwd_path = "/chat/completions" if base.endswith("/v1") else "/v1/chat/completions"
                else:
                    fwd_path = "/messages" if base.endswith("/v1") else "/v1/messages"

                url = base + fwd_path
                fwd_headers = self._auth_headers(key, proto_up, {
                    k: v for k, v in headers.items()
                    if k.lower() in ("content-type", "accept", "anthropic-version",
                                     "user-agent", "x-stainless-retry-count")
                })
                if stream:
                    fwd_headers["Accept"] = "text/event-stream"

                t0 = time.time()
                try:
                    # Use breaker on the key
                    def _do_request() -> HttpResponse:
                        return self.http.request(
                            method, url, fwd_headers,
                            body=upstream_body if upstream_body else None,
                            timeout=slot.upstream.timeout, stream=stream,
                        )

                    try:
                        resp = key.breaker.call(_do_request)
                    except Exception:
                        # breaker open or transport error
                        raise

                    latency = (time.time() - t0) * 1000
                except Exception as e:
                    self.pool.report_failure(slot, key, status=0)
                    last_body = json.dumps(
                        {"error": {"message": f"upstream error: {e}"}}
                    ).encode()
                    continue

                # success path
                if 200 <= resp.status < 300:
                    self.pool.report_success(slot, key, latency)
                    meta = {
                        "upstream": slot.name, "key_hint": key.hint,
                        "protocol_in": proto_in, "protocol_up": proto_up,
                        "model": model, "translated": proto_in != proto_up,
                    }
                    if stream:
                        sse_lines = self._stream_lines(resp, proto_up, proto_in, model)
                        sse_lines = self._wrap_stream_metrics(
                            sse_lines, method, path, proto_in, model, meta,
                            slot=slot, key=key,
                        )
                        return GatewayResult(
                            status=200,
                            headers={"Content-Type": "text/event-stream",
                                     "Cache-Control": "no-cache",
                                     "X-Nexus-Upstream": slot.name},
                            stream=sse_lines, meta=meta,
                        )

                    # non-stream response translation
                    try:
                        data = resp.json()
                    except (ValueError, TypeError):
                        data = {}
                    if is_models:
                        if proto_in == "anthropic" and proto_up == "openai":
                            data = openai_models_to_anthropic(data)
                        elif proto_in == "openai" and proto_up == "anthropic":
                            data = anthropic_models_to_openai(data)
                    elif proto_in == "anthropic" and proto_up == "openai":
                        data = openai_to_anthropic_response(data, model)
                    elif proto_in == "openai" and proto_up == "anthropic":
                        data = anthropic_to_openai_response(data, model)
                    out = json.dumps(data, ensure_ascii=False).encode()
                    return GatewayResult(
                        status=resp.status,
                        headers={"Content-Type": "application/json",
                                 "X-Nexus-Upstream": slot.name},
                        body=out, meta=meta,
                    )

                # error response from upstream
                last_status = resp.status
                last_body = resp.body
                last_headers = dict(resp.headers)
                if resp.status in retry.auth_statuses:
                    self.pool.report_failure(slot, key, status=resp.status)
                    continue  # rotate to next key immediately
                if resp.status in retry.retry_statuses:
                    self.pool.report_failure(slot, key, status=resp.status)
                    ra = self._retry_after(resp)
                    if ra and attempt + 1 < retry.max_attempts:
                        time.sleep(min(ra, 2.0))
                    continue
                # non-retryable client error -> pass through
                return GatewayResult(status=resp.status, headers=last_headers, body=resp.body)

            # backoff between full sweeps
            if attempt + 1 < retry.max_attempts:
                wait = min(
                    retry.initial_backoff * (retry.backoff_multiplier ** attempt),
                    retry.max_backoff,
                )
                if retry.jitter:
                    wait *= 0.5 + random.random() * 0.5
                time.sleep(wait)

        return GatewayResult(status=last_status, headers=last_headers, body=last_body)

    # ---- streaming -----------------------------------------------------
    def _stream_lines(
        self, resp: HttpResponse, proto_up: str, proto_out: str, model: str
    ) -> Iterator[str]:
        if not resp.stream:
            return
        raw = (chunk.decode("utf-8", errors="replace") for chunk in resp.stream)
        if proto_up == proto_out or not self.config.translation:
            yield from passthrough(raw)
        elif proto_up == "anthropic" and proto_out == "openai":
            yield from anthropic_stream_to_openai(raw, model)
        else:
            yield from openai_stream_to_anthropic(raw, model)

    def _wrap_stream_metrics(
        self, gen: Iterator[str], method: str, path: str, proto: str,
        model: str, meta: Dict[str, Any],
        slot: Optional[UpstreamSlot] = None, key: Optional[KeySlot] = None,
    ) -> Iterator[str]:
        """Record metrics on first chunk and convert mid-stream failures into a
        clean stream termination + breaker feedback, never a raw exception."""
        recorded = False
        failed = False
        try:
            for chunk in gen:
                if not recorded:
                    recorded = True
                    self._record(method, path, proto, model, meta, 200, 0.0)
                yield chunk
        except (BrokenPipeError, ConnectionResetError):
            # Client went away: not an upstream fault, don't penalize the key.
            raise
        except Exception as e:
            failed = True
            # Upstream broke mid-stream: fail the key so the pool rotates.
            if slot is not None and key is not None:
                self.pool.report_failure(slot, key, status=0)
            if not recorded:
                # Never emitted anything: record the failure once.
                self._record(method, path, proto, model, meta, 502, 0.0)
            # NOTE: if we already recorded the 200 on first chunk we do NOT
            # record a second row — a single request must produce a single
            # metric entry. The interruption is surfaced via the error frame.
            if proto == "anthropic":
                payload = json.dumps({"type": "error", "error": {
                    "type": "api_error",
                    "message": f"upstream stream interrupted: {e}"}})
                yield f"event: error\ndata: {payload}\n\n"
            else:
                payload = json.dumps({"error": {
                    "type": "upstream_error",
                    "message": f"upstream stream interrupted: {e}"}})
                yield f"data: {payload}\n\n"
                yield "data: [DONE]\n\n"

    # ---- helpers -------------------------------------------------------
    def _record(
        self, method: str, path: str, proto: str, model: str,
        meta: Optional[Dict[str, Any]], status: int, latency_ms: float,
    ) -> None:
        meta = meta or {}
        rec = RequestRecord(
            ts=time.time(), method=method, path=path,
            protocol=proto, model=model,
            upstream=meta.get("upstream", "-"),
            key_hint=meta.get("key_hint", "-"),
            status=status, latency_ms=round(latency_ms, 2),
        )
        self.metrics.record(rec)

    @staticmethod
    def _empty_result(status: int, headers: Dict[str, str], body: bytes) -> GatewayResult:
        return GatewayResult(status=status, headers=headers, body=body)

    # ---- observability -------------------------------------------------
    def status(self) -> dict:
        return {
            "version": "1.0.0",
            "metrics": self.metrics.snapshot(),
            "pool": self.pool.snapshot(),
            "rate_limit": self.rate_limiter.snapshot(),
            "config": {
                "translation": self.config.translation,
                "retry_attempts": self.config.retry.max_attempts,
                "breaker_failure_threshold": self.config.breaker.failure_threshold,
            },
        }
