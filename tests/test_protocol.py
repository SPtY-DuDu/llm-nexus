"""Tests for protocol translation."""

import json
import pytest

from nexus.protocol import (
    detect_protocol,
    openai_to_anthropic,
    anthropic_to_openai,
    anthropic_to_openai_response,
    openai_to_anthropic_response,
    anthropic_models_to_openai,
    openai_models_to_anthropic,
)


def test_detect_protocol():
    assert detect_protocol("/v1/messages", {}, {}) == "anthropic"
    assert detect_protocol("/v1/chat/completions", {"anthropic-version": "2023-06-01"}, {}) == "anthropic"
    assert detect_protocol("/v1/chat/completions", {}, {}) == "openai"


def test_openai_to_anthropic_system_and_messages():
    body = {
        "model": "gpt-4o",
        "max_tokens": 100,
        "messages": [
            {"role": "system", "content": "Be concise"},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ],
    }
    out = openai_to_anthropic(body)
    assert out["model"] == "gpt-4o"
    assert out["max_tokens"] == 100
    assert out["system"] == [{"type": "text", "text": "Be concise"}]
    assert [m["role"] for m in out["messages"]] == ["user", "assistant"]


def test_openai_to_anthropic_tools():
    body = {
        "model": "gpt-4o",
        "messages": [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":"Beijing"}'},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "get_weather", "description": "Get weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        }}],
        "tool_choice": "required",
    }
    out = openai_to_anthropic(body)
    assert out["tools"][0]["name"] == "get_weather"
    assert out["tool_choice"] == {"type": "any"}
    assert out["messages"][0]["content"][0]["type"] == "tool_use"
    assert out["messages"][1]["content"][0]["type"] == "tool_result"


def test_anthropic_to_openai_tools():
    body = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 100,
        "system": [{"type": "text", "text": "Be helpful"}],
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Weather?"},
        ]}],
        "tools": [{"name": "get_weather", "description": "Get weather",
                   "input_schema": {"type": "object", "properties": {}}}],
    }
    out = anthropic_to_openai(body)
    assert out["messages"][0]["role"] == "system"
    assert out["tools"][0]["type"] == "function"
    assert out["max_tokens"] == 100


def test_response_roundtrip():
    a = {
        "id": "msg_1", "type": "message", "role": "assistant",
        "model": "claude", "content": [
            {"type": "text", "text": "Hello"},
            {"type": "tool_use", "id": "t1", "name": "f", "input": {"x": 1}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    o = anthropic_to_openai_response(a, "claude")
    assert o["choices"][0]["finish_reason"] == "tool_calls"
    assert o["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "f"
    assert o["usage"]["prompt_tokens"] == 10

    back = openai_to_anthropic_response(o, "claude")
    assert back["stop_reason"] == "tool_use"
    assert back["content"][0]["type"] == "text"


def test_model_list_translation():
    a = {"data": [{"id": "claude-x", "object": "model", "created": 1, "owned_by": "anthropic"}]}
    o = anthropic_models_to_openai(a)
    assert o["data"][0]["id"] == "claude-x"
    assert openai_models_to_anthropic(o)["data"][0]["id"] == "claude-x"


def test_default_max_tokens():
    out = openai_to_anthropic({"model": "gpt-4o", "messages": []})
    assert out["max_tokens"] > 0
