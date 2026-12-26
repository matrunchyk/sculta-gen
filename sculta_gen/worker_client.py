"""Outbound WebSocket pull-worker client ('sculta-gen connect')."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import socket
import threading
import time
import uuid
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

from . import __version__
from .cli_backends import (
    BACKENDS,
    CLIBackendError,
    CLIRateLimitError,
    CLIResult,
    detect_backends,
    normalize_backend,
    run_cli_backend,
)
from .env import env_get
from .worker_pool import WORKER_PROTOCOL_VERSION

_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_AUTH_RE = re.compile(r"(?i)\b(authorization|x-api-key|token)\b(\s*[:=]\s*)([^\s,;'\"}]+)")


def _scrub(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    s = str(text)
    for sec in extra_secrets:
        if sec and len(sec) >= 4 and sec in s:
            s = s.replace(sec, "[REDACTED]")
    s = _BEARER_RE.sub(lambda m: m.group(1) + " [REDACTED]", s)
    s = _AUTH_RE.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", s)
    return s


def build_worker_ws_url(server_url: str) -> str:
    """Convert an HTTP(S) or WS(S) server URL into <ws|wss>://host[:port][prefix]/ws/worker."""
    raw = (server_url or "").strip()
    if not raw:
        raise ValueError("server URL is required")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        ws_scheme = "ws"
    elif scheme == "https":
        ws_scheme = "wss"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        raise ValueError(f"unsupported server URL scheme {parsed.scheme!r}; use http://, https://, ws://, or wss://")
    if not parsed.netloc:
        raise ValueError("server URL must include a hostname")
    path = parsed.path.rstrip("/")
    if not path.endswith("/ws/worker"):
        path = f"{path}/ws/worker" if path else "/ws/worker"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunparse((ws_scheme, host, path, "", "", ""))


def resolve_worker_backends(
    *,
    backend: str = "auto",
    backends_csv: str | None = None,
    detector: Callable[[], dict[str, dict[str, Any]]] | None = None,
) -> tuple[list[str], str]:
    """Resolve allowed installed CLI backends and default backend."""
    det = detector or detect_backends
    info = det()
    installed = [b for b in BACKENDS if (info.get(b) or {}).get("available")]

    if backends_csv and backends_csv.strip():
        requested: list[str] = []
        for item in backends_csv.split(","):
            name = item.strip()
            if not name:
                continue
            canon = normalize_backend(name)
            if canon not in requested:
                requested.append(canon)
        chosen = [b for b in requested if b in installed]
        if not chosen:
            raise RuntimeError(
                f"none of the requested CLI backends {requested} are installed on PATH "
                f"(detected: {installed or 'none'})"
            )
        def_b = chosen[0]
        if backend and backend.strip().lower() != "auto":
            cand = normalize_backend(backend)
            if cand in chosen:
                def_b = cand
        return chosen, def_b

    req = (backend or "auto").strip().lower()
    if req == "auto":
        if not installed:
            raise RuntimeError(
                "no supported CLI backend (codex, claude, agent) found on PATH; "
                "install one and sign in first"
            )
        return installed, installed[0]

    canon = normalize_backend(req)
    if canon not in installed:
        raise RuntimeError(
            f"CLI backend {canon!r} is not installed on PATH (detected: {installed or 'none'})"
        )
    return [canon], canon


def _ws_header_kwarg(connect_fn: Any, headers: dict[str, str]) -> dict[str, Any]:
    """Return additional_headers (websockets>=13) or extra_headers (<13)."""
    try:
        params = inspect.signature(connect_fn).parameters
        if "additional_headers" in params:
            return {"additional_headers": headers}
        if "extra_headers" in params:
            return {"extra_headers": headers}
    except (TypeError, ValueError):
        pass
    return {"additional_headers": headers}


def _ws_close_code(exc_or_ws: Any) -> int | None:
    rcvd = getattr(exc_or_ws, "rcvd", None)
    if rcvd is not None and getattr(rcvd, "code", None) is not None:
        return getattr(rcvd, "code", None)
    code = getattr(exc_or_ws, "code", None)
    if isinstance(code, int):
        return code
    code = getattr(exc_or_ws, "close_code", None)
    return code if isinstance(code, int) else None


def _is_auth_failure(exc: BaseException) -> bool:
    rcvd = getattr(exc, "rcvd", None)
    if rcvd is not None:
        if getattr(rcvd, "code", None) == 1008:
            return True
    elif getattr(exc, "code", None) == 1008:
        return True
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) or getattr(exc, "status_code", None)
    if status in (401, 403):
        return True
    msg = str(exc).lower()
    return "http 401" in msg or "http 403" in msg or "unauthorized" in msg


