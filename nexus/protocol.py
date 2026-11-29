"""Bidirectional translation between OpenAI and Anthropic wire formats.

The gateway accepts either protocol and can forward to an upstream that speaks
the other one. This module is pure functions over dicts — no I/O, easy to test.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple


OPENAI_CHAT = "/v1/chat/completions"
OPENAI_MODELS = "/v1/models"
ANTHROPIC_MESSAGES = "/v1/messages"
ANTHROPIC_MODELS = "/v1/models"

# Anthropic requires a max_tokens; OpenAI makes it optional.
DEFAULT_MAX_TOKENS = 4096


# ---------------------------------------------------------------------------
# protocol detection
# ---------------------------------------------------------------------------
def detect_protocol(path: str, headers: Dict[str, str], body: Optional[dict]) -> str:
    """Return 'anthropic' or 'openai' for an inbound request."""
    lower = {k.lower(): v for k, v in headers.items()}
    if "anthropic-version" in lower:
        return "anthropic"
    if path.rstrip("/").endswith("/v1/messages"):
        return "anthropic"
    if body and ("system" in body and "messages" in body
                 and "model" in body and "max_tokens" in body
                 and "anthropic" in json.dumps(body)[:400].lower()):
        # heuristic; explicit header/path wins above
        return "anthropic"
    return "openai"


def is_stream(body: Dict[str, Any]) -> bool:
    return bool(body.get("stream"))


# ---------------------------------------------------------------------------
# OpenAI -> Anthropic
# ---------------------------------------------------------------------------
def _oa_content_to_text(content: Any) -> str:
    """Flatten OpenAI message content into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif item.get("type") == "image_url":
                    url = (item.get("image_url") or {}).get("url", "")
                    if url:
                        parts.append(f"[image: {url}]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content)


def openai_to_anthropic(body: Dict[str, Any]) -> Dict[str, Any]:
    """Translate an OpenAI chat-completions body to Anthropic messages format."""
    out: Dict[str, Any] = {
        "model": body.get("model", ""),
        "max_tokens": int(body.get("max_tokens") or body.get("max_completion_tokens")
                          or DEFAULT_MAX_TOKENS),
    }

    messages = body.get("messages") or []
    system_parts: List[Any] = []
    anthropic_msgs: List[Dict[str, Any]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        text = _oa_content_to_text(msg.get("content"))

        if role == "system":
            system_parts.append({"type": "text", "text": text})
            continue

        # tool results -> tool_result blocks
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id", ""),
                "content": text,
            }
            if anthropic_msgs and anthropic_msgs[-1]["role"] == "user":
                anthropic_msgs[-1]["content"].append(block)
            else:
                anthropic_msgs.append({"role": "user", "content": [block]})
            continue

        if role == "assistant":
            content: List[Dict[str, Any]] = []
            if text:
                content.append({"type": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    inp = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    inp = {}
                content.append({
                    "type": "tool_use",
                    "id": call.get("id", ""),
                    "name": fn.get("name", ""),
                    "input": inp,
                })
            if not content:
                content = [{"type": "text", "text": ""}]
            anthropic_msgs.append({"role": "assistant", "content": content})
            continue

        # user (and any other role falls back to user)
        images: List[Dict[str, Any]] = []
        raw = msg.get("content")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("type") == "image_url":
                    url = (item.get("image_url") or {}).get("url", "")
                    if url:
                        images.append({
                            "type": "image",
                            "source": {"type": "url", "url": url},
                        })
        blocks: List[Dict[str, Any]] = []
        for img in images:
            blocks.append(img)
        if text:
            blocks.append({"type": "text", "text": text})
        if not blocks:
            blocks = [{"type": "text", "text": ""}]
        anthropic_msgs.append({"role": "user", "content": blocks})

    if system_parts:
        out["system"] = system_parts
    out["messages"] = anthropic_msgs

    # tools
    oa_tools = body.get("tools")
    if oa_tools:
        at_tools = []
        for tool in oa_tools:
            fn = tool.get("function", tool) if isinstance(tool, dict) else {}
            at_tools.append({
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        out["tools"] = at_tools

    # tool_choice
    tc = body.get("tool_choice")
    if tc == "required":
        out["tool_choice"] = {"type": "any"}
    elif tc == "none":
        pass
    elif isinstance(tc, dict) and tc.get("type") == "function":
        out["tool_choice"] = {"type": "tool", "name": tc["function"].get("name", "")}

    # sampling / generation params
    if "temperature" in body and body["temperature"] is not None:
        out["temperature"] = body["temperature"]
    if "top_p" in body and body["top_p"] is not None:
        out["top_p"] = body["top_p"]
    if body.get("stop"):
        stop = body["stop"]
        out["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    if body.get("stream"):
        out["stream"] = True
    # thinking / reasoning effort hint
    if body.get("reasoning_effort"):
        effort = body["reasoning_effort"]
        budget = {"low": 1024, "medium": 4096, "high": 10000}.get(effort, 4096)
        out["thinking"] = {"type": "enabled", "budget_tokens": budget}
    return out


# ---------------------------------------------------------------------------
# Anthropic -> OpenAI
# ---------------------------------------------------------------------------
def _anthropic_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text", ""))
        return "\n".join(parts)
    return ""


def anthropic_to_openai(body: Dict[str, Any]) -> Dict[str, Any]:
    """Translate an Anthropic messages body to OpenAI chat-completions format."""
    out: Dict[str, Any] = {"model": body.get("model", "")}

    system = body.get("system")
    if system:
        if isinstance(system, list):
            sys_text = "\n".join(
                b.get("text", "") for b in system if isinstance(b, dict)
            )
        else:
            sys_text = str(system)
        if sys_text:
            out["messages"] = [{"role": "system", "content": sys_text}]
        else:
            out["messages"] = []
    else:
        out["messages"] = []

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        content = msg.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]

        texts: List[str] = []
        tool_results: List[Dict[str, Any]] = []
        tool_uses: List[Dict[str, Any]] = []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                texts.append(b.get("text", ""))
            elif t == "tool_result":
                tool_results.append(b)
            elif t == "tool_use":
                tool_uses.append(b)

        # Flush tool results as separate tool messages.
        for tr in tool_results:
            out["messages"].append({
                "role": "tool",
                "tool_call_id": tr.get("tool_use_id", ""),
                "content": _anthropic_text(tr.get("content")),
            })

        oa_msg: Dict[str, Any] = {
            "role": "assistant" if role == "assistant" else "user",
            "content": "\n".join(texts),
        }
        if tool_uses:
            oa_msg["tool_calls"] = [{
                "id": tu.get("id", ""),
                "type": "function",
                "function": {
                    "name": tu.get("name", ""),
                    "arguments": json.dumps(tu.get("input") or {}, ensure_ascii=False),
                },
            } for tu in tool_uses]
        out["messages"].append(oa_msg)

    mt = body.get("max_tokens")
    if mt:
        out["max_tokens"] = mt
    if "temperature" in body:
        out["temperature"] = body["temperature"]
    if "top_p" in body:
        out["top_p"] = body["top_p"]
    if body.get("stop_sequences"):
        out["stop"] = body["stop_sequences"]
    if body.get("stream"):
        out["stream"] = True

    if body.get("tools"):
        out["tools"] = [{
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            },
        } for t in body["tools"]]
    if body.get("tool_choice"):
        tc = body["tool_choice"]
        if isinstance(tc, dict) and tc.get("type") == "tool":
            out["tool_choice"] = {
                "type": "function", "function": {"name": tc.get("name", "")}
            }
        elif isinstance(tc, dict) and tc.get("type") == "any":
            out["tool_choice"] = "required"
    return out


# ---------------------------------------------------------------------------
# Response translation (non-streaming)
# ---------------------------------------------------------------------------
def anthropic_to_openai_response(resp: Dict[str, Any], model: str = "") -> Dict[str, Any]:
    content = resp.get("content") or []
    texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    tool_calls = [{
        "id": b.get("id", ""),
        "type": "function",
        "function": {
            "name": b.get("name", ""),
            "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False),
        },
    } for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
    stop = resp.get("stop_reason")
    finish = {
        "end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
        "tool_use": "tool_calls",
    }.get(stop, "stop")
    msg: Dict[str, Any] = {"role": "assistant", "content": "\n".join(texts)}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    usage = resp.get("usage") or {}
    return {
        "id": resp.get("id", ""),
        "object": "chat.completion",
        "created": 0,
        "model": resp.get("model", model),
        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
        },
    }


def openai_to_anthropic_response(resp: Dict[str, Any], model: str = "") -> Dict[str, Any]:
    choices = resp.get("choices") or []
    choice = choices[0] if choices else {}
    msg = choice.get("message") or {}
    content: List[Dict[str, Any]] = []
    text = msg.get("content")
    if text:
        content.append({"type": "text", "text": text})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (ValueError, TypeError):
            args = {}
        content.append({
            "type": "tool_use",
            "id": tc.get("id", ""),
            "name": fn.get("name", ""),
            "input": args,
        })
    if not content:
        content = [{"type": "text", "text": ""}]
    finish = choice.get("finish_reason")
    stop = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}.get(finish, "end_turn")
    u = resp.get("usage") or {}
    return {
        "id": resp.get("id", ""),
        "type": "message",
        "role": "assistant",
        "model": resp.get("model", model),
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {
            "input_tokens": u.get("prompt_tokens", 0),
            "output_tokens": u.get("completion_tokens", 0),
        },
    }


# ---------------------------------------------------------------------------
# Model list translation
# ---------------------------------------------------------------------------
def anthropic_models_to_openai(resp: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "object": "list",
        "data": [{
            "id": m.get("id", ""),
            "object": "model",
            "created": m.get("created", 0),
            "owned_by": m.get("owned_by", "nexus"),
        } for m in resp.get("data", [])],
    }


def openai_models_to_anthropic(resp: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "object": "list",
        "data": [{
            "id": m.get("id", ""),
            "object": "model",
            "created": m.get("created", 0),
            "owned_by": m.get("owned_by", "nexus"),
        } for m in resp.get("data", [])],
    }
