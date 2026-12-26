"""Provider interface and shared HTTP/SSE helpers."""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

import httpx


class ProviderError(RuntimeError):
    """Raised when a provider call fails (after retries)."""


class JobCanceledError(Exception):
    """Raised when the owning job was canceled by the user (POST /jobs/{id}/cancel)."""


class RateLimitError(ProviderError):
    """Raised when a provider returns HTTP 429 or reports quota/rate-limit exhaustion."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class ProviderResult:
    text: str
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = None
    response_model: str | None = None


def b64_file(path: str) -> str:
    import base64
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def iter_sse(lines: Iterable[str | bytes]) -> Iterator[tuple[str | None, str]]:
    """Yield (event, data) pairs from an SSE byte/str line stream."""
    ev: str | None = None
    data: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
        line = line.rstrip("\r\n")
        if line == "":
            if data:
                yield ev, "\n".join(data)
            ev, data = None, []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            ev = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data:
        yield ev, "\n".join(data)


def _delta_chars(line: str | bytes) -> int:
    """Best-effort count of generated characters (text + thinking) carried by one SSE line."""
    s = line.decode("utf-8", errors="replace") if isinstance(line, (bytes, bytearray)) else line
    s = s.strip()
    if not s.startswith("data:"):
        return 0
    payload = s[5:].strip()
    if not payload or payload == "[DONE]" or payload[0] != "{":
        return 0
    try:
        d = json.loads(payload)
    except json.JSONDecodeError:
        return 0
    n = 0
    if not isinstance(d, dict):
        return 0
    for c in d.get("choices") or []:  # OpenAI
        delta = (c or {}).get("delta") or {}
        for k in ("content", "reasoning_content", "reasoning"):
            if isinstance(delta.get(k), str):
                n += len(delta[k])
    dl = d.get("delta")  # Anthropic
    if isinstance(dl, dict):
        for k in ("text", "thinking"):
            if isinstance(dl.get(k), str):
                n += len(dl[k])
    for cand in d.get("candidates") or []:  # Gemini
        for p in ((cand or {}).get("content") or {}).get("parts") or []:
            if isinstance((p or {}).get("text"), str):
                n += len(p["text"])
    return n


class _Heartbeat:
    """Calls on_progress({"elapsed_s", "chars"}) every `interval` seconds while a stream is open.

    Runs in a daemon thread so it keeps ticking even while the model is silent (e.g. reasoning
    before the first output token). Never raises into the request.
    """

    def __init__(self, on_progress: Callable[[dict], None] | None, interval: float):
        self.on_progress = on_progress
        self.interval = interval
        self.chars = 0
        self.t0 = time.time()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.on_progress or self.interval <= 0:
            return
        self._thread = threading.Thread(target=self._run, name="sculta-gen-heartbeat", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.on_progress({"elapsed_s": round(time.time() - self.t0, 1), "chars": self.chars})
            except Exception:  # noqa: BLE001
                pass

    def wrap(self, lines: Iterable[str | bytes]) -> Iterator[str | bytes]:
        for line in lines:
            if self.on_progress:
                self.chars += _delta_chars(line)
            yield line

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


class BaseProvider:
    name = "base"
    env_key = ""
    default_max_tokens = 64000
    retry_statuses = (408, 429, 500, 502, 503, 504, 529)
    heartbeat_s = 15.0  # progress callback interval while streaming (0 disables)

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 1800.0, max_attempts: int = 4, transport: httpx.BaseTransport | None = None):
        self.api_key = api_key if api_key is not None else os.environ.get(self.env_key, "")
        self.base_url = base_url
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.transport = transport

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    # -- to implement -----------------------------------------------------
    def build_request(self, system: str, messages: list[dict], model: str,
                      max_tokens: int | None, effort: str | None) -> tuple[str, dict, dict]:
        """Return (url, headers, json_body)."""
        raise NotImplementedError

    def parse_stream(self, lines: Iterable[str | bytes]) -> ProviderResult:
        raise NotImplementedError

    # -- common -----------------------------------------------------------
    def generate(self, system: str, messages: list[dict], model: str,
                 max_tokens: int | None = None, effort: str | None = None,
                 on_progress: Callable[[dict], None] | None = None,
                 cancel_event: threading.Event | None = None) -> tuple[str, dict]:
        res = self.generate_full(system, messages, model, max_tokens, effort, on_progress=on_progress,
                                 cancel_event=cancel_event)
        return res.text, res.usage

    def generate_full(self, system: str, messages: list[dict], model: str,
                      max_tokens: int | None = None, effort: str | None = None,
                      on_progress: Callable[[dict], None] | None = None,
                      cancel_event: threading.Event | None = None) -> ProviderResult:
        if not self.api_key:
            raise ProviderError(f"{self.name}: {self.env_key} is not set")
        url, headers, body = self.build_request(system, messages, model, max_tokens, effort)
        last_err = ""

        def _check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCanceledError("job canceled")

        for attempt in range(1, self.max_attempts + 1):
            _check_cancel()
            t0 = time.time()
            watcher_stop = threading.Event()
            try:
                with httpx.Client(timeout=httpx.Timeout(self.timeout, connect=30.0), transport=self.transport) as client:
                    if cancel_event is not None:
                        # Closing the client from a watcher unblocks a stream that is waiting for the next chunk.
                        def _watch(cl=client) -> None:
                            while not watcher_stop.wait(0.1):
                                if cancel_event.is_set():
                                    try:
                                        cl.close()
                                    except Exception:  # noqa: BLE001
                                        pass
                                    return
                        threading.Thread(target=_watch, name="sculta-gen-cancel", daemon=True).start()
                    with client.stream("POST", url, headers=headers, json=body) as r:
                        if r.status_code != 200:
                            err = r.read().decode("utf-8", errors="replace")[:1500]
                            last_err = f"HTTP {r.status_code}: {self._scrub(err)}"
                            if r.status_code in self.retry_statuses and attempt < self.max_attempts:
                                if cancel_event is not None:
                                    if cancel_event.wait(min(60, 10 * attempt)):
                                        raise JobCanceledError("job canceled")
                                else:
                                    time.sleep(min(60, 10 * attempt))
                                continue
                            if r.status_code == 429:
                                ra = None
                                ra_hdr = r.headers.get("retry-after")
                                if ra_hdr:
                                    try:
                                        ra = float(ra_hdr)
                                    except ValueError:
                                        ra = None
                                raise RateLimitError(f"{self.name}: {last_err}", retry_after=ra)
                            raise ProviderError(f"{self.name}: {last_err}")
                        hb = _Heartbeat(on_progress, float(self.heartbeat_s))
                        hb.start()
                        try:
                            lines = hb.wrap(r.iter_lines())
                            if cancel_event is not None:
                                lines = _cancel_checked(lines, cancel_event)
                            res = self.parse_stream(lines)
                        except JobCanceledError:
                            raise
                        except ProviderError as e:
                            _check_cancel()
                            # stream error payloads come from the provider; never let a key echo through
                            raise ProviderError(self._scrub(str(e))) from None
                        finally:
                            hb.stop()
                _check_cancel()
                res.usage["elapsed_s"] = round(time.time() - t0, 2)
                res.usage["attempts"] = attempt
                return res
            except (httpx.TransportError, ConnectionError, RuntimeError) as e:
                _check_cancel()
                if isinstance(e, RuntimeError):
                    raise
                last_err = f"{type(e).__name__}: {self._scrub(str(e))[:500]}"
                if attempt < self.max_attempts:
                    if cancel_event is not None:
                        if cancel_event.wait(min(60, 10 * attempt)):
                            raise JobCanceledError("job canceled")
                    else:
                        time.sleep(min(60, 10 * attempt))
                    continue
                raise ProviderError(f"{self.name}: {last_err}") from None
            finally:
                watcher_stop.set()
        raise ProviderError(f"{self.name}: {last_err}")

    def _scrub(self, s: str) -> str:
        return s.replace(self.api_key, "[REDACTED]") if self.api_key else s


def _cancel_checked(lines: Iterable[str | bytes], cancel_event: threading.Event) -> Iterator[str | bytes]:
    """Yield stream lines, raising JobCanceledError as soon as the job is canceled."""
    for line in lines:
        if cancel_event.is_set():
            raise JobCanceledError("job canceled")
        yield line
    if cancel_event.is_set():
        raise JobCanceledError("job canceled")


def _json(payload: str) -> dict:
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        return {}
