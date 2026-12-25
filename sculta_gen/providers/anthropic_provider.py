"""Anthropic Messages API provider (streaming SSE, adaptive thinking)."""
from __future__ import annotations

import json
from typing import Iterable

from .base import BaseProvider, ProviderError, ProviderResult, b64_file, iter_sse


def convert_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
            continue
        parts = []
        for p in content:
            if p["type"] == "text":
                parts.append({"type": "text", "text": p["text"]})
            elif p["type"] == "image":
                parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                          "data": b64_file(p["path"])}})
        out.append({"role": m["role"], "content": parts})
    return out


def parse_anthropic_stream(lines: Iterable[str | bytes]) -> ProviderResult:
    text: list[str] = []
    usage: dict = {}
    stop = None
    model = None
    got_stop = False
    thinking_chars = 0
    for ev, payload in iter_sse(lines):
        try:
            d = json.loads(payload)
        except json.JSONDecodeError:
            continue
        t = d.get("type", ev)
        if t == "message_start":
            m = d.get("message") or {}
            model = m.get("model")
            usage.update(m.get("usage") or {})
        elif t == "content_block_delta":
            dl = d.get("delta") or {}
            if dl.get("type") == "text_delta":
                text.append(dl.get("text", ""))
            elif dl.get("type") == "thinking_delta":
                thinking_chars += len(dl.get("thinking", ""))
        elif t == "message_delta":
            stop = (d.get("delta") or {}).get("stop_reason", stop)
            for k, v in (d.get("usage") or {}).items():
                if v is not None:
                    usage[k] = v
        elif t == "message_stop":
            got_stop = True
        elif t == "error":
            raise ProviderError("anthropic stream error: " + json.dumps(d)[:500])
    if not got_stop:
        raise ConnectionError("anthropic stream ended before message_stop")
    inp = usage.get("input_tokens", 0) or 0
    cw = usage.get("cache_creation_input_tokens", 0) or 0
    cr = usage.get("cache_read_input_tokens", 0) or 0
    out = usage.get("output_tokens", 0) or 0
    norm = {
        "input_tokens": inp + cw + cr,
        "uncached_input_tokens": inp,
        "cache_write_tokens": cw,
        "cached_tokens": cr,
        "output_tokens": out,
        "reasoning_tokens": (usage.get("output_tokens_details") or {}).get("thinking_tokens"),
        "thinking_chars": thinking_chars,
        "total_tokens": inp + cw + cr + out,
        "finish_reason": stop,
        "raw": usage,
    }
    return ProviderResult("".join(text), norm, stop, model)


class AnthropicProvider(BaseProvider):
    name = "anthropic"
    env_key = "ANTHROPIC_API_KEY"
    default_max_tokens = 64000

    def build_request(self, system, messages, model, max_tokens=None, effort=None):
        url = (self.base_url or "https://api.anthropic.com/v1").rstrip("/") + "/messages"
        body = {
            "model": model,
            "max_tokens": max_tokens or self.default_max_tokens,
            "stream": True,
            "system": system,
            "messages": convert_messages(messages),
            "thinking": {"type": "adaptive"},
        }
        if effort:
            body["output_config"] = {"effort": effort}
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                   "Content-Type": "application/json", "Accept": "text/event-stream"}
        return url, headers, body

    def parse_stream(self, lines):
        return parse_anthropic_stream(lines)
