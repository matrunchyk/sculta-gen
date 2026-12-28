"""Thin FastAPI HTTP service: POST /jobs, persistent paused/queued pool, GET /jobs/{id}, optional /dashboard UI."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import mimetypes
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from importlib.resources import files
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse, urlunparse

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from . import __version__
from .env import env_get
from .cli_backends import CLIRateLimitError, available_backends, is_rate_limit_text
from .pipeline import (CHECKPOINT_FILE, GenOptions, INPUT_MODES, REFINEMENT_COMMENT_MAX_CHARS,
                       _checkpoint_entry_valid, _legacy_iteration_entry, generate_model, normalize_refinements)
from .providers.base import JobCanceledError
from .postprocess import blender_concurrency, blender_threads, blender_version, parse_bool, resolve_blender
from .providers import (
    ALL_PROVIDERS,
    EXTRA_PROVIDERS,
    PROVIDERS,
    RateLimitError,
    configured_providers,
    normalize_provider,
)
from .sculta_runner import EXPORT_FORMATS, ScultaNotFound, draw_blueprint, export_model, resolve_sculta, sculta_version
from .tokens import OPEN_PRINCIPAL, ROOT_PRINCIPAL, TokenPrincipal, TokenStore, default_tokens_path
from .worker_pool import WORKER_PROTOCOL_VERSION, WorkerRegistry, WorkerUnavailableError, parse_worker_model_spec

ALLOWED_FILES = {
    "model.glb": "model/gltf-binary",
    "model.sculta": "text/plain; charset=utf-8",
    "preview_sheet.png": "image/png",
    "metrics.json": "application/json",
    "input_normalized.png": "image/png",
    "rig.json": "application/json",
    "build.py": "text/x-python; charset=utf-8",
    "model_raw.glb": "model/gltf-binary",
    "lint.json": "application/json",
}
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_LOG_TAIL_BYTES = 256 * 1024
ITER_FILE_RE = re.compile(r"^v(\d+)_(sheet|hero)\.png$|^v(\d+)_eval\.json$")
ITER_ANY_RE = re.compile(r"^v(\d+)(?:[._]|$)")
JOB_STATUSES = ("paused", "queued", "running", "completed", "failed", "canceled")

_lock = threading.Lock()


# ---------------------------------------------------------------- live events (WebSocket)
class _EventHub:
    """Thread-safe bridge from background worker threads to async WebSocket clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[asyncio.Queue, tuple[asyncio.AbstractEventLoop, str | None]] = {}

    def subscribe(self, loop: asyncio.AbstractEventLoop, job_id: str | None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        with self._lock:
            self._subs[q] = (loop, job_id)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs.pop(q, None)

    def publish(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subs.items())
        jid = event.get("job_id") or (event.get("job") or {}).get("job_id")
        for q, (loop, want) in subs:
            if want and want != jid:
                continue
            try:
                loop.call_soon_threadsafe(self._put, q, event)
            except RuntimeError:
                self.unsubscribe(q)

    @staticmethod
    def _put(q: asyncio.Queue, event: dict) -> None:
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


HUB = _EventHub()


def _publish_job(d: str) -> None:
    try:
        HUB.publish({"type": "job_update", "job": _public(_read_job(d))})
    except Exception:  # noqa: BLE001
        pass


def jobs_dir() -> str:
    return os.path.abspath(os.environ.get("SCULTA_GEN_JOBS_DIR", "/data/jobs"))


def _auto_pause_enabled() -> bool:
    raw = env_get("SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT", default="true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _sanitize_base_url(url: str) -> str | None:
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="base_url must be a valid http:// or https:// URL")
    # Strip any embedded userinfo (never persist credentials in request.json / job.json)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunparse((parsed.scheme, host, parsed.path.rstrip("/"), "", "", ""))


def _job_dir(job_id: str) -> str:
    if not JOB_ID_RE.match(job_id or ""):
        raise HTTPException(status_code=404, detail="job not found")
    d = os.path.join(jobs_dir(), job_id)
    if not os.path.isdir(d):
        raise HTTPException(status_code=404, detail="job not found")
    return d


def _safe_path(d: str, *parts: str) -> str | None:
    """Join parts under job dir d; return None if the result escapes d (e.g. via a symlink)."""
    base = os.path.realpath(d)
    p = os.path.realpath(os.path.join(d, *parts))
    if p != base and not p.startswith(base + os.sep):
        return None
    return p


_INPUT_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff")
_INPUT_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _direct_child_file(job_dir: Path, name: str) -> Path | None:
    """Return job_dir/name if it is a regular file located directly inside job_dir (no traversal/symlink escape)."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or os.sep in name:
        return None
    try:
        base = job_dir.resolve()
        resolved = (job_dir / name).resolve()
    except OSError:
        return None
    if resolved.parent != base:
        return None
    if not resolved.is_file():
        return None
    return resolved


def _resolve_job_input_image(job_dir: Path) -> Path | None:
    """Locate the best input preview image for a job.

    Prefers the pipeline's normalized copy (`out/input_normalized.png`, written once the job
    starts), then falls back to the originally uploaded file (`input.<ext>`) so paused/queued
    jobs that never started still have a preview.
    """
    job_dir = Path(job_dir)
    try:
        base = job_dir.resolve()
    except OSError:
        return None
    # 1) normalized input (pipeline writes it to <job>/out/, but also accept <job>/ root)
    for cand, expected_parent in (
        (job_dir / "out" / "input_normalized.png", base / "out"),
        (job_dir / "input_normalized.png", base),
    ):
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.parent == expected_parent and resolved.is_file():
            return resolved
    # 2) original upload recorded in request.json
    names: list[str] = []
    req = _read_request(str(job_dir))
    if req:
        recorded = os.path.basename(str(req.get("image_filename") or ""))
        if recorded and Path(recorded).suffix.lower() in _INPUT_IMAGE_EXTS:
            names.append(recorded)
    # 3) any input.<ext> file in the job dir
    for ext in _INPUT_IMAGE_EXTS:
        if "input" + ext not in names:
            names.append("input" + ext)
    for name in names:
        found = _direct_child_file(job_dir, name)
        if found is not None and found.suffix.lower() in _INPUT_IMAGE_EXTS:
            return found
    return None


def _input_image_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _INPUT_IMAGE_MIME:
        return _INPUT_IMAGE_MIME[ext]
    guessed, _enc = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "application/octet-stream"


def _read_job(d: str) -> dict:
    with _lock:
        with open(os.path.join(d, "job.json")) as f:
            return json.load(f)


def _write_job(d: str, job: dict) -> None:
    with _lock:
        tmp = os.path.join(d, "job.json.tmp")
        with open(tmp, "w") as f:
            json.dump(job, f, indent=2)
        os.replace(tmp, os.path.join(d, "job.json"))
    _publish_job(d)


def _update_job(d: str, **changes) -> dict:
    with _lock:
        with open(os.path.join(d, "job.json")) as f:
            job = json.load(f)
        job.update(changes)
        job["updated_at"] = time.time()
        tmp = os.path.join(d, "job.json.tmp")
        with open(tmp, "w") as f:
            json.dump(job, f, indent=2)
        os.replace(tmp, os.path.join(d, "job.json"))
    _publish_job(d)
    return job


_ALLOWED_REQUEST_KEYS = (
    "provider", "model", "iters", "prompt", "input_mode", "effort",
    "max_tokens", "max_repairs", "max_image_size", "builder_mode",
    "postprocess", "post_options", "lint_profile", "base_url", "image_filename", "refinements",
)


def _write_request(d: str, req: dict) -> None:
    """Persist ONLY non-secret job configuration for pause/resume and restart recovery."""
    safe = {k: req.get(k) for k in _ALLOWED_REQUEST_KEYS}
    with _lock:
        tmp = os.path.join(d, "request.json.tmp")
        with open(tmp, "w") as f:
            json.dump(safe, f, indent=2)
        os.replace(tmp, os.path.join(d, "request.json"))


def _read_request(d: str) -> dict | None:
    p = _safe_path(d, "request.json")
    if not p or not os.path.isfile(p):
        return None
    try:
        with _lock:
            with open(p) as f:
                data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _request_to_options(d: str, req: dict, *, worker_registry: WorkerRegistry | None = None) -> tuple[str, GenOptions] | tuple[None, None]:
    img_name = os.path.basename(str(req.get("image_filename") or ""))
    if not img_name:
        return None, None
    img_path = _safe_path(d, img_name)
    if not img_path or not os.path.isfile(img_path):
        return None, None
    opts = GenOptions(
        provider=str(req.get("provider") or ""),
        model=str(req.get("model") or ""),
        out_dir=os.path.join(d, "out"),
        iters=int(req.get("iters") or 3),
        max_repairs=max(0, int(req.get("max_repairs") if req.get("max_repairs") is not None else 3)),
        prompt=str(req.get("prompt") or ""),
        input_mode=str(req.get("input_mode") or "auto"),
        effort=req.get("effort") or None,
        max_tokens=req.get("max_tokens") or None,
        max_image_size=int(req.get("max_image_size") or 1600),
        builder_mode=str(req.get("builder_mode") or "python"),
        post_options=req.get("post_options") or {},
        postprocess=bool(True if req.get("postprocess") is None else req.get("postprocess")),
        lint_profile=req.get("lint_profile") or None,
        base_url=req.get("base_url") or None,
        refinements=normalize_refinements(req.get("refinements")),
        extra={"worker_registry": worker_registry} if (worker_registry is not None and normalize_provider(str(req.get("provider") or "")) == "worker") else {},
    )
    return img_path, opts


def _queue_state_path(root: str) -> str:
    return os.path.join(root, "queue_state.json")


def _read_queue_state(root: str) -> dict:
    p = _queue_state_path(root)
    if not os.path.isfile(p):
        return {"paused": False, "reason": None, "updated_at": None}
    try:
        with open(p) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"paused": False, "reason": None, "updated_at": None}
        return {
            "paused": bool(data.get("paused", False)),
            "reason": data.get("reason") or None,
            "updated_at": data.get("updated_at"),
        }
    except Exception:
        return {"paused": False, "reason": None, "updated_at": None}


def _write_queue_state(root: str, paused: bool, reason: str | None = None) -> dict:
    state = {
        "paused": bool(paused),
        "reason": scrub_secrets(reason)[:500] if reason else None,
        "updated_at": time.time(),
    }
    tmp = _queue_state_path(root) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, _queue_state_path(root))
    return state


def _count_jobs(root: str) -> dict[str, int]:
    counts = {s: 0 for s in JOB_STATUSES}
    if not os.path.isdir(root):
        return counts
    for jid in os.listdir(root):
        p = os.path.join(root, jid, "job.json")
        if JOB_ID_RE.match(jid) and os.path.isfile(p):
            try:
                st = _read_job(os.path.join(root, jid)).get("status")
                if st in counts:
                    counts[st] += 1
            except Exception:
                pass
    return counts


def _is_local_stage(stage) -> bool:
    """True for pipeline stages that run locally and do not use a remote worker."""
    s_ = str(stage or "")
    return s_ in ("compiling", "rendering", "lint") or s_.startswith("post-processing")


def _highest_checkpoint_iteration(d: str) -> int:
    """Highest iteration with a valid checkpoint (or v0.12.3-era files) in <job>/out/iterations."""
    itdir = _safe_path(d, "out", "iterations")
    if not itdir or not os.path.isdir(itdir):
        return 0
    ckpt = None
    try:
        with open(os.path.join(itdir, CHECKPOINT_FILE)) as f:
            ckpt = json.load(f)
    except (OSError, ValueError):
        ckpt = None
    entries = ckpt.get("iterations") if isinstance(ckpt, dict) else None
    entries = entries if isinstance(entries, dict) else {}
    best = 0
    candidates: set[int] = set()
    for k in entries:
        try:
            candidates.add(int(k))
        except (TypeError, ValueError):
            pass
    try:
        for name in os.listdir(itdir):
            m = re.match(r"^v(\d+)\.sculta$", name)
            if m:
                candidates.add(int(m.group(1)))
    except OSError:
        pass
    for it in candidates:
        if it <= best:
            continue
        if _checkpoint_entry_valid(itdir, it, entries.get(str(it))) or _legacy_iteration_entry(itdir, it):
            best = it
    return best


def _public(job: dict) -> dict:
    jid = job["job_id"]
    d = os.path.join(jobs_dir(), jid)
    out = {k: job.get(k) for k in ("job_id", "status", "provider", "model", "iters", "input_mode",
                                   "iteration", "stage", "error", "status_note", "base_url",
                                   "created_at", "started_at", "finished_at")}
    metrics = None
    mp = os.path.join(d, "out", "metrics.json")
    if os.path.exists(mp):
        try:
            with open(mp) as f:
                metrics = json.load(f)
        except Exception:
            metrics = None
    out["metrics"] = metrics
    bp = _safe_path(d, "out", "build.py")
    out["has_build_py"] = bool(bp and os.path.isfile(bp))
    out["builder_mode"] = job.get("builder_mode") or ((metrics or {}).get("builder_mode")) or "python"
    out["builder_used"] = (metrics or {}).get("builder_used")
    out["connectivity"] = (metrics or {}).get("connectivity")
    out["final_connectivity"] = (metrics or {}).get("final_connectivity")
    out["lint"] = job.get("lint") or (metrics or {}).get("lint")
    pp = job.get("postprocess")
    if metrics is not None and isinstance(metrics.get("postprocess"), bool):
        pp = metrics.get("postprocess")
    out["postprocess"] = True if pp is None else bool(pp)
    out["refinements"] = normalize_refinements(job.get("refinements"))
    out["checkpoint_iteration"] = _highest_checkpoint_iteration(d)
    out["postprocess_stats"] = (metrics or {}).get("postprocess_stats")
    files = {}
    for name in ALLOWED_FILES:
        p = _safe_path(d, "out", name)
        if p and os.path.isfile(p):
            files[name] = f"/jobs/{jid}/files/{name}"
    try:
        if _resolve_job_input_image(Path(d)) is not None:
            files["input"] = f"/jobs/{jid}/input"
    except Exception:  # noqa: BLE001
        pass
    out["files"] = files
    return out


_SECRET_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.I)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization|x-api-key|x-goog-api-key|api[-_]?key)\b(\s*[:=]\s*|\s+)([^\s,;'\"}]+(?:\s+[^\s,;'\"}]+)?)")
_EXTRA_SECRETS: set[str] = set()
_EXTRA_SECRETS_LOCK = threading.Lock()
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}")


def register_runtime_secret(value: str) -> None:
    """Register a runtime secret (e.g. CLI --auth-token) so scrub_secrets always redacts it."""
    val = (value or "").strip()
    if len(val) >= 4:
        with _EXTRA_SECRETS_LOCK:
            _EXTRA_SECRETS.add(val)


def _extract_auth_token(headers, query_params) -> str:
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    xkey = (headers.get("x-api-key") or "").strip()
    if xkey:
        return xkey
    return (query_params.get("token") or "").strip()


def _token_matches(supplied: str, expected: str) -> bool:
    if not expected:
        return True
    if not supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _is_protected_http_path(path: str) -> bool:
    for prefix in ("/jobs", "/queue", "/workers"):
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _required_http_scope(method: str, path: str) -> str | None:
    """Scope required for an HTTP path, "any" for any authenticated principal, None if public."""
    if path == "/auth/me":
        return "any"
    if path == "/tokens" or path.startswith("/tokens/"):
        return "admin"
    read = method.upper() in ("GET", "HEAD", "OPTIONS")
    for prefix in ("/jobs", "/queue", "/workers"):
        if path == prefix or path.startswith(prefix + "/"):
            return "viewer" if read else "submit"
    return None


_TOKEN_QS_RE = re.compile(r"(?i)([?&](?:token|access_token|api_key)=)[^&\s]+")


class _RedactTokenQueryFilter(logging.Filter):
    """Redact ``?token=`` query values from uvicorn access-log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(
                _TOKEN_QS_RE.sub(lambda m: m.group(1) + "[REDACTED]", a) if isinstance(a, str) else a
                for a in args
            )
        elif isinstance(record.msg, str):
            record.msg = _TOKEN_QS_RE.sub(lambda m: m.group(1) + "[REDACTED]", record.msg)
        return True