async def run_worker_client(
    server_url: str,
    *,
    token: str | None = None,
    backend: str = "auto",
    backends_csv: str | None = None,
    name: str | None = None,
    default_model: str | None = None,
    concurrency: int = 1,
    timeout: float = 1800.0,
    heartbeat_s: float = 20.0,
    worker_id: str | None = None,
    backend_runner: Callable[..., CLIResult] | None = None,
    backend_detector: Callable[[], dict[str, dict[str, Any]]] | None = None,
    log: Callable[[str], None] | None = None,
    stop_event: asyncio.Event | None = None,
    max_reconnects: int | None = None,
) -> int:
    """Connect outbound to sculta-gen /ws/worker and execute LLM jobs with local CLI tools."""
    import websockets

    auth_token = (token if token is not None else env_get("SCULTA_GEN_AUTH_TOKEN")).strip()
    secrets = (auth_token,) if auth_token else ()
    emit = log or (lambda s: print(s, flush=True))

    def _log(msg: str) -> None:
        emit(_scrub(msg, secrets))

    ws_url = build_worker_ws_url(server_url)
    allowed_backends, def_backend = resolve_worker_backends(
        backend=backend,
        backends_csv=backends_csv,
        detector=backend_detector,
    )
    wid = (worker_id or "").strip() or uuid.uuid4().hex[:12]
    wname = (name or "").strip() or socket.gethostname() or f"worker-{wid[:6]}"
    conc = max(1, int(concurrency or 1))
    runner = backend_runner or run_cli_backend

    headers: dict[str, str] = {}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    delay = 1.0
    attempts = 0
    _log(
        f"[worker] starting name={wname} id={wid} backends={','.join(allowed_backends)} "
        f"default={def_backend} concurrency={conc} server={ws_url}"
    )

    while True:
        if stop_event and stop_event.is_set():
            _log("[worker] stopped")
            return 0
        attempts += 1
        closed_code = None
        try:
            connect_kwargs: dict[str, Any] = {
                "ping_interval": heartbeat_s if heartbeat_s > 0 else None,
                "ping_timeout": max(20.0, heartbeat_s * 2) if heartbeat_s > 0 else None,
                "max_size": 64 * 1024 * 1024,
            }
            if headers:
                connect_kwargs.update(_ws_header_kwarg(websockets.connect, headers))

            async with websockets.connect(ws_url, **connect_kwargs) as ws:
                delay = 1.0
                closed_code = None
                reg = {
                    "type": "register",
                    "worker_id": wid,
                    "name": wname,
                    "backends": allowed_backends,
                    "default_backend": def_backend,
                    "default_model": default_model or None,
                    "concurrency": conc,
                    "version": __version__,
                    "protocol_version": WORKER_PROTOCOL_VERSION,
                }
                await ws.send(json.dumps(reg))
                ack_raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                ack = json.loads(ack_raw)
                if ack.get("type") != "registered":
                    detail = ack.get("error") or ack.get("detail") or "unexpected server response"
                    if "auth" in str(detail).lower() or "token" in str(detail).lower():
                        _log(f"[worker] authentication failed: {detail}")
                        return 2
                    raise RuntimeError(f"registration rejected: {detail}")

                _log(
                    f"[worker] connected to {ws_url} as {wname} "
                    f"(server=v{ack.get('server_version', '?')}, backends={','.join(allowed_backends)})"
                )

                loop = asyncio.get_running_loop()
                send_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
                sem = asyncio.Semaphore(conc)
                cancels: dict[str, threading.Event] = {}
                tasks: set[asyncio.Task[Any]] = set()

                def _enqueue(obj: dict[str, Any]) -> None:
                    try:
                        send_q.put_nowait(obj)
                    except asyncio.QueueFull:
                        pass

                async def _writer() -> None:
                    while True:
                        item = await send_q.get()
                        if item is None:
                            return
                        await ws.send(json.dumps(item))

                async def _handle_request(msg: dict[str, Any]) -> None:
                    req_id = str(msg.get("request_id") or "")
                    if not req_id:
                        return
                    cancel_ev = threading.Event()
                    cancels[req_id] = cancel_ev
                    req_model = str(msg.get("model") or def_backend)
                    req_system = msg.get("system") or None
                    req_messages = msg.get("messages") or []
                    req_effort = msg.get("effort") or None
                    req_timeout = float(msg.get("timeout") or timeout)
                    t0 = time.time()
                    try:
                        async with sem:
                            if cancel_ev.is_set():
                                return
                            _log(f"[worker] start req={req_id[:8]} model={req_model}")

                            def _on_chunk(delta: str) -> None:
                                if delta and not cancel_ev.is_set():
                                    loop.call_soon_threadsafe(
                                        _enqueue,
                                        {"type": "llm_chunk", "request_id": req_id, "delta": delta},
                                    )

                            def _invoke() -> CLIResult:
                                try:
                                    return runner(
                                        req_model,
                                        req_messages,
                                        system=req_system,
                                        effort=req_effort,
                                        timeout=req_timeout,
                                        default_backend=def_backend,
                                        on_chunk=_on_chunk,
                                        cancel_event=cancel_ev,
                                    )
                                except TypeError as te:
                                    if "cancel_event" not in str(te):
                                        raise
                                    return runner(
                                        req_model,
                                        req_messages,
                                        system=req_system,
                                        effort=req_effort,
                                        timeout=req_timeout,
                                        default_backend=def_backend,
                                        on_chunk=_on_chunk,
                                    )

                            res = await asyncio.to_thread(_invoke)
                            if cancel_ev.is_set():
                                return
                            elapsed = round(time.time() - t0, 1)
                            _log(f"[worker] done req={req_id[:8]} model={res.model} chars={len(res.text)} elapsed={elapsed}s")
                            _enqueue({
                                "type": "llm_result",
                                "request_id": req_id,
                                "text": res.text,
                                "usage": res.usage,
                                "finish_reason": res.finish_reason,
                                "response_model": res.model,
                            })
                    except CLIRateLimitError as e:
                        if cancel_ev.is_set():
                            return
                        ra = e.retry_after
                        _log(
                            f"[worker] rate-limited req={req_id[:8]} backend={e.backend or def_backend} "
                            f"retry_after={int(round(ra)) if ra is not None else 'default'}s"
                        )
                        _enqueue({
                            "type": "llm_error",
                            "request_id": req_id,
                            "error": _scrub(str(e), secrets)[:800],
                            "rate_limited": True,
                            "retry_after": ra,
                        })
                    except CLIBackendError as e:
                        if cancel_ev.is_set():
                            return
                        _log(f"[worker] error req={req_id[:8]}: {e}")
                        _enqueue({
                            "type": "llm_error",
                            "request_id": req_id,
                            "error": _scrub(str(e), secrets)[:800],
                            "rate_limited": False,
                            "retry_after": None,
                        })
                    except Exception as e:  # noqa: BLE001
                        if cancel_ev.is_set():
                            return
                        _log(f"[worker] error req={req_id[:8]}: {type(e).__name__}: {e}")
                        _enqueue({
                            "type": "llm_error",
                            "request_id": req_id,
                            "error": _scrub(f"{type(e).__name__}: {e}", secrets)[:800],
                            "rate_limited": False,
                            "retry_after": None,
                        })
                    finally:
                        cancels.pop(req_id, None)

                writer_task = asyncio.create_task(_writer())
                async def _stop_watcher() -> None:
                    assert stop_event is not None
                    await stop_event.wait()
                    try:
                        await ws.close()
                    except Exception:  # noqa: BLE001
                        pass
                stop_task = asyncio.create_task(_stop_watcher()) if stop_event is not None else None
                try:
                    async for raw in ws:
                        if stop_event and stop_event.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        mtype = msg.get("type")
                        if mtype == "llm_request":
                            t = asyncio.create_task(_handle_request(msg))
                            tasks.add(t)
                            t.add_done_callback(tasks.discard)
                        elif mtype == "cancel":
                            req_id = str(msg.get("req_id") or "")
                            ev = cancels.get(req_id)
                            if ev is not None:
                                ev.set()
                                _log(f"[worker] canceled req={req_id[:8]} (job canceled on server)")
                        elif mtype == "llm_cancel":
                            req_id = str(msg.get("request_id") or "")
                            ev = cancels.get(req_id)
                            if ev is not None:
                                ev.set()
                                _log(f"[worker] cancelled req={req_id[:8]}")
                        elif mtype == "ping":
                            _enqueue({"type": "pong", "ts": time.time()})
                finally:
                    closed_code = _ws_close_code(ws)
                    for ev in cancels.values():
                        ev.set()
                    send_q.put_nowait(None)
                    writer_task.cancel()
                    if stop_task is not None:
                        stop_task.cancel()
                    for t in list(tasks):
                        t.cancel()
                    waiters = [writer_task, *tasks]
                    if stop_task is not None:
                        waiters.append(stop_task)
                    await asyncio.gather(*waiters, return_exceptions=True)

            if closed_code == 4003:
                _log("[worker] token revoked or unauthorized — stopping")
                return 2
            if stop_event and stop_event.is_set():
                _log("[worker] stopped")
                return 0
        except asyncio.CancelledError:
            _log("[worker] cancelled")
            return 0
        except Exception as exc:  # noqa: BLE001
            if _ws_close_code(exc) == 4003:
                _log("[worker] token revoked or unauthorized — stopping")
                return 2
            if _is_auth_failure(exc):
                _log("[worker] authentication failed — check --token matches server SCULTA_GEN_AUTH_TOKEN")
                return 2
            if stop_event and stop_event.is_set():
                return 0
            if max_reconnects is not None and attempts > max_reconnects:
                _log(f"[worker] disconnected ({type(exc).__name__}: {exc}); max reconnects reached")
                return 1
            _log(f"[worker] disconnected ({type(exc).__name__}: {exc}); reconnecting in {int(delay)}s...")
            try:
                if stop_event:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    return 0
                await asyncio.sleep(delay)
            except asyncio.TimeoutError:
                pass
            delay = min(30.0, delay * 2.0)
