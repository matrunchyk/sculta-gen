"""Google Gemini generateContent provider (streamGenerateContent, SSE)."""
from __future__ import annotations

import json
import urllib.parse
from typing import Iterable

from .base import BaseProvider, ProviderError, ProviderResult, b64_file, iter_sse

_LEVELS = {"minimal", "low", "medium", "high"}


def convert_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        role = "model" if m["role"] == "assistant" else "user"
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": role, "parts": [{"text": content}]})
            continue
        parts = []
        for p in content:
            if p["type"] == "text":
                parts.append({"text": p["text"]})
            elif p["type"] == "image":
                parts.append({"inlineData": {"mimeType": "image/png", "data": b64_file(p["path"])}})
        out.append({"role": role, "parts": parts})
    return out


def parse_gemini_stream(lines: Iterable[str | bytes]) -> ProviderResult:
    text: list[str] = []
    usage: dict = {}
    finish = None
    model = None
    block = None
    for _ev, payload in iter_sse(lines):
        try:
            d = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if d.get("error"):
            raise ProviderError("gemini stream error: " + json.dumps(d["error"])[:500])
        model = d.get("modelVersion") or model
        if d.get("usageMetadata"):
            usage = d["usageMetadata"]
        pf = d.get("promptFeedback") or {}
        if pf.get("blockReason"):
            block = pf["blockReason"]
        for c in d.get("candidates") or []:
            finish = c.get("finishReason") or finish
            for p in (c.get("content") or {}).get("parts") or []:
                if p.get("thought"):
                    continue
                if isinstance(p.get("text"), str):
                    text.append(p["text"])
    if block and not text:
        raise ProviderError(f"gemini blocked the prompt: {block}")
    prompt = usage.get("promptTokenCount", 0) or 0
    cand = usage.get("candidatesTokenCount", 0) or 0
    thoughts = usage.get("thoughtsTokenCount", 0) or 0
    norm = {
        "input_tokens": prompt,
        "cached_tokens": usage.get("cachedContentTokenCount", 0) or 0,
        "output_tokens": cand + thoughts,
        "reasoning_tokens": thoughts,
        "total_tokens": usage.get("totalTokenCount", prompt + cand + thoughts) or 0,
        "finish_reason": finish,
        "raw": usage,
    }
    return ProviderResult("".join(text), norm, finish, model)


class GeminiProvider(BaseProvider):
    name = "gemini"
    env_key = "GEMINI_API_KEY"
    default_max_tokens = 64000

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        if not self.api_key:
            import os
            self.api_key = os.environ.get("GOOGLE_API_KEY", "")

    def build_request(self, system, messages, model, max_tokens=None, effort=None):
        base = (self.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        m = model[len("models/"):] if model.startswith("models/") else model
        url = f"{base}/models/{urllib.parse.quote(m, safe='-._')}:streamGenerateContent?alt=sse"
        gen: dict = {"maxOutputTokens": max_tokens or self.default_max_tokens}
        if effort:
            e = effort.lower()
            if e in _LEVELS:
                gen["thinkingConfig"] = {"thinkingLevel": e}
            elif e.isdigit():
                gen["thinkingConfig"] = {"thinkingBudget": int(e)}
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": convert_messages(messages),
            "generationConfig": gen,
        }
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        return url, headers, body

    def parse_stream(self, lines):
        return parse_gemini_stream(lines)