def install_access_log_redaction() -> None:
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _RedactTokenQueryFilter) for f in lg.filters):
        lg.addFilter(_RedactTokenQueryFilter())


def scrub_secrets(text: str) -> str:
    """Remove API keys / tokens / auth header values from a log line (defense in depth)."""
    s_ = str(text)
    vals = set()
    for k, v in os.environ.items():
        if v and len(v) >= 6 and _SECRET_ENV_RE.search(k):
            vals.add(v)
    with _EXTRA_SECRETS_LOCK:
        vals.update(_EXTRA_SECRETS)
    for v in sorted(vals, key=len, reverse=True):
        if v in s_:
            s_ = s_.replace(v, "[REDACTED]")
    s_ = _BEARER_RE.sub(lambda m: m.group(1) + " [REDACTED]", s_)
    s_ = _AUTH_HEADER_RE.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", s_)
    return s_


def _make_logger(job_id: str, d: str):
    """Logger that appends to <job>/job.log (flushed) and mirrors the line to stdout (docker logs)."""
    path = os.path.join(d, "job.log")
    tag = f"[job {job_id[:8]}]"
    wlock = threading.Lock()

    def log(msg: str) -> None:
        msg = scrub_secrets(msg)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S ")
        with wlock:
            try:
                with open(path, "a") as f:
                    for ln in str(msg).splitlines() or [""]:
                        f.write(stamp + ln + "\n")
                    f.flush()
            except OSError:
                pass
        for ln in str(msg).splitlines() or [""]:
            print(f"{tag} {ln}", flush=True)
            HUB.publish({"type": "job_log", "job_id": job_id, "line": stamp + ln})

    return log


