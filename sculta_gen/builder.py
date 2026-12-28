"""Parametric Python builder: run an LLM-written build.py in a locked-down subprocess.

The LLM writes build.py using the helper library sculta_dsl (assets/sculta_dsl.py). build.py is
executed with the same interpreter in isolated mode (-I) inside a scratch directory that also
holds a copy of sculta_dsl.py. The subprocess gets a minimal environment (PATH, HOME, TMPDIR,
PYTHONDONTWRITEBYTECODE, PYTHONNOUSERSITE) and never inherits API keys or other variables.
A wall-clock timeout, a CPU limit, a file-size limit and a cap on the generated .sculta size
stop runaway scripts. Failures (syntax error, runtime error, timeout, empty or oversized output)
come back as a clean error text that the pipeline feeds to the LLM repair loop.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from importlib import resources

from .env import env_get

BUILDER_MODES = ("python", "sculta")
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MAX_SCULTA_MB = 4.0
DEFAULT_MAX_SCULTA_BYTES = int(DEFAULT_MAX_SCULTA_MB * 1024 * 1024)
MAX_ERROR_CHARS = 6000
# sculta 0.6.0 engine limits, stated in refine/repair prompts.
SCULTA_STATEMENT_LIMIT = 4096
SCULTA_FACES_PER_PART_LIMIT = 200_000
SCULTA_CONCAT_LIST_LIMIT = 512

FENCE = chr(96) * 3
_BLOCK_RE = re.compile(re.escape(FENCE) + r"[ \t]*([A-Za-z0-9_+-]*)[ \t]*\n(.*?)" + re.escape(FENCE), re.S)
_PY_LANGS = {"python", "py", "python3"}
_SCULTA_LANGS = {"sculta", "pipe"}
_META_LANGS = {"rig", "json"}

_BOOT = '''import os, runpy, sys
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
sys.argv = [os.path.join(here, "build.py")]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def dsl_source() -> str:
    return resources.files("sculta_gen").joinpath("assets/sculta_dsl.py").read_text(encoding="utf-8")


def _positive_number(raw: str, name: str) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{name} must be a positive number (got {raw!r})") from e
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{name} must be a positive number (got {raw!r})")
    return val


def configured_build_timeout_s() -> float:
    """Wall-clock timeout for build.py: $SCULTA_GEN_BUILD_TIMEOUT_S or 15 seconds."""
    raw = env_get("SCULTA_GEN_BUILD_TIMEOUT_S", default=str(DEFAULT_TIMEOUT_S))
    return _positive_number(raw, "SCULTA_GEN_BUILD_TIMEOUT_S")


def configured_max_sculta_mb() -> float:
    """Generated .sculta size cap in megabytes: $SCULTA_GEN_MAX_SCULTA_MB or 4."""
    raw = env_get("SCULTA_GEN_MAX_SCULTA_MB", default=str(int(DEFAULT_MAX_SCULTA_MB)))
    return _positive_number(raw, "SCULTA_GEN_MAX_SCULTA_MB")


def configured_max_sculta_bytes() -> int:
    """Generated .sculta size cap in bytes, derived from SCULTA_GEN_MAX_SCULTA_MB."""
    n = int(configured_max_sculta_mb() * 1024 * 1024)
    if n < 1:
        raise ValueError("SCULTA_GEN_MAX_SCULTA_MB is too small to allow any output")
    return n


SANDBOX_FSIZE_FLOOR = 16 * 1024 * 1024


def sandbox_fsize_limit(max_bytes: int) -> int:
    """RLIMIT_FSIZE for the build.py sandbox.

    Keep at least the historical 16 MB floor, and scale up with larger caps so a
    raised SCULTA_GEN_MAX_SCULTA_MB can still write past the cap and report size.
    """
    cap = max(1, int(max_bytes))
    return max(cap * 2, SANDBOX_FSIZE_FLOOR)


def normalize_builder_mode(mode: str | None) -> str:
    m = (mode or "python").strip().lower()
    if m in ("raw", "raw-sculta", "raw_sculta"):
        m = "sculta"
    if m not in BUILDER_MODES:
        raise ValueError(f"builder_mode must be one of {BUILDER_MODES}")
    return m


@dataclass
class BuildResult:
    ok: bool
    sculta: str = ""
    error: str = ""
    stdout: str = ""
    stderr: str = ""
    elapsed_s: float = 0.0
    timed_out: bool = False


def sandbox_env(workdir: str) -> dict:
    """Minimal environment for build.py: no API keys, no inherited variables."""
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/tmp",
        "TMPDIR": os.path.abspath(workdir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONIOENCODING": "utf-8",
        "LANG": "C.UTF-8",
        "SCULTA_DSL_OUT": os.path.join(os.path.abspath(workdir), "model.sculta"),
    }


def _limits(timeout: float, max_bytes: int):
    def apply():
        try:
            import resource
            cpu = int(timeout) + 2
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            fsize = sandbox_fsize_limit(max_bytes)
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except Exception:
            pass
        try:
            os.setsid()
        except Exception:
            pass
    return apply


def _clean_traceback(stderr: str, workdir: str) -> str:
    """Keep the traceback, but show paths relative to the scratch dir and drop the boot wrapper frames."""
    s = (stderr or "").replace(os.path.abspath(workdir) + os.sep, "")
    lines = s.splitlines()
    out = []
    skip = False
    for ln in lines:
        if ln.strip().startswith('File "_boot.py"'):
            skip = True
            continue
        if skip:
            # skip the source/caret lines that belong to the wrapper frame
            if ln.startswith(" ") and not ln.strip().startswith("File "):
                continue
            skip = False
        out.append(ln)
    return "\n".join(out).strip()


def run_build_py(source: str, workdir: str, timeout: float | None = None,
                 max_bytes: int | None = None, cancel_event=None) -> BuildResult:
    """Execute build.py source in the sandbox workdir and return the generated .sculta text."""
    if timeout is None:
        timeout = configured_build_timeout_s()
    if max_bytes is None:
        max_bytes = configured_max_sculta_bytes()
    timeout = float(timeout)
    max_bytes = int(max_bytes)
    workdir = os.path.abspath(workdir)
    if os.path.isdir(workdir):
        shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir, exist_ok=True)
    with open(os.path.join(workdir, "sculta_dsl.py"), "w", encoding="utf-8") as f:
        f.write(dsl_source())
    with open(os.path.join(workdir, "_boot.py"), "w", encoding="utf-8") as f:
        f.write(_BOOT)
    with open(os.path.join(workdir, "build.py"), "w", encoding="utf-8") as f:
        f.write(source if source.endswith("\n") else source + "\n")
    out_path = os.path.join(workdir, "model.sculta")
    t0 = time.time()
    timed_out = False
    try:
        proc = subprocess.Popen([sys.executable, "-I", "_boot.py"], cwd=workdir, env=sandbox_env(workdir),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors="replace", preexec_fn=_limits(timeout, max_bytes))
    except Exception as e:  # noqa: BLE001
        return BuildResult(False, error=f"could not start build.py sandbox: {type(e).__name__}: {e}")
    canceled = False
    try:
        if cancel_event is None:
            stdout, stderr = proc.communicate(timeout=timeout)
        else:
            deadline = time.time() + float(timeout)
            while True:
                if cancel_event.is_set():
                    canceled = True
                    break
                try:
                    stdout, stderr = proc.communicate(timeout=max(0.05, min(0.2, deadline - time.time())))
                    break
                except subprocess.TimeoutExpired:
                    if time.time() >= deadline:
                        raise
            if canceled:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    stdout, stderr = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:  # noqa: BLE001
                        proc.kill()
                    stdout, stderr = proc.communicate()
                from .providers.base import JobCanceledError
                raise JobCanceledError("job canceled")
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            proc.kill()
        stdout, stderr = proc.communicate()
    elapsed = round(time.time() - t0, 3)
    stdout = stdout or ""
    stderr = stderr or ""
    if timed_out:
        return BuildResult(False, error=f"build.py timed out after {timeout:g} s. The script must finish "
                                        f"within the {timeout:g} s build timeout; simplify geometry generation "
                                        "or reduce sampling so it completes in time.",
                           stdout=stdout[-2000:], stderr=stderr[-2000:], elapsed_s=elapsed, timed_out=True)
    if proc.returncode != 0:
        tb = _clean_traceback(stderr, workdir)
        if proc.returncode < 0:
            tb = (tb + f"\nbuild.py was killed by signal {-proc.returncode} (resource limit exceeded?)").strip()
        return BuildResult(False, error=("build.py failed:\n" + tb)[-MAX_ERROR_CHARS:], stdout=stdout[-2000:],
                           stderr=stderr[-4000:], elapsed_s=elapsed)
    text = ""
    if os.path.isfile(out_path):
        size = os.path.getsize(out_path)
        if size > max_bytes:
            return BuildResult(False, error=f"build.py generated a .sculta file of {size} bytes, above the "
                                            f"{max_bytes} byte limit; generate fewer statements.",
                               elapsed_s=elapsed)
        with open(out_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    if not text.strip() and stdout.strip():
        text = stdout
    if len(text.encode("utf-8")) > max_bytes:
        return BuildResult(False, error=f"build.py produced {len(text.encode('utf-8'))} bytes of .sculta, above the "
                                        f"{max_bytes} byte limit.", elapsed_s=elapsed)
    if not text.strip():
        return BuildResult(False, error="build.py finished without producing any .sculta output. Create parts with "
                                        "the sculta_dsl helpers (box, cyl, part, ...); model.sculta is written "
                                        "automatically at exit.", stdout=stdout[-2000:], elapsed_s=elapsed)
    if not text.endswith("\n"):
        text += "\n"
    return BuildResult(True, sculta=text, stdout=stdout[-2000:], stderr=stderr[-2000:], elapsed_s=elapsed)


# ------------------------------------------------------------------ response parsing
def _looks_like_python(text: str) -> bool:
    return bool(re.search(r"^\s*(from\s+sculta_dsl\s+import|import\s+sculta_dsl|def\s+\w+\(|for\s+\w+\s+in\s+)",
                          text, re.M)) or "sculta_dsl" in text


def _looks_like_sculta(text: str) -> bool:
    return bool(re.search(r"^\s*[A-Za-z_]\w*\s*=\s*[^=]", text, re.M)) and not _looks_like_python(text)


def extract_authored(text: str, preferred: str = "python") -> tuple[str, str]:
    """Return (mode, source) from an LLM response.

    mode is "python" (build.py source) or "sculta" (raw .sculta). The preferred mode wins when the
    response contains a block of that kind; otherwise the other kind is auto-detected, so a model
    that answers with a sculta block in python mode still works (and vice versa).
    """
    preferred = normalize_builder_mode(preferred)
    blocks = [(lang.lower(), body) for lang, body in _BLOCK_RE.findall(text or "")]
    py = [b for lang, b in blocks if lang in _PY_LANGS]
    sc = [b for lang, b in blocks if lang in _SCULTA_LANGS]
    untagged = [b for lang, b in blocks if lang == ""]
    if preferred == "python":
        if py:
            return "python", py[-1].strip() + "\n"
        if sc:
            return "sculta", sc[-1].strip() + "\n"
    else:
        if sc:
            return "sculta", sc[-1].strip() + "\n"
        if py:
            return "python", py[-1].strip() + "\n"
    for b in reversed(untagged):
        if _looks_like_python(b):
            return "python", b.strip() + "\n"
        if _looks_like_sculta(b):
            return "sculta", b.strip() + "\n"
    if blocks:
        others = [b for lang, b in blocks if lang not in _META_LANGS]
        if others:
            b = others[-1]
            return ("python" if _looks_like_python(b) else "sculta"), b.strip() + "\n"
        return preferred, ""
    body = (text or "").strip()
    if not body:
        return preferred, ""
    if _looks_like_python(body):
        return "python", body + "\n"
    if preferred == "python" and not _looks_like_sculta(body):
        # prose without code: treat as python so the sandbox error goes to repair
        return "python", body + "\n"
    return "sculta", body + "\n"
