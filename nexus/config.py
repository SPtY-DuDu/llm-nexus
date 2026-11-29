"""Configuration model for LLM Nexus.

All configuration is plain JSON / environment variables — no YAML parser needed.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


@dataclass
class Upstream:
    """A single upstream provider (a base URL with one or more API keys)."""

    name: str
    base_url: str
    api_keys: List[str] = field(default_factory=list)
    protocol: str = "openai"          # "openai" | "anthropic"
    weight: float = 1.0               # relative weight for weighted selection
    models: List[str] = field(default_factory=list)  # advertised model allowlist
    timeout: float = 120.0            # per-request timeout in seconds
    enabled: bool = True

    # Rotation policy: round_robin | least_latency | weighted | random
    rotation: str = "round_robin"

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if self.protocol not in ("openai", "anthropic"):
            raise ValueError(f"unknown protocol: {self.protocol}")
        if self.rotation not in ("round_robin", "least_latency", "weighted", "random"):
            raise ValueError(f"unknown rotation: {self.rotation}")


@dataclass
class BreakerConfig:
    """Circuit breaker tuning."""

    failure_threshold: int = 5        # consecutive failures before opening
    success_threshold: int = 2        # consecutive successes to close from half-open
    recovery_timeout: float = 30.0    # seconds before half-open probe
    half_open_max_calls: int = 1      # max concurrent probes in half-open

    def __post_init__(self) -> None:
        if self.failure_threshold < 1 or self.success_threshold < 1:
            raise ValueError("thresholds must be >= 1")


@dataclass
class RetryConfig:
    max_attempts: int = 3
    initial_backoff: float = 0.5     # seconds
    max_backoff: float = 8.0
    backoff_multiplier: float = 2.0
    jitter: bool = True
    # Status codes that trigger a retry on a different key/upstream
    retry_statuses: List[int] = field(
        default_factory=lambda: [408, 409, 425, 429, 500, 502, 503, 504]
    )
    # Status codes that mark a key as permanently invalid (rotate immediately)
    auth_statuses: List[int] = field(default_factory=lambda: [401, 403])


@dataclass
class RateLimitConfig:
    requests_per_minute: int = 0      # 0 = unlimited
    burst: int = 0                    # 0 = same as requests_per_minute

    def __post_init__(self) -> None:
        if self.burst == 0:
            self.burst = self.requests_per_minute


@dataclass
class DashboardConfig:
    enabled: bool = True
    path: str = "/dashboard"


@dataclass
class Config:
    upstreams: List[Upstream] = field(default_factory=list)
    listen_host: str = "127.0.0.1"
    listen_port: int = 8080
    breaker: BreakerConfig = field(default_factory=BreakerConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    max_request_bytes: int = 32 * 1024 * 1024
    log_level: str = "INFO"
    # API key required to call the gateway itself (empty = public)
    gateway_key: str = ""
    # Allow cross-protocol translation (OpenAI in -> Anthropic upstream, etc.)
    translation: bool = True

    # ---- serialization -------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Config":
        data = dict(data or {})
        ups = [Upstream(**u) for u in data.pop("upstreams", [])]
        breaker = BreakerConfig(**data.pop("breaker", {}))
        retry = RetryConfig(**data.pop("retry", {}))
        rate_limit = RateLimitConfig(**data.pop("rate_limit", {}))
        dashboard = DashboardConfig(**data.pop("dashboard", {}))
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        extra = {k: v for k, v in data.items() if k in known}
        return cls(
            upstreams=ups,
            breaker=breaker,
            retry=retry,
            rate_limit=rate_limit,
            dashboard=dashboard,
            **extra,
        )

    @classmethod
    def from_file(cls, path: str) -> "Config":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))

    @classmethod
    def from_env(cls) -> "Config":
        """Build a config entirely from environment variables.

        NEXUS_UPSTREAMS is a JSON array. Then:
          NEXUS_LISTEN_HOST, NEXUS_LISTEN_PORT, NEXUS_GATEWAY_KEY,
          NEXUS_BREAKER_FAILURE_THRESHOLD, NEXUS_RATE_LIMIT_RPM, ...
        """
        raw = os.environ.get("NEXUS_UPSTREAMS", "[]")
        data: Dict[str, Any] = {"upstreams": json.loads(raw)}
        mapping = {
            "NEXUS_LISTEN_HOST": "listen_host",
            "NEXUS_LISTEN_PORT": "listen_port",
            "NEXUS_GATEWAY_KEY": "gateway_key",
            "NEXUS_LOG_LEVEL": "log_level",
        }
        for env, field_name in mapping.items():
            if env in os.environ:
                data[field_name] = os.environ[env]
        if "NEXUS_LISTEN_PORT" in os.environ:
            data["listen_port"] = int(data["listen_port"])
        if "NEXUS_RATE_LIMIT_RPM" in os.environ:
            data["rate_limit"] = {
                "requests_per_minute": int(os.environ["NEXUS_RATE_LIMIT_RPM"])
            }
        if "NEXUS_BREAKER_FAILURE_THRESHOLD" in os.environ:
            data["breaker"] = {
                "failure_threshold": int(os.environ["NEXUS_BREAKER_FAILURE_THRESHOLD"])
            }
        return cls.from_dict(data)

    def validate(self) -> None:
        if not self.upstreams:
            raise ValueError("at least one upstream is required")
        names = [u.name for u in self.upstreams]
        if len(names) != len(set(names)):
            raise ValueError("upstream names must be unique")
        for u in self.upstreams:
            if not u.base_url.startswith(("http://", "https://")):
                raise ValueError(f"upstream {u.name}: base_url must be http(s)")
            if not u.api_keys:
                raise ValueError(f"upstream {u.name}: at least one api key is required")
        if not 1 <= self.listen_port <= 65535:
            raise ValueError("listen_port out of range")
