"""Provider backed by outbound-connected reverse-bridge workers (/ws/worker)."""
from __future__ import annotations

from typing import Any, Callable

from .base import BaseProvider, ProviderError, ProviderResult


class WorkerProvider(BaseProvider):
    """Dispatches LLM calls through a server's WorkerRegistry.

    Exposes the same ``generate`` / ``generate_full`` signature as ``BaseProvider`` so
    ``pipeline.py`` can call every provider identically:
    ``generate(system, messages, model, max_tokens, effort, on_progress=...)`` -> ``(text, usage)``.
    """

    name = "worker"
    env_key = ""

    def __init__(
        self,
        *,
        registry: Any = None,
        timeout: float = 1800.0,
        heartbeat_s: float = 15.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)
        self.registry = registry
        self.heartbeat_s = heartbeat_s

    @property
    def available(self) -> bool:
        if self.registry is None:
            return False
        try:
            return int(self.registry.summary().get("workers_healthy") or 0) > 0
        except Exception:  # noqa: BLE001
            return False

    def generate_full(
        self,
        system: str,
        messages: list[dict],
        model: str,
        max_tokens: int | None = None,
        effort: str | None = None,
        on_progress: Callable[[dict], None] | None = None,
        cancel_event=None,
    ) -> ProviderResult:
        del max_tokens  # controlled by remote CLI subscription
        if self.registry is None:
            raise ProviderError(
                "worker provider requires the sculta-gen server (--serve) with connected "
                "'sculta-gen connect' workers"
            )
        res = self.registry.dispatch(
            model,
            messages,
            system=system,
            effort=effort,
            timeout=self.timeout,
            on_progress=on_progress,
            heartbeat_s=self.heartbeat_s,
            cancel_event=cancel_event,
        )
        if isinstance(res, ProviderResult):
            return res
        # tolerate registries/mocks that return the (text, usage) tuple
        text, usage = res
        return ProviderResult(text=text, usage=usage or {})
