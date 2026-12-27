"""Host-side wrapper for the headless Blender post-process (geometry, PBR polish, Cycles studio render)."""
from __future__ import annotations

import json
import os
import shutil
import signal
import threading
import struct
import subprocess
import tempfile
import time
from importlib import resources

from PIL import Image, ImageDraw

from .env import env_get
from .providers.base import JobCanceledError

DEFAULT_TIMEOUT_S = float(env_get("SCULTA_GEN_BLENDER_TIMEOUT", default="120"))
DEFAULT_SAMPLES = 16

_version_cache: dict[str, str | None] = {}


# ---------------------------------------------------------------- concurrency
_sem_lock = threading.Lock()
_sem: threading.BoundedSemaphore | None = None
_sem_size: int | None = None


def blender_concurrency() -> int:
    """Max simultaneous Blender processes in this server/CLI process (SCULTA_GEN_BLENDER_CONCURRENCY, default 1)."""
    try:
        n = int(env_get("SCULTA_GEN_BLENDER_CONCURRENCY", default="1"))
    except ValueError:
        n = 1
    return max(1, n)


def blender_threads() -> int | None:
    """Optional fixed Cycles thread count (SCULTA_GEN_BLENDER_THREADS); None means Blender AUTO."""
    v = env_get("SCULTA_GEN_BLENDER_THREADS")
    if not v:
        return None
    try:
        n = int(v)
    except ValueError:
        return None
    return n if n > 0 else None


def _semaphore() -> threading.BoundedSemaphore:
    global _sem, _sem_size
    n = blender_concurrency()
    with _sem_lock:
        if _sem is None or _sem_size != n:
            _sem = threading.BoundedSemaphore(n)
            _sem_size = n
        return _sem


class blender_slot:
    """Context manager limiting concurrent Blender processes; logs when a job has to wait."""

    def __init__(self, log=None, cancel_event=None):
        self.log = log or (lambda s: None)
        self.waited_s = 0.0
        self.sem = None
        self.acquired = False
        self.cancel_event = cancel_event

    def _canceled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def __enter__(self):
        self.sem = _semaphore()
        if self._canceled():
            raise JobCanceledError("job canceled")
        if not self.sem.acquire(blocking=False):
            self.log(f"Blender: waiting for a free Blender slot (SCULTA_GEN_BLENDER_CONCURRENCY={blender_concurrency()})...")
            t = time.time()
            if self.cancel_event is None:
                self.sem.acquire()
            else:
                while not self.sem.acquire(timeout=0.1):
                    if self._canceled():
                        raise JobCanceledError("job canceled")
            self.waited_s = round(time.time() - t, 2)
            self.log(f"Blender: slot acquired after waiting {self.waited_s}s")
        self.acquired = True
        if self._canceled():
            self.sem.release()
            self.acquired = False
            raise JobCanceledError("job canceled")
        return self

    def __exit__(self, *exc):
        if self.acquired and self.sem is not None:
            self.sem.release()
            self.acquired = False
        return False


def resolve_blender(explicit: str | None = None) -> str | None:
    """Blender binary: explicit > $SCULTA_GEN_BLENDER_BIN > PATH. None when not installed."""
    for cand in (explicit, env_get("SCULTA_GEN_BLENDER_BIN")):
        if cand:
            p = shutil.which(cand) or (cand if os.path.isfile(cand) else None)
            return os.path.abspath(p) if p and os.access(p, os.X_OK) else None
    return shutil.which("blender")


def blender_version(binary: str | None) -> str | None:
    if not binary:
        return None
    if binary in _version_cache:
        return _version_cache[binary]
    ver = None
    try:
        r = subprocess.run([binary, "--background", "--version"], capture_output=True, text=True, timeout=60,
                           env=clean_env(tempfile.gettempdir()))
        for ln in (r.stdout or "").splitlines():
            if ln.strip().startswith("Blender "):
                ver = ln.strip()[len("Blender "):].strip()
                break
    except Exception:  # noqa: BLE001
        ver = None
    _version_cache[binary] = ver
    return ver


def blender_script_path() -> str:
    return str(resources.files("sculta_gen").joinpath("assets/blender_post.py"))


