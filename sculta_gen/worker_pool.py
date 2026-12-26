"""Server-side registry and dispatcher for reverse-bridge LLM workers (/ws/worker)."""
from __future__ import annotations

import asyncio
import base64
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .cli_backends import BACKENDS, BACKEND_ALIASES
from .env import env_get
from .providers.base import JobCanceledError, ProviderError, ProviderResult, RateLimitError

WORKER_PROTOCOL_VERSION = 1
DEFAULT_COOLDOWN_S = 900.0
DEFAULT_SLOT_WAIT_S = 1800.0
DEFAULT_WORKER_WAIT_TIMEOUT_S = 180.0
MAX_DISCONNECT_RETRIES = 3


class WorkerUnavailableError(ProviderError):
    """No healthy worker connected, or none reconnected within the grace window."""


def default_worker_wait_timeout_s() -> float:
    raw = env_get("SCULTA_GEN_WORKER_WAIT_TIMEOUT_S", default="")
    if not raw:
        return DEFAULT_WORKER_WAIT_TIMEOUT_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_WORKER_WAIT_TIMEOUT_S


def parse_worker_model_spec(spec: str | None) -> tuple[str | None, str | None]:
    """Parse a worker model string into (wanted_backend, model_override).

    Examples:
        "" / "auto" / "worker" -> (None, None)
        "codex" -> ("codex", None)
        "codex/gpt-5" -> ("codex", "gpt-5")
        "claude-code/sonnet" -> ("claude", "sonnet")
        "auto/o4-mini" -> (None, "o4-mini")
        "o4-mini" -> (None, "o4-mini")
    """
    raw = (spec or "").strip()
    if not raw or raw.lower() in ("auto", "worker"):
        return None, None
    if "/" in raw:
        prefix, rest = raw.split("/", 1)
        p_low = prefix.strip().lower()
        m = rest.strip() or None
        if p_low in ("auto", "worker"):
            return None, m
        if p_low in BACKEND_ALIASES:
            return BACKEND_ALIASES[p_low], m
        return None, raw
    low = raw.lower()
    if low in BACKEND_ALIASES:
        return BACKEND_ALIASES[low], None
    return None, raw


_MIME_BY_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}