def _is_rate_limit_exception(exc: BaseException) -> bool:
    if isinstance(exc, (RateLimitError, CLIRateLimitError)):
        return True
    return is_rate_limit_text(f"{type(exc).__name__}: {exc}")


def _run_job(
    job_id: str,
    image_path: str,
    opts: GenOptions,
    d: str,
    *,
    on_rate_limit=None,
    on_stage=None,
    cancel_event: threading.Event | None = None,
) -> None:
    t0 = time.time()
    log = _make_logger(job_id, d)
    opts.cancel_event = cancel_event
    # A (re)started job must not keep a stale error such as "interrupted by server restart".
    _update_job(d, error=None, finished_at=None, status_note=None)
    log(f"START job={job_id} provider={opts.provider} model={opts.model} iters={opts.iters} "
        f"input_mode={opts.input_mode} effort={opts.effort or 'default'}")

    def progress(p: dict):
        changes = {"iteration": p.get("iteration"), "stage": p.get("stage")}
        if cancel_event is not None and cancel_event.is_set():
            # Keep showing "canceling" until the job unwinds.
            changes["stage"] = "canceling"
        if "lint" in p:
            changes["lint"] = p["lint"]
        _update_job(d, **changes)
        if on_stage is not None:
            try:
                on_stage(job_id, p.get("stage"))
            except Exception:  # noqa: BLE001
                pass

    try:
        m = generate_model(image_path, opts, progress=progress, log=log)
        g = (m or {}).get("glb") or {}
        # Write the final DONE line before publishing the terminal status, so a client
        # that sees "completed"/"failed" and then reads /log always finds the whole log.
        log(f"DONE job={job_id} status=completed elapsed={round(time.time() - t0, 1)}s "
            f"final_iteration={(m or {}).get('final_iteration')} faces={g.get('faces')} "
            f"watertight={g.get('watertight')} glb_bytes={g.get('glb_bytes')}")
        _update_job(d, status="completed", stage="completed", status_note=None, error=None, finished_at=time.time())
    except Exception as e:  # noqa: BLE001
        if isinstance(e, JobCanceledError) or (cancel_event is not None and cancel_event.is_set()):
            log(f"DONE job={job_id} status=canceled elapsed={round(time.time() - t0, 1)}s")
            _update_job(d, status="canceled", stage="canceled", error=None, status_note=None,
                        finished_at=time.time())
            return
        if isinstance(e, WorkerUnavailableError):
            note = scrub_secrets(
                f"Auto-paused: no worker reconnected within the grace window: {type(e).__name__}: {e}"
            )[:1000]
            log("WORKER_UNAVAILABLE: " + note)
            log(f"DONE job={job_id} status=paused elapsed={round(time.time() - t0, 1)}s reason=worker_unavailable")
            _update_job(d, status="paused", stage="paused", error=None, status_note=note, finished_at=None)
            return
        if _auto_pause_enabled() and _is_rate_limit_exception(e):
            note = scrub_secrets(f"Auto-paused on rate limit: {type(e).__name__}: {e}")[:1000]
            log("RATE_LIMIT: " + note)
            log(f"DONE job={job_id} status=paused elapsed={round(time.time() - t0, 1)}s reason=rate_limit")
            _update_job(d, status="paused", stage="paused", error=None, status_note=note, finished_at=None)
            if on_rate_limit:
                on_rate_limit(job_id, f"auto-paused: rate limit on job {job_id[:8]}")
            return
        log("FAILED: " + traceback.format_exc().rstrip())
        log(f"DONE job={job_id} status=failed elapsed={round(time.time() - t0, 1)}s")
        _update_job(d, status="failed", stage="failed", finished_at=time.time(),
                    error=scrub_secrets(f"{type(e).__name__}: {e}")[:2000])


def _is_provider_available(
    prov: str,
    base_url: str | None = None,
    *,
    worker_registry: WorkerRegistry | None = None,
    allow_empty_workers: bool = False,
) -> tuple[bool, str]:
    if prov in PROVIDERS:
        cls = PROVIDERS[prov]
        if cls().available:
            return True, ""
        return False, f"{cls.env_key} is not set on the server"
    if prov == "openai-compat":
        resolved = base_url or env_get("SCULTA_GEN_OPENAI_BASE_URL", "OPENAI_BASE_URL")
        if resolved:
            return True, ""
        return False, "base_url or SCULTA_GEN_OPENAI_BASE_URL is not set on the server"
    if prov == "cli":
        if available_backends():
            return True, ""
        return False, "no supported CLI backend (codex, claude, agent) is installed on PATH"
    if prov == "worker":
        if allow_empty_workers:
            return True, ""
        if worker_registry is not None and worker_registry.summary()["workers_online"] > 0:
            return True, ""
        return False, "no remote workers connected; run 'sculta-gen connect' or upload with paused=true"
    return False, f"unknown provider {prov!r}"


