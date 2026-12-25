"""Provider factory."""
from .anthropic_provider import AnthropicProvider
from .base import BaseProvider, ProviderError, ProviderResult
from .gemini_provider import GeminiProvider
from .openai_provider import OpenAIProvider

PROVIDERS = {"openai": OpenAIProvider, "anthropic": AnthropicProvider, "gemini": GeminiProvider}
ALIASES = {"claude": "anthropic", "google": "gemini"}


def normalize_provider(name: str) -> str:
    n = (name or "").strip().lower()
    return ALIASES.get(n, n)


def get_provider(name: str, **kwargs) -> BaseProvider:
    n = normalize_provider(name)
    if n not in PROVIDERS:
        raise ValueError(f"unknown provider {name!r}; choose one of {', '.join(PROVIDERS)}")
    return PROVIDERS[n](**kwargs)


def configured_providers() -> dict[str, bool]:
    return {n: cls().available for n, cls in PROVIDERS.items()}


__all__ = ["BaseProvider", "ProviderError", "ProviderResult", "PROVIDERS", "get_provider",
           "normalize_provider", "configured_providers"]
