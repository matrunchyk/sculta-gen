"""Estimated USD cost of LLM calls from token usage.

Prices are USD per 1M tokens. The OpenAI and Anthropic numbers are the official
Standard prices used by the sculta benchmarks (verified 2026-12-24). The Gemini 4
numbers are the per-token prices implied by the billed raw cost recorded in the
Cursor Gemini 4 benchmark runs (they solve exactly to these round values).

A model that is not in the table is never priced: cost functions return None.
Users can override or extend the table with SCULTA_GEN_PRICING_JSON (legacy SCULTA_PRICING_JSON), either a path to
a JSON file or inline JSON, e.g.
  {"openai": {"my-model": {"input": 1.0, "cached_input": 0.1, "output": 4.0}}}
or without the provider level: {"my-model": {"input": 1.0, "output": 4.0}}.
"""
from __future__ import annotations

import json

from .env import env_get

# provider -> model -> {"input", "cached_input", "output", optional "cache_write"}
PRICING: dict[str, dict[str, dict[str, float]]] = {
    "openai": {
        "gpt-6-luna": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
        "gpt-5.6-luna": {"input": 0.20, "cached_input": 0.02, "output": 1.20},
        "gpt-5.4-mini": {"input": 0.75, "cached_input": 0.075, "output": 4.50},
        "gpt-6.1-terra": {"input": 1.00, "cached_input": 0.05, "cache_write": 1.25, "output": 5.00},
        "gpt-6.2-sol": {"input": 2.00, "cached_input": 0.10, "cache_write": 2.50, "output": 10.00},
        "gpt-6.3-astra": {"input": 8.00, "cached_input": 0.40, "output": 40.00},
    },
    "anthropic": {
        "claude-opus-5-5": {"input": 4.00, "cached_input": 0.20, "cache_write": 5.00, "output": 20.00},
        "claude-opus-5-6": {"input": 4.00, "cached_input": 0.20, "cache_write": 5.00, "output": 20.00},
        "claude-fable-5-2": {"input": 8.00, "cached_input": 0.20, "cache_write": 10.00, "output": 40.00},
    },
    "gemini": {
        "gemini-4-neon": {"input": 3.00, "cached_input": 0.15, "output": 15.00},
        "gemini-4-carbon": {"input": 4.00, "cached_input": 0.20, "output": 20.00},
        "gemini-4-hydrogen": {"input": 1.50, "cached_input": 0.075, "output": 7.50},
    },
}

_ALIASES = {"cached": "cached_input", "cache_read": "cached_input", "cache_write_5m": "cache_write"}


def _norm_price(p) -> dict | None:
    if not isinstance(p, dict):
        return None
    q = {}
    for k, v in p.items():
        k = _ALIASES.get(k, k)
        if k in ("input", "cached_input", "cache_write", "output"):
            try:
                q[k] = float(v)
            except (TypeError, ValueError):
                return None
    if "input" not in q or "output" not in q:
        return None
    q.setdefault("cached_input", q["input"])  # no discount assumed if not given
    return q


def _overrides() -> dict[str, dict[str, dict]]:
    raw = env_get("SCULTA_GEN_PRICING_JSON", "SCULTA_PRICING_JSON")
    if not raw:
        return {}
    try:
        if not raw.startswith("{"):
            with open(raw) as f:
                data = json.load(f)
        else:
            data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, dict]] = {}
    for k, v in data.items():
        if isinstance(v, dict) and "input" not in v and all(isinstance(x, dict) for x in v.values()):
            for m, p in v.items():  # provider level
                np_ = _norm_price(p)
                if np_:
                    out.setdefault(str(k).lower(), {})[str(m)] = np_
        else:
            np_ = _norm_price(v)
            if np_:
                out.setdefault("*", {})[str(k)] = np_
    return out


def get_pricing(provider: str | None, model: str | None) -> dict | None:
    """Return {"input", "cached_input", "output"[, "cache_write"]} USD per 1M tokens, or None if unknown."""
    if not model:
        return None
    prov = (provider or "").lower()
    if prov == "google":
        prov = "gemini"
    ov = _overrides()
    for table in (ov.get(prov, {}), ov.get("*", {})):
        if model in table:
            return dict(table[model])
    if prov in PRICING and model in PRICING[prov]:
        return dict(PRICING[prov][model])
    if not prov:
        hits = [t[model] for t in PRICING.values() if model in t]
        if len(hits) == 1:
            return dict(hits[0])
    return None


def _n(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def split_usage(provider: str | None, usage: dict | None) -> dict:
    """Split normalized usage into uncached input, cache writes, cached input and output tokens."""
    u = usage or {}
    prov = (provider or "").lower()
    inp = _n(u.get("input_tokens"))
    cached = _n(u.get("cached_tokens"))
    out = _n(u.get("output_tokens"))
    write = _n(u.get("cache_write_tokens"))
    if prov == "anthropic":
        # normalized input_tokens = uncached + cache writes + cache reads
        uncached = _n(u["uncached_input_tokens"]) if "uncached_input_tokens" in u else max(0, inp - cached - write)
    else:
        raw = u.get("raw") if isinstance(u.get("raw"), dict) else {}
        if not write:
            write = _n((raw.get("prompt_tokens_details") or {}).get("cache_write_tokens"))
        # OpenAI / Gemini prompt tokens include cached and cache-write tokens
        uncached = max(0, inp - cached - write)
    return {"input_tokens": uncached, "cache_write_tokens": write, "cached_tokens": cached, "output_tokens": out}


def cost_breakdown(provider: str | None, model: str | None, usage: dict | None) -> dict | None:
    price = get_pricing(provider, model)
    if price is None:
        return None
    s = split_usage(provider, usage)
    write_price = price.get("cache_write", price["input"])
    input_usd = (s["input_tokens"] * price["input"] + s["cache_write_tokens"] * write_price) / 1e6
    cached_usd = s["cached_tokens"] * price["cached_input"] / 1e6
    output_usd = s["output_tokens"] * price["output"] / 1e6
    return {
        "input_usd": round(input_usd, 6),
        "cached_usd": round(cached_usd, 6),
        "output_usd": round(output_usd, 6),
        "total_usd": round(input_usd + cached_usd + output_usd, 6),
        "tokens": s,
        "pricing_per_1m": price,
    }


def estimate_cost(provider: str | None, model: str | None, usage: dict | None) -> float | None:
    b = cost_breakdown(provider, model, usage)
    return None if b is None else b["total_usd"]