def create_app(
    jobs_root: str | None = None,
    api_workers: int | None = None,
    dashboard: bool = False,
    auth_token: str | None = None,
    worker_cooldown_s: float = 900.0,
    worker_slot_wait_s: float = 1800.0,
) -> FastAPI:
    if jobs_root:
        os.environ["SCULTA_GEN_JOBS_DIR"] = jobs_root
    root_dir = os.path.abspath(jobs_dir())
    os.makedirs(root_dir, exist_ok=True)
    if api_workers is None:
        try:
            api_workers = int(os.environ.get("SCULTA_GEN_API_WORKERS", "2"))
        except ValueError:
            api_workers = 2
    n_api_workers = max(1, int(api_workers))
    dashboard = bool(dashboard)
    expected_auth = (env_get("SCULTA_GEN_AUTH_TOKEN") if auth_token is None else str(auth_token)).strip()
    if expected_auth:
        register_runtime_secret(expected_auth)
    token_store = TokenStore(default_tokens_path(root_dir))
    install_access_log_redaction()

    def _resolve_principal(headers, query_params) -> tuple[TokenPrincipal | None, bool]:
        """Return (principal, revoked).

        principal is None when the request is unauthenticated/invalid. ``revoked`` is True
        when the supplied token exists but is revoked or expired.
        """
        supplied = _extract_auth_token(headers, query_params)
        if expected_auth and supplied and _token_matches(supplied, expected_auth):
            return ROOT_PRINCIPAL, False
        if supplied:
            principal = token_store.verify(supplied)
            if principal is not None:
                return principal, False
            return None, token_store.status_of(supplied) in ("revoked", "expired")
        if not expected_auth:
            return OPEN_PRINCIPAL, False
        return None, False

    dispatch_wake: dict[str, Callable[[], None]] = {}

    def _publish_workers() -> None:
        HUB.publish({
            "type": "workers_update",
            "workers": worker_registry.list_workers(),
            "summary": worker_registry.summary(),
        })
        # A worker connected, disconnected, or changed health: re-evaluate queued jobs now.
        wake = dispatch_wake.get("fn")
        if wake is not None:
            wake()

    worker_registry = WorkerRegistry(
        on_change=_publish_workers,
        scrubber=scrub_secrets,
        default_cooldown_s=worker_cooldown_s,
        slot_wait_s=worker_slot_wait_s,
    )

    cond = threading.Condition()
    _refine_lock = threading.Lock()
    q_state = _read_queue_state(root_dir)
    pending: list[str] = []
    shutdown = False
    worker_threads: list[threading.Thread] = []
    running_counts = {"api": 0, "worker": 0}
    # Running provider=worker jobs: job_id -> {"backend": wanted backend or None, "local": in a local non-LLM stage}.
    # A job in a local stage (build.py, sculta eval/render, Blender, lint) does not occupy a remote worker,
    # so the dispatcher may start another queued worker job to use the idle remote capacity.
    running_worker_jobs: dict[str, dict] = {}
    # Per-job cancel tokens for running jobs: job_id -> threading.Event.
    job_cancels: dict[str, threading.Event] = {}

    def _queue_snapshot() -> dict:
        with cond:
            paused = bool(q_state.get("paused", False))
            reason = q_state.get("reason")
            updated_at = q_state.get("updated_at")
            pending_len = len(pending)
        counts = _count_jobs(root_dir)
        return {
            "paused": paused,
            "reason": reason,
            "updated_at": updated_at,
            "counts": counts,
            "pending": pending_len,
            "api_workers": n_api_workers,
            "remote_worker_capacity": worker_registry.healthy_capacity(),
            "running_api_jobs": running_counts["api"],
            "running_worker_jobs": running_counts["worker"],
        }

    def _publish_queue() -> dict:
        snap = _queue_snapshot()
        HUB.publish({"type": "queue_update", "queue": snap})
        return snap

    def _set_queue_paused(paused: bool, reason: str | None = None) -> dict:
        nonlocal q_state
        with cond:
            q_state = _write_queue_state(root_dir, paused, reason=reason if paused else None)
            if not paused:
                cond.notify_all()
        return _publish_queue()

    def _enqueue(job_id: str) -> None:
        with cond:
            if job_id not in pending:
                pending.append(job_id)
            cond.notify_all()

    def _remove_pending(job_id: str) -> None:
        with cond:
            try:
                pending.remove(job_id)
            except ValueError:
                pass

    def _on_rate_limit(job_id: str, reason: str) -> None:
        del job_id
        _set_queue_paused(True, reason=reason)

    def _wake_dispatcher() -> None:
        with cond:
            cond.notify_all()

    dispatch_wake["fn"] = _wake_dispatcher

    def _job_kind(job: dict, req: dict | None) -> tuple[str, str | None]:
        prov = normalize_provider(str((job or {}).get("provider") or (req or {}).get("provider") or ""))
        if prov != "worker":
            return "api", None
        model = str((job or {}).get("model") or (req or {}).get("model") or "")
        backend, _override = parse_worker_model_spec(model)
        return "worker", backend

    def _worker_job_can_start(backend: str | None) -> bool:
        """Pipeline remote LLM work with local stages.

        Only running worker jobs that are not in a local non-LLM stage (build.py, sculta
        eval/render, Blender post-process, lint) count against the remote worker capacity.
        The total number of running worker jobs is capped at capacity + Blender concurrency,
        so queued jobs do not all flood into ``running`` while waiting for a worker.
        """
        capacity = worker_registry.healthy_capacity()
        if capacity <= 0:
            return False
        jobs = list(running_worker_jobs.values())
        if len(jobs) >= capacity + blender_concurrency():
            return False
        llm_jobs = [j for j in jobs if not j["local"]]
        if len(llm_jobs) >= capacity:
            return False
        if backend is not None:
            matching = worker_registry.healthy_capacity(backend)
            if matching <= 0:
                return False
            pinned = sum(1 for j in llm_jobs if j["backend"] == backend)
            if pinned >= matching:
                return False
        return True

    def _on_job_stage(jid: str, stage) -> None:
        local = _is_local_stage(stage)
        with cond:
            info = running_worker_jobs.get(jid)
            if info is None or info["local"] == local:
                return
            info["local"] = local
            if local:
                # Remote worker freed for this job's local stage: let a queued job use it.
                cond.notify_all()

    def _execute_job(jid: str, img_path: str, opts, d: str, kind: str, backend: str | None,
                     cancel_event: threading.Event | None = None) -> None:
        try:
            try:
                _run_job(jid, img_path, opts, d, on_rate_limit=_on_rate_limit, on_stage=_on_job_stage,
                         cancel_event=cancel_event)
            except TypeError as _te:
                if "on_rate_limit" not in str(_te) and "on_stage" not in str(_te) and "cancel_event" not in str(_te):
                    raise
                try:
                    _run_job(jid, img_path, opts, d, on_rate_limit=_on_rate_limit)
                except TypeError as _te2:
                    if "on_rate_limit" not in str(_te2):
                        raise
                    _run_job(jid, img_path, opts, d)
        finally:
            with cond:
                job_cancels.pop(jid, None)
                if kind == "worker":
                    running_counts["worker"] = max(0, running_counts["worker"] - 1)
                    running_worker_jobs.pop(jid, None)
                else:
                    running_counts["api"] = max(0, running_counts["api"] - 1)
                cond.notify_all()
            _publish_queue()

    def _dispatcher_loop() -> None:
        """Start queued jobs within two independent limits.

        API/local jobs: at most ``n_api_workers`` running.
        provider=worker jobs: at most the live healthy remote-worker capacity.
        Jobs that cannot start yet stay in ``pending`` (status ``queued``).
        """
        while True:
            started: list[tuple] = []
            with cond:
                while not shutdown:
                    if q_state.get("paused") or not pending:
                        cond.wait(timeout=0.5)
                        continue
                    break
                if shutdown:
                    return
                if q_state.get("paused"):
                    continue
                idx = 0
                while idx < len(pending):
                    jid = pending[idx]
                    d = os.path.join(root_dir, jid)
                    if not os.path.isfile(os.path.join(d, "job.json")):
                        pending.pop(idx)
                        continue
                    try:
                        job = _read_job(d)
                    except Exception:
                        pending.pop(idx)
                        continue
                    if job.get("status") != "queued":
                        pending.pop(idx)
                        continue
                    req = _read_request(d)
                    kind, backend = _job_kind(job, req)
                    if kind == "worker":
                        if not _worker_job_can_start(backend):
                            idx += 1
                            continue
                    elif running_counts["api"] >= n_api_workers:
                        idx += 1
                        continue
                    img_path, opts = _request_to_options(d, req, worker_registry=worker_registry) if req else (None, None)
                    if not img_path or not opts:
                        pending.pop(idx)
                        _update_job(d, status="failed", stage="failed", finished_at=time.time(),
                                    error="missing request.json or input image")
                        continue
                    pending.pop(idx)
                    job_cancels[jid] = threading.Event()
                    _update_job(d, status="running", started_at=time.time(), stage="starting", status_note=None,
                                error=None, finished_at=None)
                    if kind == "worker":
                        running_counts["worker"] += 1
                        running_worker_jobs[jid] = {"backend": backend, "local": False}
                    else:
                        running_counts["api"] += 1
                    started.append((jid, img_path, opts, d, kind, backend, job_cancels[jid]))
                # Nothing startable: wait for a completion, enqueue, or worker change.
                if not started:
                    cond.wait(timeout=0.5)
            if started:
                _publish_queue()
                for item in started:
                    t = threading.Thread(
                        target=_execute_job,
                        args=item,
                        name=f"sculta-job-{item[0][:8]}",
                        daemon=True,
                    )
                    t.start()

    # When auth is enabled, do not advertise the API surface via Swagger/ReDoc/OpenAPI
    # unless explicitly re-enabled with SCULTA_GEN_ENABLE_DOCS=1.
    enable_docs = env_get("SCULTA_GEN_ENABLE_DOCS").lower() in ("1", "true", "yes")
    if expected_auth and not enable_docs:
        app = FastAPI(title="sculta-gen", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    else:
        app = FastAPI(title="sculta-gen", version=__version__)
    app.state.worker_registry = worker_registry
    app.state.auth_required = bool(expected_auth)
    app.state.token_store = token_store

    @app.middleware("http")
    async def _auth_middleware(request: Request, call_next):
        required = _required_http_scope(request.method, request.url.path)
        if required is not None:
            principal, _revoked = _resolve_principal(request.headers, request.query_params)
            if principal is None:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "invalid or missing auth token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if required != "any" and not principal.can(required):
                return JSONResponse(
                    status_code=403,
                    content={"detail": f"token lacks required scope: {required}"},
                )
            request.state.principal = principal
        return await call_next(request)

    @app.on_event("startup")
    def _startup():
        # Restore paused jobs, re-enqueue queued jobs (with request.json), mark interrupted running jobs failed.
        to_enqueue: list[tuple[float, str]] = []
        if os.path.isdir(root_dir):
            for jid in os.listdir(root_dir):
                d = os.path.join(root_dir, jid)
                if not (JOB_ID_RE.match(jid) and os.path.exists(os.path.join(d, "job.json"))):
                    continue
                try:
                    job = _read_job(d)
                    st = job.get("status")
                    if st == "running":
                        _update_job(d, status="failed", error="interrupted by server restart")
                    elif st == "queued":
                        req = _read_request(d)
                        img_path, _opts = _request_to_options(d, req) if req else (None, None)
                        if img_path and _opts:
                            to_enqueue.append((float(job.get("created_at") or 0), jid))
                        else:
                            _update_job(d, status="failed", error="interrupted by server restart")
                    # "paused" stays "paused" untouched
                except Exception:
                    pass
        to_enqueue.sort(key=lambda item: item[0])
        with cond:
            for _ts, jid in to_enqueue:
                if jid not in pending:
                    pending.append(jid)
        t = threading.Thread(target=_dispatcher_loop, name="sculta-dispatcher", daemon=True)
        worker_threads.append(t)
        t.start()
        with cond:
            cond.notify_all()

    @app.on_event("shutdown")
    def _shutdown():
        nonlocal shutdown
        with cond:
            shutdown = True
            cond.notify_all()
        for t in worker_threads:
            t.join(timeout=1.0)
        worker_threads.clear()

    @app.get("/", include_in_schema=False)
    def root():
        # Plain 404: no JSON body and no hint about /dashboard.
        return PlainTextResponse("Not Found", status_code=404)

    @app.get("/health")
    def health(request: Request):
        if expected_auth:
            principal, _revoked = _resolve_principal(request.headers, request.query_params)
            # Unauthenticated callers (and worker-only tokens) only learn that the server is up.
            if principal is None or not principal.can("viewer"):
                return {"status": "ok"}
        try:
            b = resolve_sculta(None)
            info = {"sculta_bin": b, "sculta_version": sculta_version(b)}
        except ScultaNotFound as e:
            info = {"sculta_bin": None, "sculta_error": str(e)}
        bb = resolve_blender(None)
        bv = blender_version(bb) if bb else None
        info.update({"blender_available": bool(bb and bv), "blender_version": bv,
                     "blender_concurrency": blender_concurrency(), "blender_threads": blender_threads()})
        cfg = configured_providers()
        cli_avail = available_backends()
        if cli_avail:
            cfg["cli"] = True
        if env_get("SCULTA_GEN_OPENAI_BASE_URL", "OPENAI_BASE_URL"):
            cfg["openai-compat"] = True
        w_sum = worker_registry.summary()
        if w_sum["workers_online"] > 0:
            cfg["worker"] = w_sum["workers_healthy"] > 0
        q_snap = _queue_snapshot()
        out = {
            "status": "ok",
            **info,
            "providers": list(PROVIDERS),
            "extra_providers": list(EXTRA_PROVIDERS),
            "providers_configured": cfg,
            "jobs_dir": root_dir,
            "dashboard": dashboard,
            "auth_required": bool(expected_auth),
            "version": __version__,
            "api_workers": n_api_workers,
            "remote_worker_capacity": worker_registry.healthy_capacity(),
            "workers_online": w_sum["workers_online"],
            "workers_healthy": w_sum["workers_healthy"],
            "worker_backends": w_sum["backends_available"],
            "queue_paused": q_snap["paused"],
            "queue_counts": q_snap["counts"],
        }
        if cli_avail:
            out["cli_available"] = True
            out["cli_backends"] = cli_avail
        return out

    # ---------------- Auth & scoped tokens ----------------
    @app.get("/auth/me")
    def auth_me(request: Request):
        principal: TokenPrincipal = getattr(request.state, "principal", None) or OPEN_PRINCIPAL
        return {
            "authenticated": True,
            "auth_required": bool(expected_auth),
            **principal.public(),
        }

    @app.get("/tokens")
    def list_tokens():
        return {"tokens": token_store.list_tokens()}

    @app.post("/tokens", status_code=201)
    def create_token(payload: dict | None = Body(default=None)):
        body = payload or {}
        name = body.get("name")
        scopes = body.get("scopes")
        ttl = body.get("ttl_hours")
        if not isinstance(scopes, (list, tuple, str)):
            raise HTTPException(status_code=422, detail="scopes must be a list")
        try:
            record, raw = token_store.create(str(name or ""), scopes, ttl_hours=ttl)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        # The raw token is returned exactly once here and never stored or logged.
        return {"token": raw, "record": record}

    @app.delete("/tokens/{token_id}")
    def revoke_token(token_id: str):
        record = token_store.revoke(token_id)
        if record is None:
            raise HTTPException(status_code=404, detail="token not found")
        disconnected = worker_registry.disconnect_by_token_id(token_id)
        return {"revoked": True, "disconnected_workers": disconnected, "record": record}

    # ---------------- Remote workers ----------------
    @app.get("/workers")
    def list_workers():
        return {
            "workers": worker_registry.list_workers(),
            "summary": worker_registry.summary(),
        }

    # ---------------- Queue & pool control ----------------
    @app.get("/queue")
    def get_queue():
        return _queue_snapshot()

    @app.post("/queue/pause")
    def pause_queue(payload: dict | None = Body(default=None), reason: str = ""):
        body_reason = ""
        if isinstance(payload, dict) and payload.get("reason"):
            body_reason = str(payload.get("reason"))
        return _set_queue_paused(True, reason=(reason or body_reason or "paused by user"))

    @app.post("/queue/resume")
    def resume_queue():
        # Also ensure any queued jobs on disk with valid request.json are in pending (idempotent safety)
        to_add: list[tuple[float, str]] = []
        if os.path.isdir(root_dir):
            for jid in os.listdir(root_dir):
                d = os.path.join(root_dir, jid)
                if JOB_ID_RE.match(jid) and os.path.isfile(os.path.join(d, "job.json")):
                    try:
                        j = _read_job(d)
                        if j.get("status") == "queued" and _read_request(d):
                            to_add.append((float(j.get("created_at") or 0), jid))
                    except Exception:
                        pass
        to_add.sort(key=lambda x: x[0])
        with cond:
            for _ts, jid in to_add:
                if jid not in pending:
                    pending.append(jid)
        return _set_queue_paused(False, reason=None)

    @app.post("/jobs/resume-all")
    def resume_all_jobs():
        found: list[tuple[float, str, str]] = []
        for jid in os.listdir(root_dir):
            d = os.path.join(root_dir, jid)
            if JOB_ID_RE.match(jid) and os.path.isfile(os.path.join(d, "job.json")):
                try:
                    j = _read_job(d)
                    if j.get("status") == "paused":
                        req = _read_request(d)
                        img_path, _opts = _request_to_options(d, req) if req else (None, None)
                        if img_path and _opts:
                            found.append((float(j.get("created_at") or 0), jid, d))
                except Exception:
                    pass
        found.sort(key=lambda x: x[0])
        resumed: list[str] = []
        for _ts, jid, d in found:
            _update_job(d, status="queued", stage="queued", status_note=None, error=None, finished_at=None)
            _make_logger(jid, d)(f"RESUMED job={jid} (via resume-all)")
            _enqueue(jid)
            resumed.append(jid)
        return {"resumed": len(resumed), "job_ids": resumed, "queue": _publish_queue()}

    @app.post("/jobs/pause-all")
    def pause_all_jobs():
        paused_ids: list[str] = []
        for jid in os.listdir(root_dir):
            d = os.path.join(root_dir, jid)
            if JOB_ID_RE.match(jid) and os.path.isfile(os.path.join(d, "job.json")):
                try:
                    j = _read_job(d)
                    if j.get("status") == "queued":
                        _remove_pending(jid)
                        _update_job(d, status="paused", stage="paused")
                        _make_logger(jid, d)(f"PAUSED job={jid} (via pause-all)")
                        paused_ids.append(jid)
                except Exception:
                    pass
        return {"paused": len(paused_ids), "job_ids": paused_ids, "queue": _publish_queue()}

    @app.post("/jobs", status_code=202)
    async def create_job(
        image: UploadFile = File(...),
        provider: str = Form(...),
        model: str = Form(...),
        iters: int = Form(3),
        prompt: str = Form(""),
        input_mode: str = Form("auto"),
        effort: str = Form(""),
        max_tokens: int = Form(0),
        max_repairs: int = Form(3),
        max_image_size: int = Form(1600),
        builder_mode: str = Form("python"),
        postprocess: str = Form("true"),
        cleanup: str = Form("true"),
        polish_materials: str = Form("true"),
        studio_render: str = Form("true"),
        bevel: str = Form("false"),
        smooth_by_angle: str = Form("false"),
        weighted_normals: str = Form("false"),
        lint_profile: str = Form(""),
        paused: str = Form("false"),
        base_url: str = Form(""),
    ):
        prov = normalize_provider(provider)
        if prov not in ALL_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"unknown provider; choose one of {list(ALL_PROVIDERS)}")
        try:
            start_paused_pre = parse_bool(paused, False)
        except ValueError:
            raise HTTPException(status_code=400, detail="paused must be true or false") from None
        clean_base_url = _sanitize_base_url(base_url)
        ok_prov, prov_err = _is_provider_available(
            prov,
            clean_base_url,
            worker_registry=worker_registry,
            allow_empty_workers=start_paused_pre,
        )
        if not ok_prov:
            raise HTTPException(status_code=400, detail=prov_err)
        if input_mode not in INPUT_MODES:
            raise HTTPException(status_code=400, detail=f"input_mode must be one of {list(INPUT_MODES)}")
        bm = (builder_mode or "python").strip().lower()
        if bm not in ("python", "sculta"):
            raise HTTPException(status_code=400, detail="builder_mode must be python or sculta")
        try:
            pp = parse_bool(postprocess, True)
            post_options = dict(
                cleanup=parse_bool(cleanup, True),
                polish_materials=parse_bool(polish_materials, True),
                studio_render=parse_bool(studio_render, True),
                bevel=parse_bool(bevel, False),
                smooth_by_angle=parse_bool(smooth_by_angle, False),
                weighted_normals=parse_bool(weighted_normals, False),
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="postprocess must be true or false") from None
        try:
            start_paused = parse_bool(paused, False)
        except ValueError:
            raise HTTPException(status_code=400, detail="paused must be true or false") from None
        lp = (lint_profile or "").strip().lower() or None
        if lp is not None:
            from .sculta_runner import normalize_lint_profile
            try:
                lp = normalize_lint_profile(lp)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from None
        if not (1 <= iters <= 10):
            raise HTTPException(status_code=400, detail="iters must be between 1 and 10")
        ext = os.path.splitext(image.filename or "")[1].lower()
        if ext not in IMAGE_EXTS:
            raise HTTPException(status_code=400, detail="image must be PNG, JPG or WebP")
        data = await image.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="image too large")
        if not data:
            raise HTTPException(status_code=400, detail="empty image")

        job_id = uuid.uuid4().hex
        d = os.path.join(root_dir, job_id)
        os.makedirs(os.path.join(d, "out"))
        image_filename = "input" + ext
        image_path = os.path.join(d, image_filename)
        with open(image_path, "wb") as f:
            f.write(data)
        try:
            from PIL import Image
            with Image.open(image_path) as im:
                im.verify()
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise HTTPException(status_code=400, detail="uploaded file is not a valid image")

        _write_request(d, {
            "provider": prov,
            "model": model,
            "iters": iters,
            "prompt": prompt,
            "input_mode": input_mode,
            "effort": effort or None,
            "max_tokens": max_tokens or None,
            "max_repairs": max(0, max_repairs),
            "max_image_size": max_image_size,
            "builder_mode": bm,
            "postprocess": pp, "post_options": post_options,
            "lint_profile": lp,
            "base_url": clean_base_url,
            "image_filename": image_filename,
        })

        initial_status = "paused" if start_paused else "queued"
        job = {
            "job_id": job_id,
            "status": initial_status,
            "provider": prov,
            "model": model,
            "iters": iters,
            "input_mode": input_mode,
            "iteration": 0,
            "stage": initial_status,
            "error": None,
            "status_note": None,
            "base_url": clean_base_url,
            "created_at": time.time(),
            "updated_at": time.time(),
            "builder_mode": bm,
            "postprocess": pp, "post_options": post_options,
        }
        _write_job(d, job)
        if start_paused:
            _make_logger(job_id, d)(
                f"PAUSED (pool) job={job_id} provider={prov} model={model} iters={iters} "
                f"input_mode={input_mode} effort={effort or 'default'} postprocess={pp}"
            )
        else:
            _make_logger(job_id, d)(
                f"QUEUED job={job_id} provider={prov} model={model} iters={iters} "
                f"input_mode={input_mode} effort={effort or 'default'} postprocess={pp}"
            )
            _enqueue(job_id)
        _publish_queue()
        return JSONResponse(status_code=202, content={**_public(job), "status_url": f"/jobs/{job_id}"})

    @app.post("/jobs/{job_id}/refine", status_code=202)
    def refine_job(job_id: str, payload: dict | None = Body(default=None)):
        """Queue extra iteration(s) guided by a user comment, continuing from saved checkpoints."""
        d = _job_dir(job_id)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail='JSON body required: {"comment": "...", "add_iters": 1}')
        comment = payload.get("comment")
        if not isinstance(comment, str) or not comment.strip():
            raise HTTPException(status_code=400, detail="comment must be a non-empty string")
        comment = comment.strip()
        if len(comment) > REFINEMENT_COMMENT_MAX_CHARS:
            raise HTTPException(status_code=400,
                                detail=f"comment must be at most {REFINEMENT_COMMENT_MAX_CHARS} characters")
        add_iters = payload.get("add_iters", 1)
        if add_iters is None:
            add_iters = 1
        if isinstance(add_iters, bool) or not isinstance(add_iters, int) or not (1 <= add_iters <= 5):
            raise HTTPException(status_code=400, detail="add_iters must be an integer between 1 and 5")

        with _refine_lock:
            job = _read_job(d)
            st = job.get("status")
            if st in ("running", "queued"):
                raise HTTPException(status_code=409,
                                    detail=f"cannot refine a job in status {st!r}; wait until it finishes or pause it")
            if st not in ("completed", "failed", "paused", "canceled"):
                raise HTTPException(status_code=409, detail=f"cannot refine job in status {st!r}")
            req = _read_request(d)
            img_path, _opts = _request_to_options(d, req) if req else (None, None)
            if not req or not img_path or not _opts:
                raise HTTPException(status_code=409, detail="job is missing request.json or input image")
            ckpt_it = _highest_checkpoint_iteration(d)
            if st == "completed":
                base_iters = max(ckpt_it, int(job.get("iters") or req.get("iters") or 0))
                if base_iters < 1:
                    base_iters = 1
            else:
                if ckpt_it < 1:
                    raise HTTPException(
                        status_code=409,
                        detail=f"cannot refine a {st} job without a completed iteration checkpoint; resume it instead",
                    )
                base_iters = ckpt_it
            new_iters = base_iters + add_iters
            refinements = normalize_refinements(req.get("refinements") or job.get("refinements"))
            refinements.append({
                "from_iteration": base_iters,
                "to_iteration": new_iters,
                "comment": comment,
                "created_at": time.time(),
            })
            req = dict(req)
            req["iters"] = new_iters
            req["refinements"] = refinements
            _write_request(d, req)
            _remove_pending(job_id)
            updated = _update_job(d, iters=new_iters, status="queued", stage="queued", error=None,
                                  status_note=None, finished_at=None, refinements=refinements)
        preview = " ".join(comment.split())
        if len(preview) > 120:
            preview = preview[:117] + "..."
        _make_logger(job_id, d)(
            f"REFINE job={job_id} +{add_iters} iter (iters={new_iters}) comment={preview}"
        )
        _enqueue(job_id)
        _wake_dispatcher()
        _publish_queue()
        return JSONResponse(status_code=202, content=_public(updated))

    @app.post("/jobs/{job_id}/pause")
    def pause_job(job_id: str):
        d = _job_dir(job_id)
        job = _read_job(d)
        st = job.get("status")
        if st == "paused":
            return _public(job)
        if st != "queued":
            raise HTTPException(status_code=409, detail=f"cannot pause job in status {st!r}")
        _remove_pending(job_id)
        updated = _update_job(d, status="paused", stage="paused")
        _make_logger(job_id, d)(f"PAUSED job={job_id}")
        _publish_queue()
        return _public(updated)

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        """Cancel a queued, paused, or running job. Completed iteration checkpoints are kept."""
        d = _job_dir(job_id)
        with cond:
            job = _read_job(d)
            st = job.get("status")
            if st == "canceled":
                return JSONResponse(status_code=200, content=_public(job))
            if st in ("queued", "paused"):
                _remove_pending(job_id)
                updated = _update_job(d, status="canceled", stage="canceled", error=None, status_note=None,
                                      finished_at=time.time())
                action = "queued"
            elif st == "running":
                ev = job_cancels.get(job_id)
                if ev is None:
                    ev = threading.Event()
                    job_cancels[job_id] = ev
                ev.set()
                updated = _update_job(d, stage="canceling")
                action = "running"
            else:
                raise HTTPException(status_code=409,
                                    detail=f"cannot cancel job in status {st!r}; only queued, paused, or running jobs can be canceled")
        log = _make_logger(job_id, d)
        if action == "queued":
            log(f"CANCELED job={job_id}")
            _publish_queue()
            return JSONResponse(status_code=200, content=_public(updated))
        log(f"CANCEL requested job={job_id}")
        _publish_queue()
        return JSONResponse(status_code=202, content=_public(updated))

    @app.post("/jobs/{job_id}/resume")
    def resume_job(job_id: str):
        d = _job_dir(job_id)
        job = _read_job(d)
        st = job.get("status")
        if st not in ("paused", "canceled"):
            raise HTTPException(status_code=409, detail=f"cannot resume job in status {st!r}")
        req = _read_request(d)
        img_path, _opts = _request_to_options(d, req) if req else (None, None)
        if not img_path or not _opts:
            raise HTTPException(status_code=409, detail="job is missing request.json or input image")
        updated = _update_job(d, status="queued", stage="queued", status_note=None, error=None, finished_at=None)
        _make_logger(job_id, d)(f"RESUMED job={job_id}")
        _enqueue(job_id)
        _publish_queue()
        return _public(updated)

    @app.websocket("/ws")
    async def ws_events(websocket: WebSocket, job_id: str | None = None):
        principal, _revoked = _resolve_principal(websocket.headers, websocket.query_params)
        if principal is None or not principal.can("viewer"):
            await websocket.close(code=1008, reason="unauthorized")
            return
        await websocket.accept()
        loop = asyncio.get_running_loop()
        q = HUB.subscribe(loop, job_id or None)
        try:
            await websocket.send_json({
                "type": "hello",
                "version": __version__,
                "queue": _queue_snapshot(),
                "workers": worker_registry.list_workers(),
                "workers_summary": worker_registry.summary(),
            })
            while True:
                getter = asyncio.ensure_future(q.get())
                receiver = asyncio.ensure_future(websocket.receive())
                done, pending_tasks = await asyncio.wait({getter, receiver}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending_tasks:
                    p.cancel()
                if receiver in done:
                    msg = receiver.result()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    continue
                await websocket.send_json(getter.result())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            HUB.unsubscribe(q)

    @app.websocket("/ws/worker")
    async def ws_worker(websocket: WebSocket):
        principal, revoked = _resolve_principal(websocket.headers, websocket.query_params)
        if principal is None or not principal.can("worker"):
            if revoked:
                # Accept first so the client receives close code 4003 ("token revoked").
                await websocket.accept()
                await websocket.close(code=4003, reason="token revoked")
                return
            await websocket.close(code=1008, reason="unauthorized")
            return
        await websocket.accept()
        session = None
        writer_task = None
        send_q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        try:
            reg_raw = await asyncio.wait_for(websocket.receive_text(), timeout=15.0)
            reg = json.loads(reg_raw)
            if not isinstance(reg, dict) or reg.get("type") != "register":
                await websocket.send_json({"type": "error", "error": "expected register message"})
                await websocket.close(code=1002, reason="expected register")
                return
            loop = asyncio.get_running_loop()
            try:
                session = worker_registry.register(
                    loop,
                    send_q,
                    worker_id=reg.get("worker_id"),
                    name=reg.get("name"),
                    backends=reg.get("backends"),
                    default_backend=reg.get("default_backend"),
                    default_model=reg.get("default_model"),
                    concurrency=reg.get("concurrency") or 1,
                    version=reg.get("version"),
                    token_id=principal.id,
                    token_name=principal.name,
                    websocket=websocket,
                )
                rec = token_store.get(principal.id) if not principal.is_root and principal.id != "open" else None
                if rec is not None and rec.get("status") != "active":
                    await websocket.close(code=4003, reason="token revoked")
                    return
            except ValueError as ve:
                await websocket.send_json({"type": "error", "error": str(ve)})
                await websocket.close(code=1003, reason="invalid registration")
                return
            await websocket.send_json({
                "type": "registered",
                "worker_id": session.worker_id,
                "server_version": __version__,
                "protocol_version": WORKER_PROTOCOL_VERSION,
            })
            joined_backends = ",".join(session.backends)
            print(
                f"[worker {session.name}] connected id={session.worker_id} "
                f"backends={joined_backends} concurrency={session.concurrency}",
                flush=True,
            )

            async def _writer():
                while True:
                    item = await send_q.get()
                    if item is None:
                        return
                    await websocket.send_json(item)

            writer_task = asyncio.create_task(_writer())
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                worker_registry.handle_message(session.worker_id, msg)
        except (WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
            pass
        except Exception as exc:  # noqa: BLE001
            print(scrub_secrets(f"[worker] ws error: {type(exc).__name__}: {exc}"), flush=True)
        finally:
            if writer_task is not None:
                try:
                    send_q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
                writer_task.cancel()
                try:
                    await writer_task
                except (asyncio.CancelledError, Exception):
                    pass
            if session is not None:
                worker_registry.unregister(session.worker_id, session=session)
                print(f"[worker {session.name}] disconnected id={session.worker_id}", flush=True)

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str):
        d = _job_dir(job_id)
        return _public(_read_job(d))

    @app.get("/jobs/{job_id}/input")
    def get_job_input(job_id: str):
        d = _job_dir(job_id)
        p = _resolve_job_input_image(Path(d))
        if p is None:
            raise HTTPException(status_code=404, detail="input image not available")
        return FileResponse(
            str(p),
            media_type=_input_image_media_type(p),
            filename=p.name,
            content_disposition_type="inline",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/jobs/{job_id}/files/{filename}")
    def get_file(job_id: str, filename: str):
        d = _job_dir(job_id)
        if filename not in ALLOWED_FILES:
            raise HTTPException(status_code=404, detail="file not available")
        p = _safe_path(d, "out", filename)
        if not p or not os.path.isfile(p):
            raise HTTPException(status_code=404, detail="file not ready")
        return FileResponse(p, media_type=ALLOWED_FILES[filename], filename=filename)

    @app.get("/jobs/{job_id}/build.py")
    def get_build_py(job_id: str):
        d = _job_dir(job_id)
        p = _safe_path(d, "out", "build.py")
        if not p or not os.path.isfile(p):
            raise HTTPException(status_code=404, detail="build.py not available (job did not use the Python builder)")
        return FileResponse(p, media_type="text/x-python; charset=utf-8", filename="build.py")

    @app.get("/jobs/{job_id}/log")
    def get_log(job_id: str, tail_bytes: int = MAX_LOG_TAIL_BYTES):
        d = _job_dir(job_id)
        p = _safe_path(d, "job.log")
        if not p or not os.path.isfile(p):
            # job exists but nothing logged yet: empty log, not an error
            return PlainTextResponse("", headers={"Cache-Control": "no-store"})
        limit = max(1, min(tail_bytes, MAX_LOG_TAIL_BYTES))
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            if size > limit:
                f.seek(size - limit)
            data = f.read(limit)
        text = data.decode("utf-8", errors="replace")
        if size > limit:
            # drop the partial first line of the tail
            nl = text.find("\n")
            text = "... (earlier log truncated)\n" + (text[nl + 1:] if nl >= 0 else text)
        return PlainTextResponse(text, headers={"Cache-Control": "no-store"})

    def _dashboard_response():
        if not dashboard:
            raise HTTPException(status_code=404, detail="dashboard disabled")
        html = files("sculta_gen").joinpath("assets/dashboard.html").read_text(encoding="utf-8")
        return Response(html, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/dashboard", include_in_schema=False)
    @app.get("/dashboard/", include_in_schema=False)
    @app.get("/dashboard/settings", include_in_schema=False)
    def dashboard_ui():
        return _dashboard_response()

    @app.get("/dashboard/jobs/{job_id}", include_in_schema=False)
    def dashboard_job_ui(job_id: str):
        # the SPA resolves the job client-side (and shows "job not found" itself)
        return _dashboard_response()

    _export_locks: dict[str, threading.Lock] = {}
    _export_locks_guard = threading.Lock()

    def _export_lock(key: str) -> threading.Lock:
        with _export_locks_guard:
            lk = _export_locks.get(key)
            if lk is None:
                lk = _export_locks[key] = threading.Lock()
            return lk

    def _job_sculta(d: str) -> str:
        p = _safe_path(d, "out", "model.sculta")
        if not p or not os.path.isfile(p):
            raise HTTPException(status_code=404, detail="model.sculta not available (job not completed?)")
        return p

    def _cached_generate(d: str, target_name: str, make) -> str:
        """Return out/<target_name>, generating it from model.sculta on first request (cached afterwards)."""
        src = _job_sculta(d)
        target = _safe_path(d, "out", target_name)
        if not target:
            raise HTTPException(status_code=404, detail="file not available")
        with _export_lock(target):
            if os.path.isfile(target) and os.path.getsize(target) > 0 and os.path.getmtime(target) >= os.path.getmtime(src):
                return target
            try:
                runner_bin = resolve_sculta(None)
            except ScultaNotFound as e:
                raise HTTPException(status_code=503, detail=str(e)) from None
            ok, err = make(src, target, runner_bin)
            if not ok or not os.path.isfile(target) or os.path.getsize(target) == 0:
                raise HTTPException(status_code=500, detail=("export failed: " + (err or "unknown error"))[:1000])
        return target

    @app.get("/jobs/{job_id}/export/{fmt}")
    def export_job(job_id: str, fmt: str):
        d = _job_dir(job_id)
        f = (fmt or "").lower()
        if f not in EXPORT_FORMATS:
            raise HTTPException(status_code=400, detail="unsupported format; use one of: " + ", ".join(EXPORT_FORMATS))
        path = _cached_generate(d, f"model.{f}", lambda src, dst, b: export_model(src, dst, f, binary=b))
        return FileResponse(path, media_type=EXPORT_FORMATS[f], filename=f"{job_id}.{f}",
                            headers={"Content-Disposition": f'attachment; filename="{job_id}.{f}"'})

    @app.get("/jobs/{job_id}/blueprint.svg")
    def blueprint_job(job_id: str):
        d = _job_dir(job_id)
        path = _cached_generate(d, "blueprint.svg",
                                lambda src, dst, b: draw_blueprint(src, dst, callouts=True, binary=b))
        return FileResponse(path, media_type="image/svg+xml",
                            headers={"Content-Disposition": f'inline; filename="{job_id}.svg"'})

    @app.get("/jobs/{job_id}/iterations")
    def list_iterations(job_id: str):
        d = _job_dir(job_id)
        itdir = _safe_path(d, "out", "iterations")
        if not itdir or not os.path.isdir(itdir):
            return []
        names = os.listdir(itdir)
        nums = set()
        for name in names:
            m = ITER_ANY_RE.match(name)
            if m:
                nums.add(int(m.group(1)))
        out = []
        for n in sorted(nums):
            base = f"/jobs/{job_id}/iterations"
            item: dict = {"iteration": n, "sheet_url": None, "hero_url": None, "eval": None, "eval_url": None,
                          "repairs": len([x for x in names if re.match(rf"^v{n}_repair\d+\.sculta$", x)])}
            for kind in ("sheet", "hero"):
                p = _safe_path(d, "out", "iterations", f"v{n}_{kind}.png")
                if p and os.path.isfile(p):
                    item[f"{kind}_url"] = f"{base}/v{n}_{kind}.png"
            p = _safe_path(d, "out", "iterations", f"v{n}_eval.json")
            if p and os.path.isfile(p):
                try:
                    with open(p) as f:
                        item["eval"] = json.load(f)
                    item["eval_url"] = f"{base}/v{n}_eval.json"
                except Exception:
                    item["eval"] = None
            if item["sheet_url"] or item["hero_url"] or item["eval"] is not None or f"v{n}.sculta" in names:
                out.append(item)
        return out

    @app.get("/jobs/{job_id}/iterations/{filename}")
    def get_iteration_file(job_id: str, filename: str):
        d = _job_dir(job_id)
        if not ITER_FILE_RE.match(filename):
            raise HTTPException(status_code=404, detail="file not available")
        p = _safe_path(d, "out", "iterations", filename)
        if not p or not os.path.isfile(p):
            raise HTTPException(status_code=404, detail="file not ready")
        media = "application/json" if filename.endswith(".json") else "image/png"
        return FileResponse(p, media_type=media, filename=filename)

    @app.get("/jobs")
    def list_jobs(limit: int = 50):
        jobs = []
        for jid in os.listdir(root_dir):
            p = os.path.join(root_dir, jid, "job.json")
            if JOB_ID_RE.match(jid) and os.path.exists(p):
                try:
                    jobs.append(_read_job(os.path.join(root_dir, jid)))
                except Exception:
                    pass
        jobs.sort(key=lambda j: j.get("created_at", 0), reverse=True)
        out = []
        for j in jobs[:max(0, limit)]:
            try:
                out.append(_public(j))
            except Exception:
                out.append({k: j.get(k) for k in ("job_id", "status", "provider", "model", "created_at")})
        return out

    return app