def clean_env(workdir: str) -> dict:
    """Minimal environment for Blender: no API keys or inherited variables."""
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": os.path.abspath(workdir),
        "TMPDIR": os.path.abspath(workdir),
        "LANG": "C.UTF-8",
        "XDG_CACHE_HOME": os.path.join(os.path.abspath(workdir), ".cache"),
        "XDG_CONFIG_HOME": os.path.join(os.path.abspath(workdir), ".config"),
    }


def blender_render_enabled() -> bool:
    """Whether Blender should run the Cycles studio render (SCULTA_GEN_BLENDER_RENDER, default on)."""
    raw = env_get("SCULTA_GEN_BLENDER_RENDER")
    if not raw:
        return True
    try:
        return parse_bool(raw, default=True)
    except ValueError as e:
        raise ValueError(
            "SCULTA_GEN_BLENDER_RENDER must be true/1/yes/on or false/0/no/off "
            f"(got {raw!r})"
        ) from e


def parse_bool(value, default: bool = True) -> bool:
    """Accept true/1/yes/on vs false/0/no/off (case-insensitive). Raises ValueError otherwise."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s == "":
        return default
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"invalid boolean value: {value!r} (use true or false)")


def _read_glb_json(path: str) -> tuple[dict, bytes]:
    with open(path, "rb") as f:
        data = f.read()
    n = struct.unpack_from("<I", data, 12)[0]
    return json.loads(data[20:20 + n].decode("utf-8")), data


def restore_asset_extras(src_glb: str, dst_glb: str) -> None:
    """Blender rewrites asset.generator and drops asset.extras (sculta_unit, sculta_yup, ...): copy them back."""
    try:
        src, _ = _read_glb_json(src_glb)
        dst, data = _read_glb_json(dst_glb)
    except Exception:  # noqa: BLE001
        return
    sa = src.get("asset") or {}
    da = dst.setdefault("asset", {"version": "2.0"})
    if isinstance(sa.get("extras"), dict):
        ex = da.get("extras") if isinstance(da.get("extras"), dict) else {}
        ex.update(sa["extras"])
        da["extras"] = ex
    if sa.get("generator"):
        da["extras"] = dict(da.get("extras") or {}, postprocessed_by=da.get("generator"))
        da["generator"] = sa["generator"]
    js = json.dumps(dst, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    js += b" " * ((4 - len(js) % 4) % 4)
    n0 = struct.unpack_from("<I", data, 12)[0]
    rest = data[20 + n0:]
    body = struct.pack("<II", len(js), 0x4E4F534A) + js + rest
    tmp = dst_glb + ".tmp"
    with open(tmp, "wb") as f:
        f.write(struct.pack("<III", 0x46546C67, 2, 12 + len(body)) + body)
    os.replace(tmp, dst_glb)


def _font(size: int):
    from .sculta_runner import _font as f
    return f(size)


def stitch_tiles(tiles: list[dict], out_png: str) -> bool:
    """Stitch 4 rendered tiles into a labelled 2x2 sheet (1024x1024)."""
    ims = []
    for t in tiles:
        p = t.get("path")
        if not p or not os.path.exists(p):
            return False
        ims.append((t.get("label") or "", Image.open(p).convert("RGB")))
    if len(ims) != 4:
        return False
    w, h = ims[0][1].size
    sheet = Image.new("RGB", (2 * w, 2 * h), (242, 242, 244))
    d = ImageDraw.Draw(sheet)
    font = _font(max(14, w // 34))
    for i, (label, im) in enumerate(ims):
        x, y = (i % 2) * w, (i // 2) * h
        sheet.paste(im, (x, y))
        d.text((x + 12, y + 10), label, fill=(40, 40, 46), font=font)
    sheet.save(out_png)
    return True


def _stop_process(p: subprocess.Popen) -> None:
    """Terminate a subprocess (and its process group), escalating to SIGKILL."""
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            p.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        p.wait(timeout=3)
    except Exception:  # noqa: BLE001
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:  # noqa: BLE001
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass


def run_blender_post(input_glb: str, output_glb: str, render_png: str | None = None,
                     blender_bin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S,
                     samples: int = DEFAULT_SAMPLES, log=None, cancel_event=None, post_options=None) -> dict:
    """Run one headless Blender pass. Never raises, except JobCanceledError when *cancel_event* is set."""
    log = log or (lambda s: None)
    stats: dict = {"ok": False, "rendered": False}
    from .delivery import prepare, options, digest
    opts = options(post_options)
    render_on = blender_render_enabled() and opts["studio_render"]
    if not render_on:
        render_png = None
        stats["render_disabled"] = True
    binary = resolve_blender(blender_bin)
    if not binary and (render_png or post_options is None):
        stats["error"] = "blender not installed"
        return stats
    if not os.path.isfile(input_glb):
        stats["error"] = f"input GLB missing: {input_glb}"
        return stats
    work = tempfile.mkdtemp(prefix="sculta_blender_")
    t0 = time.time()
    slot = None
    try:
        prepared = os.path.join(work, "prepared.glb")
        try:
            stats.update(prepare(input_glb, prepared, opts))
        except Exception as exc:
            stats["error"] = f"Invalid delivery candidate: {exc}"
            return stats
        stats["postprocess_elapsed_s"] = round(time.time()-t0, 3)
        if post_options is not None and not render_png and "error" not in stats:
            shutil.copyfile(prepared, output_glb)
            stats["ok"] = True
            return stats
        out_tmp = os.path.join(work, "post.glb")
        tiles_dir = os.path.join(work, "tiles")
        stats_path = os.path.join(work, "stats.json")
        script = os.path.join(work, "blender_post.py")
        shutil.copyfile(blender_script_path(), script)
        cmd = [binary, "--background", "--factory-startup", "--python", script, "--",
               os.path.abspath(prepared), out_tmp]
        if render_png:
            cmd.append(os.path.abspath(render_png))
            cmd += ["--tiles-dir", tiles_dir, "--samples", str(int(samples))]
        cmd += ["--json-stats", stats_path]
        threads = blender_threads()
        if threads:
            cmd += ["--threads", str(threads)]
        slot = blender_slot(log, cancel_event)
        slot.__enter__()
        t0 = time.time()  # the timeout covers Blender itself, not the wait for a slot
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 env=clean_env(work), cwd=work, start_new_session=True)
            try:
                if cancel_event is None:
                    so, se = p.communicate(timeout=timeout)
                else:
                    deadline = time.time() + float(timeout)
                    while True:
                        if cancel_event.is_set():
                            _stop_process(p)
                            p.communicate()
                            log("Blender: terminated because the job was canceled")
                            raise JobCanceledError("job canceled")
                        try:
                            so, se = p.communicate(timeout=max(0.05, min(0.2, deadline - time.time())))
                            break
                        except subprocess.TimeoutExpired:
                            if time.time() >= deadline:
                                raise
                rc = p.returncode
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    p.kill()
                p.communicate()
                stats["error"] = f"blender timed out after {timeout:g}s"
                return stats
        except OSError as e:
            stats["error"] = f"cannot start blender: {e}"
            return stats
        if os.path.exists(stats_path):
            try:
                with open(stats_path) as f:
                    stats.update(json.load(f))
            except Exception:  # noqa: BLE001
                pass
        # Blender can exit with code 0 even when the Python script raised, so require the stats file too
        if rc != 0 or not os.path.exists(out_tmp) or os.path.getsize(out_tmp) == 0 or not os.path.exists(stats_path):
            tail = "\n".join(((se or "") + "\n" + (so or "")).strip().splitlines()[-8:])
            stats["ok"] = False
            stats["error"] = f"blender exited with code {rc}: {tail[:1200]}"
            return stats
        if "error" in stats or digest(prepared) != digest(out_tmp):
            stats.update(ok=False, error="Preview pipeline changed or failed to validate GLB")
            return stats
        shutil.copyfile(prepared, output_glb)
        stats["ok"] = True
        if render_png:
            stats["rendered"] = stitch_tiles(stats.get("tiles") or [], render_png)
        stats.pop("tiles", None)
        return stats
    finally:
        if slot is not None:
            slot.__exit__(None, None, None)
            stats["semaphore_wait_s"] = slot.waited_s
        stats["elapsed_s"] = round(time.time() - t0, 2)
        shutil.rmtree(work, ignore_errors=True)
