"""Tests for SSE streaming translation."""

import json

from nexus.stream import (
    anthropic_stream_to_openai,
    openai_stream_to_anthropic,
    passthrough,
)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _data(data) -> str:
    return f"data: {json.dumps(data)}\n\n"


def test_anthropic_to_openai_stream():
    lines = [
        _sse("message_start", {"type": "message_start", "message": {
            "id": "m1", "model": "claude", "usage": {"input_tokens": 5}}}),
        _sse("content_block_start", {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": ""}}),
        _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "hi"}}),
        _sse("message_delta", {"type": "message_delta",
             "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
        _sse("message_stop", {"type": "message_stop"}),
    ]
    out = list(anthropic_stream_to_openai(iter(lines), "claude"))
    assert any("chat.completion.chunk" in c for c in out)
    assert any('"content":"hi"' in c for c in out)
    assert out[-1].strip() == "data: [DONE]"


def test_openai_to_anthropic_stream():
    lines = [
        _data({"id": "c1", "model": "gpt", "choices": [
            {"delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}),
        _data({"id": "c1", "model": "gpt", "choices": [
            {"delta": {"content": "hi"}, "finish_reason": None}]}),
        _data({"id": "c1", "model": "gpt", "choices": [
            {"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]\n\n",
    ]
    out = list(openai_stream_to_anthropic(iter(lines), "gpt"))
    events = [c.split("\n")[0] for c in out]
    assert "event: message_start" in events
    assert "event: content_block_delta" in events
    assert events[-1] == "event: message_stop"


def test_passthrough():
    lines = [_sse("ping", {"type": "ping"})]
    out = list(passthrough(iter(lines)))
    assert len(out) == 1
    assert "event: ping" in out[0]
