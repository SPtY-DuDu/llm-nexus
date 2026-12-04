# ⚡ LLM Nexus

> The universal LLM gateway. One endpoint for every model. Zero dependencies.

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Tests](https://github.com/SPtY-DuDu/llm-nexus/actions/workflows/test.yml/badge.svg)](https://github.com/SPtY-DuDu/llm-nexus/actions/workflows/test.yml)

English · [简体中文](README_CN.md) · [📱 手机应用](MOBILE.md)

LLM Nexus is a single, self-contained gateway that sits between your apps and
every LLM provider. Point your OpenAI or Anthropic client at it, and it handles
the rest — key rotation, failover, protocol translation, rate limiting, and live
observability. It runs on the Python standard library alone: **no pip installs
required**.

---

## Why LLM Nexus?

If you've ever:

- burned through an API key mid-task and had to manually swap it,
- juggled OpenAI-compatible and Anthropic-native endpoints across different apps,
- wondered which model/key is actually being used and how much latency it adds,
- wanted one rate limit and one place to watch all your LLM traffic,

…this is for you.

### Features

| Feature | What it does |
|---|---|
| 🔄 **Multi-key rotation** | round-robin, least-latency, weighted, or random across all keys in the pool |
| 🛡️ **Circuit breakers** | per-key breakers isolate dead keys; half-open probes test recovery |
| 🔁 **Automatic failover** | 401/403 rotates the key instantly; 429/5xx retries with backoff + jitter |
| 🔀 **Protocol translation** | OpenAI ⇄ Anthropic for requests, responses, streaming, tools, and model lists |
| 🌊 **True streaming** | SSE translated chunk-by-chunk; no buffering, no waiting for full responses |
| ⏱️ **Rate limiting** | token-bucket limiter with per-minute rate and burst capacity |
| 📊 **Live dashboard** | real-time metrics: requests, error rate, p50/p95/p99, tokens, key health |
| 🧩 **Zero dependencies** | pure standard library — runs anywhere Python 3.10+ runs |
| 🔒 **Optional gateway auth** | protect the gateway itself with a single API key |
| 📐 **Model routing** | per-upstream model allowlists route each model to the right provider |

---

## Quick start

```bash
# 1. Get a config
llm-nexus init --example -o config.json
# edit api_keys in config.json

# 2. Validate it
llm-nexus check -c config.json

# 3. Run
llm-nexus run -c config.json
```

The gateway listens on `http://127.0.0.1:8080` and serves:

- `POST /v1/chat/completions` — OpenAI-compatible
- `POST /v1/messages` — Anthropic-compatible
- `GET /v1/models` — aggregated model list
- `GET /dashboard` — live dashboard
- `GET /status` — full JSON status
- `GET /healthz` — health check

### Use it from any client

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="anything",  # or your gateway_key
)
resp = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Hello"}],
)
print(resp.choices[0].message.content)
```

```python
import anthropic

client = anthropic.Anthropic(
    base_url="http://127.0.0.1:8080",
    api_key="anything",
)
msg = client.messages.create(
    model="claude-sonnet-4-6",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello"}],
)
```

Even cross-protocol works out of the box — send OpenAI requests to an
Anthropic-only upstream and vice versa. Streaming and tool calls are translated
transparently.

---

## Configuration

Config is plain JSON. See [`examples/config.json`](examples/config.json) for a
fully commented reference.

```json
{
  "listen_host": "0.0.0.0",
  "listen_port": 8080,
  "translation": true,
  "gateway_key": "",
  "breaker": {
    "failure_threshold": 5,
    "success_threshold": 2,
    "recovery_timeout": 30.0
  },
  "retry": {
    "max_attempts": 3,
    "initial_backoff": 0.5,
    "auth_statuses": [401, 403],
    "retry_statuses": [429, 500, 502, 503, 504]
  },
  "rate_limit": { "requests_per_minute": 0 },
  "upstreams": [
    {
      "name": "openai-primary",
      "base_url": "https://api.openai.com/v1",
      "protocol": "openai",
      "api_keys": ["sk-...", "sk-..."],
      "rotation": "round_robin",
      "models": ["gpt-*"]
    },
    {
      "name": "anthropic-primary",
      "base_url": "https://api.anthropic.com",
      "protocol": "anthropic",
      "api_keys": ["sk-ant-..."],
      "rotation": "least_latency",
      "models": ["claude-*"]
    }
  ]
}
```

### Rotation strategies

- `round_robin` — spread evenly across all healthy keys (default)
- `least_latency` — prefer the key with the lowest average latency
- `weighted` — weight by the upstream's `weight` field
- `random` — pick randomly

### Environment-only config

No config file? Set `NEXUS_UPSTREAMS` to a JSON array and optional `NEXUS_*`
overrides, then:

```bash
NEXUS_UPSTREAMS='[...]' llm-nexus run --env
```

---

## Key health check (`nexus doctor`)

The most common failure of relay/aggregator endpoints: **`/v1/models` returns 200
so everything looks fine, but a real completion returns 403** because the balance
is exhausted. `doctor` exists to catch exactly that.

```bash
# Fast check: reachability and model listing per key
llm-nexus doctor -c config.json

# Real chat probe: the only way to catch an exhausted-balance key
llm-nexus doctor -c config.json --chat

# Also attempt a best-effort quota read
llm-nexus doctor -c config.json --chat --quota

# JSON for monitoring pipelines
llm-nexus doctor -c config.json --json
```

Exit code is `0` when every key is healthy and `2` when any key is definitively
broken, so it can gate CI. A live `GET /doctor` returns the same JSON.

---

## How failover works

1. A request arrives. The pool selects a healthy `(upstream, key)` pair.
2. The key's circuit breaker guards the call.
3. On **401/403**: the key is put in a 5-minute cooldown and the next key is
   tried immediately — no waiting.
4. On **429/5xx**: exponential backoff with jitter, then another key/upstream.
5. After `failure_threshold` consecutive failures the key's breaker opens;
   after `recovery_timeout` a half-open probe decides if it has recovered.
6. If every candidate is exhausted, the last upstream error is returned.

Each key is isolated: one burned-out key never takes down the others.

---

## Dashboard

`GET /dashboard` renders a dark, auto-refreshing dashboard (2s polling) showing:

- total requests, error rate, token usage, uptime
- latency p50 / p95 / p99
- per-upstream and per-key health, call counts, average latency, cooldowns
- a live table of the most recent requests

`GET /status` returns the same data as JSON for integration with your own tools.

---

## CLI reference

```
llm-nexus init [--example] [-o FILE]   # generate a starter config
llm-nexus check -c FILE                # validate a config
llm-nexus run -c FILE [--host H] [--port P]
llm-nexus run --env                    # config from environment
llm-nexus doctor -c FILE [--chat] [--quota]  # probe key health
llm-nexus status-help                  # how to query a running gateway
```

---

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[test]"
python3 -m pytest tests/ -q
```

## Project layout

```
nexus/
  __init__.py     version
  __main__.py     CLI
  config.py       config model (JSON/env)
  breaker.py      circuit breaker
  pool.py         upstream pool + key rotation
  ratelimit.py    token-bucket limiter
  metrics.py      in-memory metrics
  httpclient.py   stdlib HTTP client (with streaming)
  protocol.py     OpenAI <-> Anthropic translation
  stream.py       SSE streaming translation
  gateway.py      core request lifecycle / failover
  server.py       threaded HTTP server + dashboard
tests/            unit tests
examples/         example config
```

## License

MIT — see [LICENSE](LICENSE).
