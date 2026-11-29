"""Streaming SSE translation between OpenAI and Anthropic event formats.

Provides a generator that consumes upstream SSE lines and yields downstream
SSE strings, translating deltas on the fly. Handles both directions.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterator, Optional, Tuple


def _sse(event: str, data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if event:
        return f"event: {event}\ndata: {payload}\n\n"
    return f"data: {payload}\n\n"


def _parse_sse_line(line: str, state: Dict[str, Any]) -> Optional[Tuple[str, Any]]:
    """Parse one SSE line; return (event, data) when a full event is ready."""
    line = line.rstrip("\r\n")
    if not line:
        # blank line = end of event
        if state.get("_data"):
            raw = "".join(state["_data"])
            event = state.get("_event", "")
            state.clear()
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                data = raw
            return event, data
        state.clear()
        return None
    if line.startswith("event:"):
        state["_event"] = line[6:].strip()
    elif line.startswith("data:"):
        state.setdefault("_data", []).append(line[5:].strip())
    # ignore comments (: keepalive) and other fields
    return None


# ---------------------------------------------------------------------------
# Anthropic SSE -> OpenAI SSE  (chat.completion.chunk)
# ---------------------------------------------------------------------------
def anthropic_stream_to_openai(lines: Iterator[str], model: str = "") -> Iterator[str]:
    state: Dict[str, Any] = {}
    msg_id = ""
    input_tokens = 0
    tool_index: Dict[int, str] = {}  # content-block index -> tool id
    counter = 0

    for line in lines:
        # Feed possibly-multiple lines (callers may pass chunks with newlines)
        for seg in line.splitlines():
            ev = _parse_sse_line(seg, state)
            if not ev:
                continue
            event, data = ev
            if not isinstance(data, dict):
                continue

            if event == "message_start":
                m = data.get("message") or {}
                msg_id = m.get("id", "")
                input_tokens = (m.get("usage") or {}).get("input_tokens", 0)
                yield _sse("", {
                    "id": msg_id, "object": "chat.completion.chunk",
                    "created": 0, "model": m.get("model", model),
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                 "finish_reason": None}],
                })
                # emit usage in first chunk (OpenAI clients expect it there)
                continue

            if event == "content_block_start":
                idx = data.get("index", 0)
                block = data.get("content_block") or {}
                if block.get("type") == "tool_use":
                    tid = block.get("id", "")
                    tool_index[idx] = tid
                    delta = {
                        "tool_calls": [{
                            "index": counter,
                            "id": tid,
                            "type": "function",
                            "function": {
                                "name": block.get("name", ""), "arguments": "",
                            },
                        }]
                    }
                    counter += 1
                    yield _sse("", {
                        "id": msg_id, "object": "chat.completion.chunk",
                        "created": 0, "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                    })
                continue

            if event == "content_block_delta":
                idx = data.get("index", 0)
                d = data.get("delta") or {}
                dt = d.get("type")
                if dt == "text_delta":
                    yield _sse("", {
                        "id": msg_id, "object": "chat.completion.chunk",
                        "created": 0, "model": model,
                        "choices": [{"index": 0, "delta": {"content": d.get("text", "")},
                                     "finish_reason": None}],
                    })
                elif dt == "input_json_delta":
                    # tool arguments arrive as partial JSON strings
                    yield _sse("", {
                        "id": msg_id, "object": "chat.completion.chunk",
                        "created": 0, "model": model,
                        "choices": [{"index": 0, "delta": {
                            "tool_calls": [{
                                "index": counter - 1 if counter else 0,
                                "function": {"arguments": d.get("partial_json", "")},
                            }]
                        }, "finish_reason": None}],
                    })
                continue

            if event == "message_delta":
                stop = (data.get("delta") or {}).get("stop_reason")
                finish = {"end_turn": "stop", "stop_sequence": "stop",
                          "max_tokens": "length", "tool_use": "tool_calls"}.get(stop, "stop")
                yield _sse("", {
                    "id": msg_id, "object": "chat.completion.chunk",
                    "created": 0, "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                })
                continue

            if event == "message_stop":
                yield _sse("", {
                    "id": msg_id, "object": "chat.completion.chunk",
                    "created": 0, "model": model,
                    "choices": [], "usage": {
                        "prompt_tokens": input_tokens,
                        "completion_tokens": (data.get("usage") or {}).get("output_tokens", 0)
                        if isinstance(data.get("usage"), dict) else 0,
                        "total_tokens": 0,
                    },
                })
                yield "data: [DONE]\n\n"
                continue

    # flush any unterminated event
    if state.get("_data"):
        pass


# ---------------------------------------------------------------------------
# OpenAI SSE -> Anthropic SSE  (message events)
# ---------------------------------------------------------------------------
def openai_stream_to_anthropic(lines: Iterator[str], model: str = "") -> Iterator[str]:
    state: Dict[str, Any] = {}
    msg_id = ""
    started = False
    block_open = False
    finish_reason: Optional[str] = None
    input_tokens = 0
    output_tokens = 0
    saw_tool = False
    tool_idx = 0

    for line in lines:
        for seg in line.splitlines():
            ev = _parse_sse_line(seg, state)
            if not ev:
                continue
            _, data = ev
            if not isinstance(data, dict):
                if data == "[DONE]":
                    if block_open:
                        yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
                    if not started:
                        yield _sse("message_start", {"type": "message_start", "message": {
                            "id": msg_id or "msg_nexus", "type": "message", "role": "assistant",
                            "model": model, "content": [], "stop_reason": None,
                            "usage": {"input_tokens": 0, "output_tokens": 0},
                        }})
                    stop = {"stop": "end_turn", "length": "max_tokens",
                            "tool_calls": "tool_use"}.get(finish_reason or "", "end_turn")
                    yield _sse("message_delta", {"type": "message_delta", "delta": {
                        "stop_reason": stop, "stop_sequence": None,
                    }, "usage": {"output_tokens": output_tokens}})
                    yield _sse("message_stop", {"type": "message_stop"})
                    return
                continue

            mid = data.get("id", "")
            if mid and not msg_id:
                msg_id = mid
            u = data.get("usage") or {}
            if u:
                input_tokens = u.get("prompt_tokens", input_tokens)
                output_tokens = u.get("completion_tokens", output_tokens)

            if not started:
                started = True
                yield _sse("message_start", {"type": "message_start", "message": {
                    "id": msg_id or "msg_nexus", "type": "message", "role": "assistant",
                    "model": data.get("model", model), "content": [], "stop_reason": None,
                    "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                }})
                yield _sse("content_block_start", {"type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""}})
                block_open = True

            choices = data.get("choices") or []
            if not choices:
                continue
            ch = choices[0]
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
            delta = ch.get("delta") or {}

            if "content" in delta and delta["content"]:
                yield _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": delta["content"]}})

            for tc in delta.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("name") and not saw_tool:
                    saw_tool = True
                    if block_open:
                        yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
                        block_open = False
                    yield _sse("content_block_start", {"type": "content_block_start", "index": 1,
                        "content_block": {"type": "tool_use", "id": tc.get("id", ""),
                                          "name": fn["name"], "input": {}}})
                    block_open = True
                    tool_idx = 1
                if fn.get("arguments"):
                    yield _sse("content_block_delta", {"type": "content_block_delta",
                        "index": tool_idx, "delta": {"type": "input_json_delta",
                                                     "partial_json": fn["arguments"]}})


# ---------------------------------------------------------------------------
# pass-through helper: iterate raw SSE events as-is
# ---------------------------------------------------------------------------
def passthrough(lines: Iterator[str]) -> Iterator[str]:
    state: Dict[str, Any] = {}
    for line in lines:
        for seg in line.splitlines():
            ev = _parse_sse_line(seg, state)
            if ev:
                event, data = ev
                yield _sse(event, data)