def inline_local_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of canonical sculta-gen messages with local image paths inlined.

    ``pipeline.py`` puts images into messages as ``{"type": "image", "path": <server path>}``.
    A remote worker runs on another machine and cannot read the server's filesystem, so each
    such part is converted to an OpenAI-style ``image_url`` data URL, which
    ``cli_backends.extract_prompt_and_images`` decodes into a temp file on the worker.
    Parts that are already portable (text, data URLs, plain strings) are passed through.
    """
    out: list[dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            out.append(msg)
            continue
        parts: list[Any] = []
        for part in msg["content"]:
            if (isinstance(part, dict) and str(part.get("type") or "").lower() == "image"
                    and isinstance(part.get("path"), str)):
                src = part["path"]
                if not os.path.isfile(src):
                    raise ProviderError(f"worker: input image not found on the server: {os.path.basename(src)!r}")
                mime = _MIME_BY_EXT.get(os.path.splitext(src)[1].lower(), "image/png")
                with open(src, "rb") as f:
                    data = base64.b64encode(f.read()).decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}" }})
            else:
                parts.append(part)
        new_msg = dict(msg)
        new_msg["content"] = parts
        out.append(new_msg)
    return out


@dataclass
class _PendingRequest:
    request_id: str
    worker_id: str
    done: threading.Event = field(default_factory=threading.Event)
    on_chunk: Callable[[str], None] | None = None
    text_parts: list[str] = field(default_factory=list)
    char_count: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None
    rate_limited: bool = False
    retry_after: float | None = None
    disconnected: bool = False
    cancelled: bool = False


@dataclass
class WorkerSession:
    worker_id: str
    name: str
    backends: list[str]
    default_backend: str
    default_model: str | None
    concurrency: int
    loop: asyncio.AbstractEventLoop
    send_queue: asyncio.Queue
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    last_dispatch: float = 0.0
    active: int = 0
    completed: int = 0
    failed: int = 0
    rate_limits: int = 0
    cooldown_until: float = 0.0
    cooldown_reason: str | None = None
    closed: bool = False
    version: str | None = None
    in_flight: dict[str, _PendingRequest] = field(default_factory=dict)
    token_id: str | None = None
    token_name: str | None = None
    websocket: Any = None

    def matches(self, wanted_backend: str | None) -> bool:
        if wanted_backend is None:
            return bool(self.backends)
        return wanted_backend in self.backends

    def healthy(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        return not self.closed and self.cooldown_until <= t

    def enqueue_send(self, payload: dict[str, Any]) -> bool:
        if self.closed:
            return False

        def _put() -> None:
            try:
                self.send_queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

        try:
            self.loop.call_soon_threadsafe(_put)
            return True
        except RuntimeError:
            return False

    def public(self, now: float | None = None) -> dict[str, Any]:
        t = time.time() if now is None else now
        rem = max(0, int(round(self.cooldown_until - t))) if self.cooldown_until > t else 0
        return {
            "worker_id": self.worker_id,
            "name": self.name,
            "backends": list(self.backends),
            "default_backend": self.default_backend,
            "default_model": self.default_model,
            "concurrency": self.concurrency,
            "active": self.active,
            "completed": self.completed,
            "failed": self.failed,
            "rate_limits": self.rate_limits,
            "healthy": (not self.closed) and rem == 0,
            "cooldown_until": self.cooldown_until if rem > 0 else None,
            "cooldown_remaining_s": rem,
            "cooldown_reason": self.cooldown_reason if rem > 0 else None,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "version": self.version,
            "token_id": self.token_id,
            "token_name": self.token_name,
        }


def normalize_worker_backends(backends: Any, default_backend: Any = None) -> tuple[list[str], str]:
    raw_list: list[str] = []
    if isinstance(backends, str):
        raw_list = [x.strip() for x in backends.split(",") if x.strip()]
    elif isinstance(backends, (list, tuple)):
        raw_list = [str(x).strip() for x in backends if str(x).strip()]
    norm: list[str] = []
    for b in raw_list:
        low = b.lower()
        if low in BACKEND_ALIASES:
            canon = BACKEND_ALIASES[low]
            if canon not in norm:
                norm.append(canon)
    if not norm:
        if isinstance(default_backend, str) and default_backend.strip().lower() in BACKEND_ALIASES:
            norm = [BACKEND_ALIASES[default_backend.strip().lower()]]
        else:
            raise ValueError(f"worker must declare at least one supported backend ({', '.join(BACKENDS)})")
    def_b = norm[0]
    if isinstance(default_backend, str) and default_backend.strip().lower() in BACKEND_ALIASES:
        cand = BACKEND_ALIASES[default_backend.strip().lower()]
        if cand in norm:
            def_b = cand
    return norm, def_b


class WorkerRegistry:
    """Thread-safe registry tracking outbound-connected WebSocket LLM workers."""

    def __init__(
        self,
        *,
        on_change: Callable[[], None] | None = None,
        scrubber: Callable[[str], str] | None = None,
        default_cooldown_s: float = DEFAULT_COOLDOWN_S,
        slot_wait_s: float = DEFAULT_SLOT_WAIT_S,
        worker_wait_timeout_s: float | None = None,
    ) -> None:
        self._cond = threading.Condition()
        self._workers: dict[str, WorkerSession] = {}
        self._on_change = on_change
        self._scrubber = scrubber or (lambda s: s)
        self._default_cooldown_s = max(1.0, float(default_cooldown_s))
        self._slot_wait_s = max(0.0, float(slot_wait_s))
        if worker_wait_timeout_s is None:
            self._worker_wait_timeout_s = default_worker_wait_timeout_s()
        else:
            self._worker_wait_timeout_s = max(0.0, float(worker_wait_timeout_s))

    def _notify_change(self) -> None:
        cb = self._on_change
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def _clear_expired_cooldowns_locked(self, now: float) -> bool:
        changed = False
        for w in self._workers.values():
            if w.cooldown_until and w.cooldown_until <= now:
                w.cooldown_until = 0.0
                w.cooldown_reason = None
                changed = True
        return changed

    def register(
        self,
        loop: asyncio.AbstractEventLoop,
        send_queue: asyncio.Queue,
        *,
        worker_id: str | None = None,
        name: str | None = None,
        backends: Any = None,
        default_backend: Any = None,
        default_model: str | None = None,
        concurrency: int = 1,
        version: str | None = None,
        token_id: str | None = None,
        token_name: str | None = None,
        websocket: Any = None,
    ) -> WorkerSession:
        norm_backends, def_backend = normalize_worker_backends(backends, default_backend)
        wid = (str(worker_id or "").strip() or uuid.uuid4().hex[:12])[:64]
        wname = self._scrubber((str(name or "").strip() or wid)[:80])
        def_model = (str(default_model).strip()[:120] if default_model else None) or None
        conc = max(1, min(64, int(concurrency or 1)))
        ver = (str(version).strip()[:40] if version else None) or None
        now = time.time()

        session = WorkerSession(
            worker_id=wid,
            name=wname,
            backends=norm_backends,
            default_backend=def_backend,
            default_model=def_model,
            concurrency=conc,
            loop=loop,
            send_queue=send_queue,
            connected_at=now,
            last_seen=now,
            version=ver,
            token_id=token_id,
            token_name=token_name,
            websocket=websocket,
        )
        old_in_flight: list[_PendingRequest] = []
        with self._cond:
            prev = self._workers.get(wid)
            if prev is not None:
                prev.closed = True
                old_in_flight = list(prev.in_flight.values())
                prev.in_flight.clear()
                prev.active = 0
            self._workers[wid] = session
            self._cond.notify_all()
        for pending in old_in_flight:
            pending.disconnected = True
            pending.error = f"worker {wname} reconnected"
            pending.done.set()
        self._notify_change()
        return session

    def unregister(self, worker_id: str, session: WorkerSession | None = None) -> None:
        in_flight: list[_PendingRequest] = []
        removed = False
        with self._cond:
            cur = self._workers.get(worker_id)
            if cur is None:
                return
            if session is not None and cur is not session:
                return
            cur.closed = True
            in_flight = list(cur.in_flight.values())
            cur.in_flight.clear()
            cur.active = 0
            del self._workers[worker_id]
            removed = True
            self._cond.notify_all()
        for pending in in_flight:
            pending.disconnected = True
            pending.error = f"worker {cur.name} disconnected"
            pending.done.set()
        if removed:
            self._notify_change()

    def disconnect_by_token_id(self, token_id: str, *, code: int = 4003, reason: str = "token revoked") -> int:
        """Close every live worker WebSocket authenticated with *token_id*. Returns the count."""
        if not token_id:
            return 0
        with self._cond:
            targets = [w for w in self._workers.values() if not w.closed and w.token_id == token_id]

        async def _close(ws: Any) -> None:
            try:
                await ws.close(code=code, reason=reason)
            except Exception:  # noqa: BLE001
                pass

        count = 0
        for w in targets:
            ws = w.websocket
            if ws is None:
                continue

            def _schedule(ws: Any = ws, loop: Any = w.loop) -> None:
                try:
                    loop.create_task(_close(ws))
                except RuntimeError:
                    pass

            try:
                w.loop.call_soon_threadsafe(_schedule)
                count += 1
            except RuntimeError:
                pass
        return count

    def heartbeat(self, worker_id: str) -> None:
        changed = False
        now = time.time()
        with self._cond:
            w = self._workers.get(worker_id)
            if w is not None and not w.closed:
                w.last_seen = now
                changed = self._clear_expired_cooldowns_locked(now)
        if changed:
            self._notify_change()

    def healthy_capacity(self, backend: str | None = None) -> int:
        """Sum of concurrency of healthy workers, optionally only those matching *backend*.

        Healthy means connected and not in a rate-limit cooldown. Busy workers still
        count: this is total capacity, not free slots.
        """
        now = time.time()
        with self._cond:
            self._clear_expired_cooldowns_locked(now)
            return sum(
                w.concurrency
                for w in self._workers.values()
                if not w.closed and w.cooldown_until <= now and w.matches(backend)
            )

    def list_workers(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._cond:
            self._clear_expired_cooldowns_locked(now)
            workers = [w.public(now) for w in self._workers.values() if not w.closed]
        workers.sort(key=lambda d: (d.get("connected_at") or 0, d.get("name") or ""))
        return workers

    def summary(self) -> dict[str, Any]:
        now = time.time()
        with self._cond:
            self._clear_expired_cooldowns_locked(now)
            active_list = [w for w in self._workers.values() if not w.closed]
            online = len(active_list)
            healthy = sum(1 for w in active_list if w.cooldown_until <= now)
            backends = sorted({b for w in active_list for b in w.backends})
            healthy_backends = sorted({b for w in active_list if w.cooldown_until <= now for b in w.backends})
            total_slots = sum(w.concurrency for w in active_list)
            active_slots = sum(w.active for w in active_list)
        return {
            "workers_online": online,
            "workers_healthy": healthy,
            "backends_available": backends,
            "backends_healthy": healthy_backends,
            "total_slots": total_slots,
            "active_slots": active_slots,
        }

    def handle_message(self, worker_id: str, msg: dict[str, Any]) -> None:
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        now = time.time()
        if mtype == "ping":
            with self._cond:
                w = self._workers.get(worker_id)
                if w is not None and not w.closed:
                    w.last_seen = now
                    w.enqueue_send({"type": "pong", "ts": now})
            return
        if mtype == "pong":
            self.heartbeat(worker_id)
            return

        req_id = msg.get("request_id")
        if not req_id:
            return

        on_chunk: Callable[[str], None] | None = None
        delta: str = ""
        pending: _PendingRequest | None = None

        with self._cond:
            w = self._workers.get(worker_id)
            if w is None or w.closed:
                return
            w.last_seen = now
            pending = w.in_flight.get(str(req_id))
            if pending is None:
                return
            if mtype == "llm_chunk":
                delta = str(msg.get("delta") or "")
                if delta:
                    pending.text_parts.append(delta)
                    pending.char_count += len(delta)
                    on_chunk = pending.on_chunk
            elif mtype == "llm_result":
                pending.result = msg
                pending.done.set()
            elif mtype == "llm_error":
                pending.error = self._scrubber(str(msg.get("error") or "worker error"))[:1000]
                pending.rate_limited = bool(msg.get("rate_limited"))
                ra = msg.get("retry_after")
                try:
                    pending.retry_after = float(ra) if ra is not None else None
                except (TypeError, ValueError):
                    pending.retry_after = None
                pending.done.set()

        if on_chunk and delta:
            try:
                on_chunk(delta)
            except Exception:  # noqa: BLE001
                pass

    def _pick_locked(
        self,
        wanted_backend: str | None,
        exclude: set[str],
        now: float,
    ) -> tuple[WorkerSession | None, bool, float | None]:
        candidates: list[WorkerSession] = []
        busy_healthy = False
        min_cd: float | None = None
        for w in self._workers.values():
            if w.closed or w.worker_id in exclude or not w.matches(wanted_backend):
                continue
            if w.cooldown_until > now:
                rem = w.cooldown_until - now
                min_cd = rem if min_cd is None else min(min_cd, rem)
                continue
            if w.active < w.concurrency:
                candidates.append(w)
            else:
                busy_healthy = True
        if not candidates:
            return None, busy_healthy, min_cd
        candidates.sort(key=lambda w: (w.active / max(1, w.concurrency), w.active, w.last_dispatch, w.connected_at))
        return candidates[0], False, min_cd

    def _acquire_worker(
        self,
        wanted_backend: str | None,
        exclude: set[str],
        deadline: float | None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[WorkerSession | None, float | None]:
        """Wait for a free slot on a healthy matching worker.

        While matching healthy workers are connected but busy, keep waiting: a busy
        worker is not an unavailable worker. ``deadline`` (explicit slot-wait cap)
        bounds that wait when given; ``None`` means wait until a slot frees or every
        matching healthy worker disconnects / goes on cooldown.
        """
        with self._cond:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return None, None
                now = time.time()
                self._clear_expired_cooldowns_locked(now)
                chosen, busy_healthy, min_cd = self._pick_locked(wanted_backend, exclude, now)
                if chosen is not None:
                    chosen.active += 1
                    chosen.last_dispatch = now
                    return chosen, None
                if not busy_healthy or (deadline is not None and now >= deadline):
                    return None, min_cd
                step = 0.25 if deadline is None else min(0.25, max(0.05, deadline - now))
                if cancel_event is not None:
                    step = min(step, 0.1)
                self._cond.wait(timeout=step)

    def _matching_state_locked(
        self,
        wanted_backend: str | None,
        exclude: set[str],
        now: float,
    ) -> tuple[bool, bool]:
        """Return (busy_healthy, connected_matching) for workers matching *wanted_backend*."""
        busy_healthy = False
        connected = False
        for w in self._workers.values():
            if w.closed or not w.matches(wanted_backend):
                continue
            connected = True
            if w.worker_id in exclude:
                continue
            if w.cooldown_until > now:
                continue
            if w.active >= w.concurrency:
                busy_healthy = True
        return busy_healthy, connected

    def _wait_for_reconnect(
        self,
        wanted_backend: str | None,
        exclude: set[str],
        timeout_s: float,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Wait up to *timeout_s* for a matching worker to become usable.

        Returns True if a free healthy worker, a busy healthy worker, or a
        rate-limited matching worker is present before the deadline.
        """
        if timeout_s <= 0:
            return False
        deadline = time.time() + timeout_s
        with self._cond:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCanceledError("job canceled")
                now = time.time()
                self._clear_expired_cooldowns_locked(now)
                chosen, busy_healthy, min_cd = self._pick_locked(wanted_backend, exclude, now)
                if chosen is not None or busy_healthy or min_cd is not None:
                    return True
                if now >= deadline:
                    return False
                step = min(0.25, max(0.01, deadline - now))
                if cancel_event is not None:
                    step = min(step, 0.1)
                self._cond.wait(timeout=step)

    def dispatch(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        effort: str | None = None,
        timeout: float = 1800.0,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        heartbeat_s: float = 15.0,
        slot_wait_s: float | None = None,
        wait_timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        """Dispatch an LLM request to a matching healthy worker with per-worker 429 failover."""
        wanted_backend, model_override = parse_worker_model_spec(model)
        # Only an explicit per-call slot_wait_s caps how long we queue behind busy
        # healthy workers. By default a job waits for a free slot for as long as at
        # least one healthy matching worker stays connected (the reconnect grace
        # window applies only when no healthy matching worker is connected).
        wait_deadline = None if slot_wait_s is None else time.time() + max(0.0, float(slot_wait_s))
        tried: set[str] = set()
        last_rl_err: RateLimitError | None = None
        last_err: ProviderError | None = None
        disconnect_retries = 0
        attempts = 0  # worker attempts started for this request (for failover log lines)

        def _note(message: str) -> None:
            if on_progress is None:
                return
            try:
                on_progress({"message": message})
            except Exception:  # noqa: BLE001
                pass

        def _attempt_progress() -> tuple[int, float]:
            try:
                chars = int(pending.char_count)
            except Exception:  # noqa: BLE001
                chars = 0
            return chars, round(time.time() - t0, 1)

        grace = (
            self._worker_wait_timeout_s
            if wait_timeout_s is None
            else max(0.0, float(wait_timeout_s))
        )

        def _unavailable() -> WorkerUnavailableError:
            backend_label = wanted_backend or "any"
            detail = f": {last_err}" if last_err is not None else ""
            return WorkerUnavailableError(
                f"no healthy worker connected for backend {backend_label!r}"
                f" within {grace:g}s grace window{detail}; "
                "ask a worker host to run 'sculta-gen connect'"
            )

        def _canceled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        stop_watch = threading.Event()
        if cancel_event is not None:
            # Wake condition waits promptly when the job is canceled.
            def _cancel_notifier() -> None:
                while not stop_watch.is_set():
                    if cancel_event.wait(0.1):
                        with self._cond:
                            self._cond.notify_all()
                        return
            threading.Thread(target=_cancel_notifier, name="sculta-worker-cancel", daemon=True).start()
        try:
            return self._dispatch_loop(
                model, messages, system=system, effort=effort, timeout=timeout, on_progress=on_progress,
                heartbeat_s=heartbeat_s, slot_wait_s=slot_wait_s, wait_timeout_s=wait_timeout_s,
                cancel_event=cancel_event,
            )
        finally:
            stop_watch.set()

    def _dispatch_loop(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        system: str | None,
        effort: str | None,
        timeout: float,
        on_progress: Callable[[dict[str, Any]], None] | None,
        heartbeat_s: float,
        slot_wait_s: float | None,
        wait_timeout_s: float | None,
        cancel_event: threading.Event | None,
    ) -> ProviderResult:
        wanted_backend, model_override = parse_worker_model_spec(model)
        wait_deadline = None if slot_wait_s is None else time.time() + max(0.0, float(slot_wait_s))
        tried: set[str] = set()
        last_rl_err: RateLimitError | None = None
        last_err: ProviderError | None = None
        disconnect_retries = 0
        attempts = 0

        def _note(message: str) -> None:
            if on_progress is None:
                return
            try:
                on_progress({"message": message})
            except Exception:  # noqa: BLE001
                pass

        pending: _PendingRequest | None = None

        def _attempt_progress() -> tuple[int, float]:
            try:
                chars = int(pending.char_count) if pending is not None else 0
            except Exception:  # noqa: BLE001
                chars = 0
            return chars, round(time.time() - t0, 1)

        grace = (
            self._worker_wait_timeout_s
            if wait_timeout_s is None
            else max(0.0, float(wait_timeout_s))
        )

        def _unavailable() -> WorkerUnavailableError:
            backend_label = wanted_backend or "any"
            detail = f": {last_err}" if last_err is not None else ""
            return WorkerUnavailableError(
                f"no healthy worker connected for backend {backend_label!r}"
                f" within {grace:g}s grace window{detail}; "
                "ask a worker host to run 'sculta-gen connect'"
            )

        def _canceled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        t0 = time.time()
        while True:
            if _canceled():
                raise JobCanceledError("job canceled")
            worker, min_cd = self._acquire_worker(wanted_backend, tried, wait_deadline, cancel_event)
            if _canceled():
                if worker is not None:
                    with self._cond:
                        worker.active = max(0, worker.active - 1)
                        self._cond.notify_all()
                    self._notify_change()
                raise JobCanceledError("job canceled")
            if worker is None:
                if last_rl_err is not None:
                    cd = min_cd if min_cd is not None else last_rl_err.retry_after
                    raise RateLimitError(str(last_rl_err), retry_after=cd) from None
                if min_cd is not None:
                    backend_label = wanted_backend or "any"
                    raise RateLimitError(
                        f"all connected workers for backend {backend_label!r} are on rate-limit cooldown "
                        f"(retry in ~{int(max(1, round(min_cd)))}s)",
                        retry_after=min_cd,
                    )
                with self._cond:
                    busy_healthy, _connected = self._matching_state_locked(
                        wanted_backend, tried, time.time()
                    )
                if busy_healthy:
                    # Matching workers stayed busy until the slot-wait deadline.
                    if last_err is not None:
                        raise last_err
                    backend_label = wanted_backend or "any"
                    raise ProviderError(
                        f"no healthy worker connected for backend {backend_label!r}; "
                        "ask a worker host to run 'sculta-gen connect'"
                    )
                if disconnect_retries > MAX_DISCONNECT_RETRIES:
                    raise _unavailable()
                if self._wait_for_reconnect(wanted_backend, tried, grace, cancel_event):
                    continue
                raise _unavailable()

            self._notify_change()

            if wanted_backend and model_override:
                outgoing_model = f"{wanted_backend}/{model_override}"
            elif wanted_backend:
                outgoing_model = wanted_backend
            elif model_override:
                outgoing_model = model_override
            elif worker.default_model:
                if "/" in worker.default_model:
                    outgoing_model = worker.default_model
                else:
                    outgoing_model = f"{worker.default_backend}/{worker.default_model}"
            else:
                outgoing_model = worker.default_backend

            if attempts > 0:
                _note(f"retrying on worker {worker.name} (attempt {attempts + 1})")
            attempts += 1
            req_id = uuid.uuid4().hex
            pending = _PendingRequest(request_id=req_id, worker_id=worker.worker_id)
            with self._cond:
                if worker.closed:
                    worker.active = max(0, worker.active - 1)
                    self._cond.notify_all()
                    # Do not exclude this id: the same worker may reconnect with it.
                    disconnect_retries += 1
                    last_err = ProviderError(f"worker {worker.name} disconnected")
                    _note(f"worker {worker.name} disconnected after 0 chars (0.0s); retrying on another worker...")
                    self._notify_change()
                    continue
                worker.in_flight[req_id] = pending

            try:
                wire_messages = inline_local_images(messages)
            except ProviderError as e:
                with self._cond:
                    worker.in_flight.pop(req_id, None)
                    worker.active = max(0, worker.active - 1)
                    self._cond.notify_all()
                self._notify_change()
                raise e

            payload = {
                "type": "llm_request",
                "request_id": req_id,
                "model": outgoing_model,
                "system": system or "",
                "messages": wire_messages,
                "effort": effort,
                "timeout": float(timeout),
            }
            if not worker.enqueue_send(payload):
                with self._cond:
                    worker.in_flight.pop(req_id, None)
                    worker.active = max(0, worker.active - 1)
                    self._cond.notify_all()
                tried.add(worker.worker_id)
                last_err = ProviderError(f"worker {worker.name} failed to accept request")
                _note(f"worker {worker.name} failed to accept the request after 0 chars (0.0s); "
                      "retrying on another worker...")
                self._notify_change()
                continue

            t0 = time.time()
            req_deadline = t0 + max(1.0, float(timeout or 1800.0))
            next_hb = (t0 + float(heartbeat_s)) if (on_progress and heartbeat_s > 0) else float("inf")
            timed_out = False

            while not pending.done.is_set():
                if _canceled():
                    worker.enqueue_send({"type": "cancel", "req_id": req_id})
                    with self._cond:
                        worker.in_flight.pop(req_id, None)
                        if not worker.closed:
                            worker.active = max(0, worker.active - 1)
                        self._cond.notify_all()
                    self._notify_change()
                    raise JobCanceledError("job canceled")
                now = time.time()
                if now >= req_deadline:
                    timed_out = True
                    worker.enqueue_send({"type": "llm_cancel", "request_id": req_id})
                    break
                step = min(0.25, max(0.05, req_deadline - now))
                if cancel_event is not None:
                    step = min(step, 0.1)
                if next_hb != float("inf"):
                    step = min(step, max(0.05, next_hb - now))
                if pending.done.wait(timeout=step):
                    break
                now = time.time()
                if on_progress and now >= next_hb:
                    with self._cond:
                        chars = pending.char_count
                    try:
                        on_progress({"elapsed_s": round(now - t0, 1), "chars": chars})
                    except Exception:  # noqa: BLE001
                        pass
                    next_hb = now + float(heartbeat_s)

            if timed_out:
                with self._cond:
                    worker.in_flight.pop(req_id, None)
                    worker.active = max(0, worker.active - 1)
                    worker.failed += 1
                    self._cond.notify_all()
                self._notify_change()
                raise ProviderError(f"worker {worker.name} timed out after {timeout}s")

            if pending.disconnected:
                with self._cond:
                    worker.in_flight.pop(req_id, None)
                    if worker.active > 0 and not worker.closed:
                        worker.active -= 1
                    self._cond.notify_all()
                # The worker is gone; a reconnect may reuse the same worker_id.
                tried.discard(worker.worker_id)
                disconnect_retries += 1
                last_err = ProviderError(pending.error or f"worker {worker.name} disconnected")
                chars, el = _attempt_progress()
                _note(f"worker {worker.name} disconnected after {chars} chars ({el}s); "
                      "retrying on another worker...")
                self._notify_change()
                continue

            if pending.rate_limited:
                cd = (
                    float(pending.retry_after)
                    if pending.retry_after is not None and pending.retry_after > 0
                    else self._default_cooldown_s
                )
                reason = self._scrubber(pending.error or "rate limited")[:300]
                with self._cond:
                    worker.in_flight.pop(req_id, None)
                    worker.active = max(0, worker.active - 1)
                    worker.rate_limits += 1
                    worker.cooldown_until = time.time() + cd
                    worker.cooldown_reason = reason
                    self._cond.notify_all()
                tried.add(worker.worker_id)
                last_rl_err = RateLimitError(
                    f"worker {worker.name}: {reason}",
                    retry_after=cd,
                )
                chars, el = _attempt_progress()
                _note(f"worker {worker.name} rate limited after {chars} chars ({el}s); "
                      "retrying on another worker...")
                self._notify_change()
                continue

            if pending.error is not None:
                with self._cond:
                    worker.in_flight.pop(req_id, None)
                    worker.active = max(0, worker.active - 1)
                    worker.failed += 1
                    self._cond.notify_all()
                self._notify_change()
                raise ProviderError(f"worker {worker.name}: {pending.error}")

            res = pending.result or {}
            text = str(res.get("text") or "")
            if not text and pending.text_parts:
                text = "".join(pending.text_parts)
            usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
            if "elapsed_s" not in usage:
                usage["elapsed_s"] = round(time.time() - t0, 2)
            resp_model = str(res.get("response_model") or outgoing_model)
            finish_reason = res.get("finish_reason") or "stop"
            with self._cond:
                worker.in_flight.pop(req_id, None)
                worker.active = max(0, worker.active - 1)
                worker.completed += 1
                self._cond.notify_all()
            self._notify_change()
            return ProviderResult(
                text=text,
                usage=usage,
                finish_reason=finish_reason,
                response_model=resp_model,
            )
