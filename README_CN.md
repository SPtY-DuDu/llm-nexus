# ⚡ LLM Nexus

> 通用大模型网关。一个接口接入所有模型。零依赖。

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Tests](https://github.com/SPtY-DuDu/llm-nexus/actions/workflows/test.yml/badge.svg)](https://github.com/SPtY-DuDu/llm-nexus/actions/workflows/test.yml)

[English](README.md) · 简体中文 · [📱 手机应用](MOBILE.md)

LLM Nexus 是一个独立的网关，位于你的应用和所有大模型服务商之间。把 OpenAI 或 Anthropic 客户端指向它，剩下的交给它处理——密钥轮换、故障转移、协议转换、限流和实时监控。它只依赖 Python 标准库：**无需安装任何第三方包**。

---

## 为什么需要 LLM Nexus？

如果你遇到过以下情况：

- 任务进行到一半 API key 额度烧完，得手动换 key；
- 不同应用要分别对接 OpenAI 兼容接口和 Anthropic 原生接口；
- 想知道当前实际用的是哪个模型、哪把 key、延迟多少；
- 希望所有大模型流量都有一处统一的限流和监控。

……那这个工具就是为你准备的。

### 功能特性

| 功能 | 说明 |
|---|---|
| 🔄 **多密钥轮换** | 池内所有 key 支持轮询、最低延迟、加权、随机四种策略 |
| 🛡️ **独立熔断器** | 每把 key 单独熔断，失效 key 自动隔离，半开探针检测恢复 |
| 🔁 **自动故障转移** | 401/403 立即换 key；429/5xx 退避加抖动后重试 |
| 🔀 **协议双向转换** | OpenAI ⇄ Anthropic：请求、响应、流式、工具调用、模型列表全支持 |
| 🌊 **真实流式** | SSE 逐块转换，不缓存、不等全文 |
| ⏱️ **令牌桶限流** | 按分钟限速 + 突发容量 |
| 📊 **实时仪表盘** | 请求量、错误率、p50/p95/p99 延迟、token 消耗、key 健康度 |
| 🧩 **零依赖** | 纯标准库——任何 Python 3.10+ 环境都能跑 |
| 🔒 **可选网关鉴权** | 用一个 API key 保护网关本身 |
| 📐 **模型路由** | 按上游配置模型白名单，把不同模型路由到不同服务商 |

---

## 快速开始

```bash
# 1. 生成配置
llm-nexus init --example -o config.json
# 编辑 config.json，填入你的 api_keys

# 2. 校验配置
llm-nexus check -c config.json

# 3. 启动
llm-nexus run -c config.json
```

网关监听 `http://127.0.0.1:8080`，提供：

- `POST /v1/chat/completions` — OpenAI 兼容
- `POST /v1/messages` — Anthropic 兼容
- `GET /v1/models` — 聚合模型列表
- `GET /dashboard` — 实时仪表盘
- `GET /status` — 完整 JSON 状态
- `GET /healthz` — 健康检查

### 在客户端里使用

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="anything",  # 或你设置的 gateway_key
)
resp = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "你好"}],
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
    messages=[{"role": "user", "content": "你好"}],
)
```

跨协议也能直接用——向只有 Anthropic 的上游发 OpenAI 请求，反之亦然。流式输出和工具调用都会透明转换。

---

## 配置说明

配置是纯 JSON，完整带注释的参考见 [`examples/config.json`](examples/config.json)。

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

### 轮换策略

- `round_robin` — 在所有健康 key 间均匀分配（默认）
- `least_latency` — 优先使用平均延迟最低的 key
- `weighted` — 按上游的 `weight` 字段加权
- `random` — 随机选择

### 纯环境变量配置

不想写配置文件？设置 `NEXUS_UPSTREAMS` 为 JSON 数组，配合可选的 `NEXUS_*` 覆盖项，然后：

```bash
NEXUS_UPSTREAMS='[...]' llm-nexus run --env
```

---

## 密钥体检 (`nexus doctor`)

中转站 key 最坑的地方是：**`/v1/models` 返回 200 看着一切正常，但真实对话直接 403**（额度烧完）。`doctor` 就是为这个问题做的。

```bash
# 快速检查：每个 key 能不能连通、模型列表是否正常
llm-nexus doctor -c config.json

# 真实对话探测：唯一能识破"额度耗尽但模型列表还在"的手段
llm-nexus doctor -c config.json --chat

# 同时尝试读取余额/额度
llm-nexus doctor -c config.json --chat --quota

# JSON 输出，方便接监控
llm-nexus doctor -c config.json --json
```

实际输出：

```
LLM Nexus 健康检查
==============================================================
  ✗ laozhang      sk-iku***jRQY     864ms  model=claude-sonnet-4-6 · 密钥无效或无权限 (HTTP 403)
  ✓ mock          sk-GOO***1111       3ms  model=mock-gpt · 真实对话成功 (in=5 out=3)
==============================================================
结果: FAIL     ok 1 · warn 0 · fail 1 · unknown 0  用时 0.87s
```

**退出码**：`0` 全部健康，`2` 有失效 key —— 可以直接拿来卡 CI。

运行时也可以查：`GET /doctor` 返回同样的 JSON。

---

## 故障转移如何工作

1. 请求到达，连接池选出一个健康的 `(上游, key)` 组合。
2. 该 key 的熔断器守护这次调用。
3. 遇到 **401/403**：key 进入 5 分钟冷却，立即尝试下一个 key——无需等待。
4. 遇到 **429/5xx**：指数退避加抖动，然后换 key/上游重试。
5. 连续失败达到 `failure_threshold` 次，key 的熔断器打开；经过 `recovery_timeout` 后放半开探针判断是否恢复。
6. 所有候选都耗尽时，返回最后一个上游的错误。

每把 key 相互隔离：一把失效的 key 不会拖垮其他 key。

---

## 仪表盘

`GET /dashboard` 渲染一个深色、每 2 秒自动刷新的看板，展示：

- 总请求数、错误率、token 用量、运行时长
- 延迟 p50 / p95 / p99
- 各上游、各 key 的健康状态、调用次数、平均延迟、冷却倒计时
- 最近请求的实时表格

`GET /status` 返回同样的 JSON 数据，方便接入你自己的监控工具。

---

## CLI 参考

```
llm-nexus init [--example] [-o FILE]   # 生成起始配置
llm-nexus check -c FILE                # 校验配置
llm-nexus run -c FILE [--host H] [--port P]
llm-nexus run --env                    # 从环境变量读配置
llm-nexus doctor -c FILE [--chat] [--quota]  # 密钥健康体检
llm-nexus status-help                  # 如何查询运行中的网关状态
```

---

## 开发

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[test]"
python3 -m pytest tests/ -q
```

## 项目结构

```
nexus/
  __init__.py     版本号
  __main__.py     CLI 入口
  config.py       配置模型（JSON/环境变量）
  breaker.py      熔断器
  pool.py         上游池 + key 轮换
  ratelimit.py    令牌桶限流器
  metrics.py      内存指标
  httpclient.py   标准库 HTTP 客户端（含流式）
  protocol.py     OpenAI <-> Anthropic 转换
  stream.py       SSE 流式转换
  gateway.py      核心请求生命周期 / 故障转移
  server.py       多线程 HTTP 服务 + 仪表盘
tests/            单元测试
examples/         示例配置
```

## 许可证

MIT — 见 [LICENSE](LICENSE)。
