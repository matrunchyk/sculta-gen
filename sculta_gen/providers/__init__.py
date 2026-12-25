"""Provider factory."""
from .anthropic_provider import AnthropicProvider
from .base import BaseProvider, ProviderError, ProviderResult, RateLimitError
from .cli_provider import CLIProvider
from .gemini_provider import GeminiProvider
from .openai_provider import OpenAICompatProvider, OpenAIProvider
from .worker_provider import WorkerProvider

# Keep PROVIDERS as the core 3 cloud API providers for /health backwards compatibility.
PROVIDERS = {"openai": OpenAIProvider, "anthropic": AnthropicProvider, "gemini": GeminiProvider}
EXTRA_PROVIDERS = {"openai-compat": OpenAICompatProvider, "cli": CLIProvider, "worker": WorkerProvider}
ALL_PROVIDERS = {**PROVIDERS, **EXTRA_PROVIDERS}
ALIASES = {"claude": "anthropic", "google": "gemini", "openai_compat": "openai-compat"}


def normalize_provider(name: str) -> str:
    n = (name or "").strip().lower()
    return ALIASES.get(n, n)


def get_provider(name: str, **kwargs) -> BaseProvider:
    n = normalize_provider(name)
    if n not in ALL_PROVIDERS:
        raise ValueError(f"unknown provider {name!r}; choose one of {', '.join(ALL_PROVIDERS)}")
    return ALL_PROVIDERS[n](**kwargs)


def configured_providers() -> dict[str, bool]:
    return {n: cls().available for n, cls in PROVIDERS.items()}


__all__ = [
    "BaseProvider", "ProviderError", "ProviderResult", "RateLimitError",
    "PROVIDERS", "EXTRA_PROVIDERS", "ALL_PROVIDERS",
    "get_provider", "normalize_provider", "configured_providers",
]
