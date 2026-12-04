"""Lightweight, thread-safe metrics for the gateway.

All data stays in memory with bounded history so long-running servers don't leak.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Optional


@dataclass
class RequestRecord:
    ts: float
    method: str
    path: str
    protocol: str
    model: str
    upstream: str
    key_hint: str
    status: int
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    cached: bool = False
    error: str = ""


class Metrics:
    def __init__(self, history_size: int = 2000) -> None:
        self._lock = threading.RLock()
        self._history: Deque[RequestRecord] = deque(maxlen=history_size)
        self._counters: Dict[str, int] = {}
        self._latencies: Deque[float] = deque(maxlen=history_size)
        self._started = time.time()

    def record(self, rec: RequestRecord) -> None:
        with self._lock:
            self._history.append(rec)
            self._latencies.append(rec.latency_ms)
            c = self._counters
            c["requests_total"] = c.get("requests_total", 0) + 1
            c[f"status_{rec.status}"] = c.get(f"status_{rec.status}", 0) + 1
            c[f"upstream_{rec.upstream}"] = c.get(f"upstream_{rec.upstream}", 0) + 1
            c[f"model_{rec.model}"] = c.get(f"model_{rec.model}", 0) + 1
            c[f"protocol_{rec.protocol}"] = c.get(f"protocol_{rec.protocol}", 0) + 1
            if rec.status >= 400:
                c["errors_total"] = c.get("errors_total", 0) + 1
            c["input_tokens"] = c.get("input_tokens", 0) + rec.input_tokens
            c["output_tokens"] = c.get("output_tokens", 0) + rec.output_tokens

    def _percentile(self, p: float) -> float:
        if not self._latencies:
            return 0.0
        s = sorted(self._latencies)
        # Nearest-rank method: rank = ceil(p/100 * N), clamped to [1, N].
        import math
        rank = max(1, min(len(s), math.ceil(p / 100.0 * len(s))))
        return round(s[rank - 1], 2)

    def snapshot(self, recent: int = 50) -> dict:
        with self._lock:
            total = self._counters.get("requests_total", 0)
            errors = self._counters.get("errors_total", 0)
            recent_recs = list(self._history)[-recent:]
            return {
                "uptime_seconds": round(time.time() - self._started, 1),
                "requests_total": total,
                "errors_total": errors,
                "error_rate": round(errors / total, 4) if total else 0.0,
                "input_tokens": self._counters.get("input_tokens", 0),
                "output_tokens": self._counters.get("output_tokens", 0),
                "latency_ms": {
                    "p50": self._percentile(50),
                    "p95": self._percentile(95),
                    "p99": self._percentile(99),
                },
                "by_upstream": {
                    k[len("upstream_"):]: v
                    for k, v in self._counters.items()
                    if k.startswith("upstream_")
                },
                "by_model": {
                    k[len("model_"):]: v
                    for k, v in self._counters.items()
                    if k.startswith("model_")
                },
                "by_protocol": {
                    k[len("protocol_"):]: v
                    for k, v in self._counters.items()
                    if k.startswith("protocol_")
                },
                "by_status": {
                    k[len("status_"):]: v
                    for k, v in self._counters.items()
                    if k.startswith("status_")
                },
                "recent": [r.__dict__ for r in reversed(recent_recs)],
            }
