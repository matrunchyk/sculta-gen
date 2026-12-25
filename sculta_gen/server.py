"""Thin FastAPI HTTP service: POST /jobs, GET /jobs/{id}, file downloads, optional /dashboard UI."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from . import __version__
from .pipeline import GenOptions, INPUT_MODES, generate_model
from .postprocess import blender_concurrency, blender_threads, blender_version, parse_bool, resolve_blender
from .providers import PROVIDERS, configured_providers, normalize_provider
from .sculta_runner import EXPORT_FORMATS, ScultaNotFound, draw_blueprint, export_model, resolve_sculta, sculta_version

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


def _public(job: dict) -> dict:
    jid = job["job_id"]
    d = os.path.join(jobs_dir(), jid)
    out = {k: job.get(k) for k in ("job_id", "status", "provider", "model", "iters", "input_mode",
                                   "iteration", "stage", "error", "created_at", "started_at", "finished_at")}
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
    out["lint"] = job.get("lint") or (metrics or {}).get("lint")
    pp = job.get("postprocess")
    if metrics is not None and isinstance(metrics.get("postprocess"), bool):
        pp = metrics.get("postprocess")
    out["postprocess"] = True if pp is None else bool(pp)
    out["postprocess_stats"] = (metrics or {}).get("postprocess_stats")
    files = {}
    for name in ALLOWED_FILES:
        p = _safe_path(d, "out", name)
        if p and os.path.isfile(p):
            files[name] = f"/jobs/{jid}/files/{name}"
    out["files"] = files
    return out


_SECRET_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.I)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization|x-api-key|x-goog-api-key|api[-_]?key)\b(\s*[:=]\s*|\s+)([^\s,;'\"}]+(?:\s+[^\s,;'\"}]+)?)")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}")


def scrub_secrets(text: str) -> str:
    """Remove API keys / tokens / auth header values from a log line (defense in depth)."""
    s_ = str(text)
    vals = set()
    for k, v in os.environ.items():
        if v and len(v) >= 6 and _SECRET_ENV_RE.search(k):
            vals.add(v)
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


def _run_job(job_id: str, image_path: str, opts: GenOptions, d: str) -> None:
    t0 = time.time()
    log = _make_logger(job_id, d)
    _update_job(d, status="running", started_at=t0, stage="starting")
    log(f"START job={job_id} provider={opts.provider} model={opts.model} iters={opts.iters} "
        f"input_mode={opts.input_mode} effort={opts.effort or 'default'}")

    def progress(p: dict):
        changes = {"iteration": p.get("iteration"), "stage": p.get("stage")}
        if "lint" in p:
            changes["lint"] = p["lint"]
        _update_job(d, **changes)

    try:
        m = generate_model(image_path, opts, progress=progress, log=log)
        g = (m or {}).get("glb") or {}
        # Write the final DONE line before publishing the terminal status, so a client
        # that sees "completed"/"failed" and then reads /log always finds the whole log.
        log(f"DONE job={job_id} status=completed elapsed={round(time.time() - t0, 1)}s "
            f"final_iteration={(m or {}).get('final_iteration')} faces={g.get('faces')} "
            f"watertight={g.get('watertight')} glb_bytes={g.get('glb_bytes')}")
        _update_job(d, status="completed", stage="completed", finished_at=time.time())
    except Exception as e:  # noqa: BLE001
        log("FAILED: " + traceback.format_exc().rstrip())
        log(f"DONE job={job_id} status=failed elapsed={round(time.time() - t0, 1)}s")
        _update_job(d, status="failed", stage="failed", finished_at=time.time(),
                    error=scrub_secrets(f"{type(e).__name__}: {e}")[:2000])


def create_app(jobs_root: str | None = None, workers: int | None = None, dashboard: bool = False) -> FastAPI:
    if jobs_root:
        os.environ["SCULTA_GEN_JOBS_DIR"] = jobs_root
    os.makedirs(jobs_dir(), exist_ok=True)
    n_workers = max(1, workers or int(os.environ.get("SCULTA_GEN_WORKERS", "2")))
    pool = ThreadPoolExecutor(max_workers=n_workers)
    dashboard = bool(dashboard)
    app = FastAPI(title="sculta-gen", version=__version__)

    @app.on_event("startup")
    def _recover():
        # jobs interrupted by a restart are marked failed
        root = jobs_dir()
        for jid in os.listdir(root):
            d = os.path.join(root, jid)
            if JOB_ID_RE.match(jid) and os.path.exists(os.path.join(d, "job.json")):
                try:
                    job = _read_job(d)
                    if job.get("status") in ("queued", "running"):
                        _update_job(d, status="failed", error="interrupted by server restart")
                except Exception:
                    pass

    @app.get("/health")
    def health():
        try:
            b = resolve_sculta(None)
            info = {"sculta_bin": b, "sculta_version": sculta_version(b)}
        except ScultaNotFound as e:
            info = {"sculta_bin": None, "sculta_error": str(e)}
        bb = resolve_blender(None)
        bv = blender_version(bb) if bb else None
        info.update({"blender_available": bool(bb and bv), "blender_version": bv,
                     "blender_concurrency": blender_concurrency(), "blender_threads": blender_threads()})
        return {"status": "ok", **info, "providers": list(PROVIDERS),
                "providers_configured": configured_providers(), "jobs_dir": jobs_dir(),
                "dashboard": dashboard, "version": __version__, "workers": n_workers}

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
        lint_profile: str = Form(""),
    ):
        prov = normalize_provider(provider)
        if prov not in PROVIDERS:
            raise HTTPException(status_code=400, detail=f"unknown provider; choose one of {list(PROVIDERS)}")
        if not PROVIDERS[prov]().available:
            raise HTTPException(status_code=400, detail=f"{PROVIDERS[prov].env_key} is not set on the server")
        if input_mode not in INPUT_MODES:
            raise HTTPException(status_code=400, detail=f"input_mode must be one of {list(INPUT_MODES)}")
        bm = (builder_mode or "python").strip().lower()
        if bm not in ("python", "sculta"):
            raise HTTPException(status_code=400, detail="builder_mode must be python or sculta")
        try:
            pp = parse_bool(postprocess, True)
        except ValueError:
            raise HTTPException(status_code=400, detail="postprocess must be true or false") from None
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
        d = os.path.join(jobs_dir(), job_id)
        os.makedirs(os.path.join(d, "out"))
        image_path = os.path.join(d, "input" + ext)
        with open(image_path, "wb") as f:
            f.write(data)
        try:
            from PIL import Image
            with Image.open(image_path) as im:
                im.verify()
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise HTTPException(status_code=400, detail="uploaded file is not a valid image")

        opts = GenOptions(provider=prov, model=model, out_dir=os.path.join(d, "out"), iters=iters,
                          max_repairs=max(0, max_repairs), prompt=prompt, input_mode=input_mode,
                          effort=effort or None, max_tokens=max_tokens or None, max_image_size=max_image_size,
                          builder_mode=bm, postprocess=pp, lint_profile=lp)
        job = {"job_id": job_id, "status": "queued", "provider": prov, "model": model, "iters": iters,
               "input_mode": input_mode, "iteration": 0, "stage": "queued", "error": None,
               "created_at": time.time(), "updated_at": time.time(), "builder_mode": bm, "postprocess": pp}
        _write_job(d, job)
        _make_logger(job_id, d)(f"QUEUED job={job_id} provider={prov} model={model} iters={iters} "
                               f"input_mode={input_mode} effort={effort or 'default'} postprocess={pp}")
        pool.submit(_run_job, job_id, image_path, opts, d)
        return JSONResponse(status_code=202, content={**_public(job), "status_url": f"/jobs/{job_id}"})


    @app.websocket("/ws")
    async def ws_events(websocket: WebSocket, job_id: str | None = None):
        await websocket.accept()
        loop = asyncio.get_running_loop()
        q = HUB.subscribe(loop, job_id or None)
        try:
            await websocket.send_json({"type": "hello", "version": __version__})
            while True:
                getter = asyncio.ensure_future(q.get())
                receiver = asyncio.ensure_future(websocket.receive())
                done, pending = await asyncio.wait({getter, receiver}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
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

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str):
        d = _job_dir(job_id)
        return _public(_read_job(d))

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
        root = jobs_dir()
        jobs = []
        for jid in os.listdir(root):
            p = os.path.join(root, jid, "job.json")
            if JOB_ID_RE.match(jid) and os.path.exists(p):
                try:
                    jobs.append(_read_job(os.path.join(root, jid)))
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
