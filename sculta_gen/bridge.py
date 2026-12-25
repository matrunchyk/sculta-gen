"""Local OpenAI-compatible host bridge for CLI subscriptions (codex, claude, agent)."""
from __future__ import annotations

import asyncio
import hmac
import json
import threading
import time
import uuid
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import __version__
from .env import env_get
from .cli_backends import (
    BACKENDS,
    CLIBackendError,
    CLIRateLimitError,
    CLIResult,
    detect_backends,
    normalize_backend,
    parse_model_spec,
    run_cli_backend,
)


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _rate_limit_response(err: CLIRateLimitError) -> JSONResponse:
    headers: dict[str, str] = {}
    if err.retry_after is not None and err.retry_after >= 0:
        headers["Retry-After"] = str(int(max(1, round(err.retry_after))))
    body = {
        "error": {
            "message": str(err),
            "type": "rate_limit_error",
            "code": "rate_limit_exceeded",
            "backend": err.backend,
            "retry_after": err.retry_after,
        }
    }
    return JSONResponse(status_code=429, content=body, headers=headers)


def _openai_usage(u: dict[str, Any] | None) -> dict[str, Any]:
    u = u or {}
    inp = int(u.get("input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    cached = int(u.get("cached_tokens") or 0)
    write = int(u.get("cache_write_tokens") or 0)
    total = int(u.get("total_tokens") or (inp + out))
    out_d: dict[str, Any] = {
        "prompt_tokens": inp,
        "completion_tokens": out,
        "total_tokens": total,
        "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": write},
    }
    if u.get("reasoning_tokens") is not None:
        out_d["completion_tokens_details"] = {"reasoning_tokens": int(u["reasoning_tokens"])}
    return out_d


def create_bridge_app(
    *,
    default_backend: str = "codex",
    token: str | None = None,
    concurrency: int = 1,
    timeout: float = 1800.0,
    backend_runner: Callable[..., CLIResult] | None = None,
    backend_detector: Callable[[], dict[str, dict[str, Any]]] | None = None,
) -> FastAPI:
    def_backend = normalize_backend(default_backend)
    expected_token = (token if token is not None else env_get("SCULTA_GEN_BRIDGE_TOKEN", "SCULTA_BRIDGE_TOKEN")).strip()
    max_conc = max(1, int(concurrency or 1))
    sem = threading.Semaphore(max_conc)
    runner = backend_runner or run_cli_backend
    detector = backend_detector or detect_backends

    app = FastAPI(title="sculta-gen bridge", version=__version__)

    def _check_auth(request: Request) -> None:
        if not expected_token:
            return
        supplied = _bearer_token(request)
        if not supplied or not hmac.compare_digest(supplied, expected_token):
            raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    @app.get("/health")
    def health():
        backends = detector()
        return {
            "status": "ok",
            "service": "sculta-gen-bridge",
            "version": __version__,
            "default_backend": def_backend,
            "concurrency": max_conc,
            "auth_required": bool(expected_token),
            "backends": backends,
            "available": [b for b, info in backends.items() if info.get("available")],
        }

    @app.get("/v1/models")
    def list_models(request: Request):
        _check_auth(request)
        backends = detector()
        now = int(time.time())
        data = []
        for b in BACKENDS:
            info = backends.get(b) or {}
            if info.get("available"):
                data.append({
                    "id": b,
                    "object": "model",
                    "created": now,
                    "owned_by": "sculta-gen-bridge",
                })
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        _check_auth(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid JSON body") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise HTTPException(status_code=400, detail="messages must be a non-empty list")

        model_spec = str(body.get("model") or def_backend).strip() or def_backend
        try:
            parse_model_spec(model_spec, default_backend=def_backend)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None

        stream = bool(body.get("stream", False))
        effort = body.get("reasoning_effort") or body.get("effort") or None
        if isinstance(effort, str):
            effort = effort.strip() or None
        else:
            effort = None
        req_timeout = float(body.get("timeout") or timeout)

        completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
        created = int(time.time())

        if not stream:
            def _run_sync() -> CLIResult:
                with sem:
                    return runner(
                        model_spec,
                        messages,
                        effort=effort,
                        timeout=req_timeout,
                        default_backend=def_backend,
                    )

            try:
                res = await asyncio.to_thread(_run_sync)
            except CLIRateLimitError as e:
                return _rate_limit_response(e)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from None
            except CLIBackendError as e:
                return JSONResponse(status_code=502, content={"error": {"message": str(e), "type": "cli_error", "backend": e.backend}})

            return {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": res.model or model_spec,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": res.text},
                    "finish_reason": res.finish_reason or "stop",
                }],
                "usage": _openai_usage(res.usage),
            }

        # Streaming SSE: wait for first chunk / error / completion before committing HTTP 200
        # so pre-stream CLIRateLimitError returns a proper HTTP 429 with Retry-After.
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        first_event: asyncio.Event = asyncio.Event()
        outcome: dict[str, Any] = {"error": None, "result": None, "saw_chunk": False}

        def _put(item: Any) -> None:
            q.put_nowait(item)

        def _mark_ready() -> None:
            if not first_event.is_set():
                first_event.set()

        def _on_chunk(delta: str) -> None:
            if not delta:
                return
            outcome["saw_chunk"] = True
            loop.call_soon_threadsafe(_put, ("delta", delta))
            loop.call_soon_threadsafe(_mark_ready)

        def _worker() -> None:
            try:
                with sem:
                    res = runner(
                        model_spec,
                        messages,
                        effort=effort,
                        timeout=req_timeout,
                        default_backend=def_backend,
                        on_chunk=_on_chunk,
                    )
                outcome["result"] = res
                loop.call_soon_threadsafe(_put, ("done", res))
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc
                loop.call_soon_threadsafe(_put, ("error", exc))
            finally:
                loop.call_soon_threadsafe(_mark_ready)

        thread = threading.Thread(target=_worker, name="sculta-bridge-worker", daemon=True)
        thread.start()
        await first_event.wait()

        if not outcome["saw_chunk"] and outcome["error"] is not None:
            err = outcome["error"]
            if isinstance(err, CLIRateLimitError):
                return _rate_limit_response(err)
            if isinstance(err, ValueError):
                raise HTTPException(status_code=400, detail=str(err))
            if isinstance(err, CLIBackendError):
                return JSONResponse(status_code=502, content={"error": {"message": str(err), "type": "cli_error", "backend": err.backend}})
            return JSONResponse(status_code=500, content={"error": {"message": f"{type(err).__name__}: {err}", "type": "internal_error"}})

        async def _sse():
            role_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_spec,
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(role_chunk)}\n\n"
            while True:
                kind, payload = await q.get()
                if kind == "delta":
                    chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_spec,
                        "choices": [{"index": 0, "delta": {"content": payload}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(chunk)}\n\n"
                elif kind == "error":
                    err_obj = {
                        "error": {
                            "message": str(payload),
                            "type": "rate_limit_error" if isinstance(payload, CLIRateLimitError) else "cli_error",
                        }
                    }
                    yield f"data: {json.dumps(err_obj)}\n\n"
                    yield "data: [DONE]\n\n"
                    break
                elif kind == "done":
                    res: CLIResult = payload
                    final_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": res.model or model_spec,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": res.finish_reason or "stop"}],
                        "usage": _openai_usage(res.usage),
                    }
                    yield f"data: {json.dumps(final_chunk)}\n\n"
                    yield "data: [DONE]\n\n"
                    break

        return StreamingResponse(
            _sse(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app
