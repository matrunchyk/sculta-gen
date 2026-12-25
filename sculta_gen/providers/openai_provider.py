"""OpenAI Chat Completions provider (streaming SSE)."""
from __future__ import annotations

import json
from typing import Iterable

from .base import BaseProvider, ProviderError, ProviderResult, b64_file, iter_sse
from ..env import env_get


def convert_messages(messages: list[dict]) -> list[dict]:
    """Canonical messages -> OpenAI chat messages.

    Canonical content parts: {"type": "text", "text": str} or {"type": "image", "path": png_path}.
    """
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
                parts.append({"type": "image_url",
                              "image_url": {"url": "data:image/png;base64," + b64_file(p["path"]), "detail": "high"}})
        out.append({"role": m["role"], "content": parts})
    return out


def parse_openai_stream(lines: Iterable[str | bytes]) -> ProviderResult:
    text: list[str] = []
    finish = None
    usage = None
    model = None
    for _ev, payload in iter_sse(lines):
        if payload.strip() == "[DONE]":
            break
        try:
            ch = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if ch.get("error"):
            raise ProviderError("openai stream error: " + json.dumps(ch["error"])[:500])
        model = ch.get("model") or model
        if ch.get("usage"):
            usage = ch["usage"]
        for c in ch.get("choices") or []:
            delta = c.get("delta") or {}
            if isinstance(delta.get("content"), str):
                text.append(delta["content"])
            if c.get("finish_reason"):
                finish = c["finish_reason"]
    u = usage or {}
    pd = u.get("prompt_tokens_details") or {}
    cd = u.get("completion_tokens_details") or {}
    norm = {
        "input_tokens": u.get("prompt_tokens", 0) or 0,
        "cached_tokens": pd.get("cached_tokens", 0) or 0,
        "output_tokens": u.get("completion_tokens", 0) or 0,
        "reasoning_tokens": cd.get("reasoning_tokens"),
        "total_tokens": u.get("total_tokens", 0) or 0,
        "finish_reason": finish,
        "raw": u,
    }
    return ProviderResult("".join(text), norm, finish, model)


import os as _os


class OpenAIProvider(BaseProvider):
    name = "openai"
    env_key = "OPENAI_API_KEY"
    default_max_tokens = 64000

    def build_request(self, system, messages, model, max_tokens=None, effort=None):
        url = (self.base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}] + convert_messages(messages),
            "max_completion_tokens": max_tokens or self.default_max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if effort:
            body["reasoning_effort"] = effort
        headers = {"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"}
        return url, headers, body

    def parse_stream(self, lines):
        return parse_openai_stream(lines)


class OpenAICompatProvider(OpenAIProvider):
    """OpenAI-compatible endpoint provider (e.g., local sculta-gen bridge).

    Uses base_url (or $SCULTA_GEN_OPENAI_BASE_URL / legacy $SCULTA_OPENAI_BASE_URL / $OPENAI_BASE_URL) and accepts
    $SCULTA_GEN_BRIDGE_TOKEN (legacy $SCULTA_BRIDGE_TOKEN) or $OPENAI_API_KEY (or a harmless 'local' placeholder
    when pointing at an unauthenticated local bridge).
    """
    name = "openai-compat"
    env_key = "SCULTA_GEN_OPENAI_BASE_URL"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 1800.0, max_attempts: int = 4, transport=None):
        resolved_base = (
            base_url
            or env_get("SCULTA_GEN_OPENAI_BASE_URL", "SCULTA_OPENAI_BASE_URL", "OPENAI_BASE_URL")
            or ""
        ).strip() or None
        if api_key is not None:
            resolved_key = api_key
        else:
            resolved_key = (
                env_get("SCULTA_GEN_BRIDGE_TOKEN", "SCULTA_BRIDGE_TOKEN")
                or _os.environ.get("OPENAI_API_KEY")
                or ("local" if resolved_base else "")
            )
        super().__init__(api_key=resolved_key, base_url=resolved_base, timeout=timeout,
                         max_attempts=max_attempts, transport=transport)

    @property
    def available(self) -> bool:
        return bool(self.base_url)

    def build_request(self, system, messages, model, max_tokens=None, effort=None):
        if not self.base_url:
            raise ProviderError("openai-compat: base_url / SCULTA_GEN_OPENAI_BASE_URL is not set")
        url, headers, body = super().build_request(system, messages, model, max_tokens, effort)
        # Keep Authorization header if token present, else omit cleanly when empty
        if not self.api_key:
            headers.pop("Authorization", None)
        return url, headers, body

    def generate_full(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
        if not self.base_url:
            raise ProviderError("openai-compat: base_url / SCULTA_GEN_OPENAI_BASE_URL is not set")
        if not self.api_key:
            self.api_key = "local"
        return super().generate_full(system, messages, model, max_tokens, effort, on_progress=on_progress)
