"""Native CLI subscription provider (calls cli_backends directly, no HTTP hop)."""
from __future__ import annotations

import threading
import time
from typing import Callable

from ..cli_backends import (
    CLIBackendError,
    CLIRateLimitError,
    available_backends,
    parse_model_spec,
    run_cli_backend,
)
from .base import BaseProvider, JobCanceledError, ProviderError, ProviderResult, RateLimitError


class CLIProvider(BaseProvider):
    name = "cli"
    env_key = "CLI"
    heartbeat_s = 15.0

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 1800.0, max_attempts: int = 1, transport=None,
                 default_backend: str = "codex"):
        super().__init__(api_key=api_key or "", base_url=base_url, timeout=timeout,
                         max_attempts=max_attempts, transport=transport)
        self.default_backend = default_backend

    @property
    def available(self) -> bool:
        return bool(available_backends())

    def generate_full(
        self,
        system: str,
        messages: list[dict],
        model: str,
        max_tokens: int | None = None,
        effort: str | None = None,
        on_progress: Callable[[dict], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        del max_tokens  # controlled by CLI backend subscription
        try:
            parse_model_spec(model, default_backend=self.default_backend)
        except ValueError as e:
            raise ProviderError(f"cli: {e}") from None

        t0 = time.time()
        char_count = 0
        count_lock = threading.Lock()
        stop = threading.Event()

        def _on_chunk(delta: str) -> None:
            nonlocal char_count
            with count_lock:
                char_count += len(delta)

        def _hb() -> None:
            interval = float(self.heartbeat_s)
            if not on_progress or interval <= 0:
                return
            while not stop.wait(interval):
                with count_lock:
                    c = char_count
                try:
                    on_progress({"elapsed_s": round(time.time() - t0, 1), "chars": c})
                except Exception:  # noqa: BLE001
                    pass

        hb_thread = threading.Thread(target=_hb, name="sculta-cli-heartbeat", daemon=True) if on_progress and self.heartbeat_s > 0 else None
        if hb_thread:
            hb_thread.start()
        try:
            res = run_cli_backend(
                model,
                messages,
                system=system,
                effort=effort,
                timeout=self.timeout,
                default_backend=self.default_backend,
                on_chunk=_on_chunk,
                cancel_event=cancel_event,
            )
        except CLIRateLimitError as e:
            raise RateLimitError(str(e), retry_after=e.retry_after) from None
        except CLIBackendError as e:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCanceledError("job canceled") from None
            raise ProviderError(str(e)) from None
        finally:
            stop.set()
            if hb_thread:
                hb_thread.join(timeout=1.0)

        return ProviderResult(
            text=res.text,
            usage=res.usage,
            finish_reason=res.finish_reason,
            response_model=res.model,
        )
