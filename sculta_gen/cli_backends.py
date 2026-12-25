"""Shared headless CLI subscription backends: codex (primary), claude, agent."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .env import env_get

BACKENDS = ("codex", "claude", "agent")
BACKEND_ALIASES = {
    "codex": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "agent": "agent",
    "cursor-agent": "agent",
    "grok": "agent",
}
_BIN_ENV = {
    "codex": (("SCULTA_GEN_CODEX_BIN", "SCULTA_CODEX_BIN"), ("codex",)),
    "claude": (("SCULTA_GEN_CLAUDE_BIN", "SCULTA_CLAUDE_BIN"), ("claude",)),
    "agent": (("SCULTA_GEN_AGENT_BIN", "SCULTA_AGENT_BIN"), ("agent", "cursor-agent")),
}
_EFFORT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,24}$")
_DATA_URL_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.S)
_EXT_BY_MIME = {
    "png": ".png",
    "jpeg": ".jpg",
    "jpg": ".jpg",
    "webp": ".webp",
    "gif": ".gif",
}
_RATE_LIMIT_RE = re.compile(
    r"(?i)("
    r"rate[\s_-]*limit|"
    r"too many requests|"
    r"\bhttp\s*429\b|\bstatus\s*429\b|\berror\s*429\b|"
    r"quota\s+exceeded|"
    r"exceeded\s+your\s+(?:current\s+)?quota|"
    r"insufficient_quota|"
    r"usage\s+limit|"
    r"limit\s+(?:reached|exceeded)|"
    r"hit\s+your\s+(?:usage\s+)?limit|"
    r"5[- ]hour\s+limit|"
    r"weekly\s+limit|"
    r"credit\s+balance\s+is\s+too\s+low"
    r")"
)
_RETRY_HEADER_RE = re.compile(r"(?i)retry[\s_-]*after\s*[:=]?\s*(\d+(?:\.\d+)?)")
_RETRY_COMPOSITE_RE = re.compile(
    r"(?i)(?:try\s+again|retry|resets?|available)\s+in\s+(?:(\d+)\s*h(?:ours?|rs?)?\s*)?(?:(\d+)\s*m(?:in(?:utes?)?)?\s*)?(?:(\d+(?:\.\d+)?)\s*s(?:ec(?:onds?)?)?)?"
)
_CODEX_IGNORED_CFG_RE = re.compile(r"(?i)codex is ignoring \d+ unrecognized configuration setting")
MAX_IMAGE_BYTES = 50 * 1024 * 1024


class CLIBackendError(RuntimeError):
    """Raised when a CLI backend fails."""

    def __init__(self, message: str, backend: str = "", returncode: int | None = None):
        super().__init__(message)
        self.backend = backend
        self.returncode = returncode


class CLIRateLimitError(CLIBackendError):
    """Raised when a CLI backend reports subscription rate limit or quota exhaustion."""

    def __init__(self, message: str, retry_after: float | None = None, backend: str = "",
                 returncode: int | None = None):
        super().__init__(message, backend=backend, returncode=returncode)
        self.retry_after = retry_after


@dataclass
class CLIResult:
    text: str
    backend: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = "stop"


def parse_retry_after(text: str) -> float | None:
    """Best-effort parse of Retry-After seconds from error text."""
    if not text:
        return None
    m = _RETRY_HEADER_RE.search(text)
    if m:
        try:
            val = float(m.group(1))
            if val >= 0:
                return val
        except ValueError:
            pass
    for m in _RETRY_COMPOSITE_RE.finditer(text):
        h, mi, s = m.group(1), m.group(2), m.group(3)
        if not (h or mi or s):
            continue
        total = (int(h) * 3600 if h else 0) + (int(mi) * 60 if mi else 0) + (float(s) if s else 0.0)
        if total > 0:
            return total
    return None


def is_rate_limit_text(text: str) -> bool:
    return bool(text and _RATE_LIMIT_RE.search(text))


def normalize_backend(name: str) -> str:
    n = (name or "").strip().lower()
    if n in BACKEND_ALIASES:
        return BACKEND_ALIASES[n]
    raise ValueError(f"unknown CLI backend {name!r}; choose one of {', '.join(BACKENDS)}")


def parse_model_spec(spec: str | None, default_backend: str = "codex") -> tuple[str, str | None]:
    """Parse '<backend>' or '<backend>/<model>' (or '<backend>:<model>').

    If no backend prefix is present, route the string as a model name for default_backend.
    """
    raw = (spec or "").strip()
    if not raw:
        return normalize_backend(default_backend), None
    for sep in ("/", ":"):
        if sep in raw:
            prefix, rest = raw.split(sep, 1)
            p_low = prefix.strip().lower()
            if p_low in BACKEND_ALIASES:
                model = rest.strip() or None
                return BACKEND_ALIASES[p_low], model
            raise ValueError(
                f"unknown CLI backend prefix {prefix!r} in model spec {spec!r}; "
                f"choose one of {', '.join(BACKENDS)}"
            )
    low = raw.lower()
    if low in BACKEND_ALIASES:
        return BACKEND_ALIASES[low], None
    return normalize_backend(default_backend), raw


def resolve_backend_bin(backend: str) -> str | None:
    b = normalize_backend(backend)
    env_vars, names = _BIN_ENV[b]
    explicit = env_get(*env_vars)
    if explicit:
        found = shutil.which(explicit) or (explicit if os.path.isfile(explicit) and os.access(explicit, os.X_OK) else None)
        return found
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def detect_backends() -> dict[str, dict[str, Any]]:
    """Return availability map for all supported CLI backends."""
    out: dict[str, dict[str, Any]] = {}
    for b in BACKENDS:
        path = resolve_backend_bin(b)
        out[b] = {"available": bool(path), "path": path}
    return out


def available_backends() -> list[str]:
    return [b for b, info in detect_backends().items() if info["available"]]


def _decode_data_url(url: str, tmpdir: str, idx: int) -> str:
    m = _DATA_URL_RE.match(url.strip())
    if not m:
        raise ValueError(f"unsupported image_url format (expected data:image/...;base64,...)")
    subtype = m.group(1).lower()
    b64 = re.sub(r"\s+", "", m.group(2))
    raw = base64.b64decode(b64, validate=False)
    if not raw:
        raise ValueError("empty base64 image payload")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("decoded image exceeds maximum allowed size")
    ext = _EXT_BY_MIME.get(subtype, ".png")
    path = os.path.join(tmpdir, f"image_{idx:03d}{ext}")
    with open(path, "wb") as f:
        f.write(raw)
    return path


def _copy_local_image(src: str, tmpdir: str, idx: int) -> str:
    if not src or not os.path.isfile(src):
        raise ValueError(f"image file not found: {src!r}")
    ext = os.path.splitext(src)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".png"
    dst = os.path.join(tmpdir, f"image_{idx:03d}{ext}")
    shutil.copyfile(src, dst)
    return dst


def extract_prompt_and_images(
    messages: list[dict[str, Any]],
    tmpdir: str,
    system: str | None = None,
) -> tuple[str, str, list[str]]:
    """Flatten OpenAI-style or canonical sculta-gen messages into (system, prompt, image_paths)."""
    sys_parts: list[str] = []
    if system and system.strip():
        sys_parts.append(system.strip())
    turns: list[tuple[str, str]] = []
    images: list[str] = []
    img_idx = 0

    for msg in messages or []:
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        texts: list[str] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    texts.append(part)
                    continue
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").lower()
                if ptype == "text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif ptype == "image_url":
                    iu = part.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else "")
                    if not isinstance(url, str) or not url:
                        continue
                    img_idx += 1
                    if url.startswith("data:image/"):
                        images.append(_decode_data_url(url, tmpdir, img_idx))
                    elif url.startswith("file://"):
                        images.append(_copy_local_image(url[7:], tmpdir, img_idx))
                    else:
                        raise ValueError("image_url must be a data:image/...;base64,... URL")
                elif ptype == "image" and isinstance(part.get("path"), str):
                    img_idx += 1
                    images.append(_copy_local_image(part["path"], tmpdir, img_idx))
        joined = "\n".join(t for t in texts if t)
        if role == "system":
            if joined.strip():
                sys_parts.append(joined.strip())
        elif joined or content:
            turns.append((role, joined))

    sys_text = "\n\n".join(sys_parts)
    if len(turns) == 1 and turns[0][0] == "user":
        prompt_text = turns[0][1]
    else:
        chunks = []
        for role, text in turns:
            label = {"user": "User", "assistant": "Assistant", "tool": "Tool"}.get(role, role.capitalize())
            chunks.append(f"[{label}]\n{text}")
        prompt_text = "\n\n".join(chunks)
    return sys_text, prompt_text, images


def build_codex_cmd(
    bin_path: str,
    model: str | None = None,
    effort: str | None = None,
    image_paths: list[str] | None = None,
    last_message_path: str | None = None,
) -> list[str]:
    cmd = [
        bin_path,
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "-s",
        "read-only",
        "--color",
        "never",
        "--json",
    ]
    if model:
        cmd += ["-m", model]
    if effort and _EFFORT_RE.match(effort):
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    if last_message_path:
        cmd += ["-o", last_message_path]
    for img in image_paths or []:
        cmd += ["-i", img]
    cmd.append("-")
    return cmd


def build_claude_cmd(
    bin_path: str,
    model: str | None = None,
    effort: str | None = None,
    system: str | None = None,
    image_paths: list[str] | None = None,
    add_dir: str | None = None,
) -> list[str]:
    cmd = [
        bin_path,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--no-session-persistence",
    ]
    if image_paths and add_dir:
        cmd += ["--tools", "Read", "--allowedTools", "Read", "--add-dir", add_dir]
    else:
        cmd += ["--tools", ""]
    if model:
        cmd += ["--model", model]
    if effort and _EFFORT_RE.match(effort):
        cmd += ["--effort", effort]
    if system and system.strip():
        cmd += ["--system-prompt", system.strip()]
    return cmd


def build_agent_cmd(
    bin_path: str,
    model: str | None = None,
    effort: str | None = None,
    system: str | None = None,
    image_paths: list[str] | None = None,
    add_dir: str | None = None,
) -> list[str]:
    cmd = [
        bin_path,
        "-p",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--no-memory",
        "--no-subagents",
        "--no-plan",
    ]
    if model:
        cmd += ["-m", model]
    if effort and _EFFORT_RE.match(effort):
        cmd += ["--effort", effort]
    if system and system.strip():
        cmd += ["--system-prompt", system.strip()]
    if image_paths and add_dir:
        cmd += ["--add-dir", add_dir]
    else:
        cmd += ["--disallowed-tools", "Bash,Write,Edit,Delete"]
    return cmd


def _format_cli_prompt(backend: str, system: str, prompt: str, image_paths: list[str]) -> str:
    parts: list[str] = []
    if backend == "codex" and system.strip():
        parts.append(f"<system_instructions>\n{system.strip()}\n</system_instructions>")
    if image_paths and backend in ("claude", "agent"):
        listing = "\n".join(f"- {p}" for p in image_paths)
        parts.append(
            "Please inspect the following local image file(s) using your file read tool before answering:\n"
            + listing
        )
    if prompt:
        parts.append(prompt)
    return "\n\n".join(parts)


def _norm_usage(raw: dict[str, Any] | None) -> dict[str, Any]:
    u = raw or {}
    inp = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
    cached = int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or u.get("cached_tokens") or 0)
    write = int(u.get("cache_write_input_tokens") or u.get("cache_creation_input_tokens") or u.get("cache_write_tokens") or 0)
    out = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
    reasoning = u.get("reasoning_output_tokens")
    if reasoning is None:
        reasoning = u.get("reasoning_tokens")
    total = int(u.get("total_tokens") or (inp + out))
    return {
        "input_tokens": inp,
        "cached_tokens": cached,
        "cache_write_tokens": write,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
        "total_tokens": total,
        "raw": u,
    }


def _emit_delta(delta: str, chunks: list[str], on_chunk: Callable[[str], None] | None) -> None:
    if not delta:
        return
    chunks.append(delta)
    if on_chunk:
        try:
            on_chunk(delta)
        except Exception:  # noqa: BLE001
            pass


def parse_codex_line(
    line: str,
    chunks: list[str],
    state: dict[str, Any],
    on_chunk: Callable[[str], None] | None = None,
) -> None:
    s = line.strip()
    if not s:
        return
    if not s.startswith("{"):
        state["raw_lines"].append(s)
        return
    try:
        ev = json.loads(s)
    except json.JSONDecodeError:
        state["raw_lines"].append(s)
        return
    if not isinstance(ev, dict):
        return
    etype = ev.get("type")
    if etype == "turn.completed" and isinstance(ev.get("usage"), dict):
        state["usage"] = _norm_usage(ev["usage"])
    elif etype in ("turn.failed", "error"):
        err = ev.get("error")
        msg = err.get("message") if isinstance(err, dict) else (ev.get("message") or str(err or ""))
        if msg and not _CODEX_IGNORED_CFG_RE.search(msg):
            state["errors"].append(str(msg))
    elif etype in ("agent_message.delta", "response.output_text.delta"):
        delta = ev.get("delta")
        if isinstance(delta, str) and delta:
            state["saw_delta"] = True
            _emit_delta(delta, chunks, on_chunk)
    elif etype in ("item.delta", "item.updated"):
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        delta = ev.get("delta")
        if isinstance(delta, str) and delta:
            state["saw_delta"] = True
            _emit_delta(delta, chunks, on_chunk)
        elif item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            prev = state.get("partial_text", "")
            cur = item["text"]
            if len(cur) > len(prev) and cur.startswith(prev):
                state["saw_delta"] = True
                state["partial_text"] = cur
                _emit_delta(cur[len(prev):], chunks, on_chunk)
    elif etype == "item.completed":
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        itype = item.get("type")
        if itype == "agent_message" and isinstance(item.get("text"), str):
            text = item["text"]
            if not state.get("saw_delta"):
                if chunks:
                    _emit_delta("\n", chunks, on_chunk)
                _emit_delta(text, chunks, on_chunk)
            else:
                state["completed_texts"].append(text)
            state["partial_text"] = ""
        elif itype == "error":
            msg = str(item.get("message") or "")
            if msg and not _CODEX_IGNORED_CFG_RE.search(msg):
                state["errors"].append(msg)


def parse_stream_json_line(
    line: str,
    chunks: list[str],
    state: dict[str, Any],
    on_chunk: Callable[[str], None] | None = None,
) -> None:
    """Parse stream-json lines emitted by claude / agent CLIs."""
    s = line.strip()
    if not s:
        return
    if not s.startswith("{"):
        state["raw_lines"].append(s)
        return
    try:
        ev = json.loads(s)
    except json.JSONDecodeError:
        state["raw_lines"].append(s)
        return
    if not isinstance(ev, dict):
        return
    etype = ev.get("type")
    if etype == "stream_event":
        inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
        if inner.get("type") == "content_block_delta":
            delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                state["saw_delta"] = True
                _emit_delta(delta["text"], chunks, on_chunk)
    elif etype == "content_block_delta":
        delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
        if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
            state["saw_delta"] = True
            _emit_delta(delta["text"], chunks, on_chunk)
    elif etype == "text_delta" and isinstance(ev.get("text"), str):
        state["saw_delta"] = True
        _emit_delta(ev["text"], chunks, on_chunk)
    elif etype == "assistant":
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        parts = msg.get("content")
        if isinstance(parts, list):
            for p in parts:
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
                    state["assistant_texts"].append(p["text"])
                    if not state.get("saw_delta"):
                        _emit_delta(p["text"], chunks, on_chunk)
        elif isinstance(ev.get("text"), str):
            state["assistant_texts"].append(ev["text"])
            if not state.get("saw_delta"):
                _emit_delta(ev["text"], chunks, on_chunk)
    elif etype == "result":
        if isinstance(ev.get("usage"), dict):
            state["usage"] = _norm_usage(ev["usage"])
        if ev.get("is_error"):
            err = ev.get("result") or ev.get("error") or ev.get("errors") or "CLI error"
            state["errors"].append(err if isinstance(err, str) else json.dumps(err)[:500])
        elif isinstance(ev.get("result"), str) and not chunks:
            _emit_delta(ev["result"], chunks, on_chunk)
    elif etype == "error":
        err = ev.get("error")
        msg = err.get("message") if isinstance(err, dict) else (ev.get("message") or str(err or ""))
        if msg:
            state["errors"].append(str(msg))


def run_cli_backend(
    model_spec: str | None,
    messages: list[dict[str, Any]],
    *,
    system: str | None = None,
    effort: str | None = None,
    timeout: float = 1800.0,
    default_backend: str = "codex",
    on_chunk: Callable[[str], None] | None = None,
    bin_path: str | None = None,
    cancel_event: threading.Event | None = None,
) -> CLIResult:
    """Execute one headless turn against codex, claude, or agent and stream text deltas."""
    backend, model = parse_model_spec(model_spec, default_backend=default_backend)
    exe = bin_path or resolve_backend_bin(backend)
    if not exe:
        raise CLIBackendError(f"CLI backend {backend!r} is not installed on PATH", backend=backend)
    if cancel_event and cancel_event.is_set():
        raise CLIBackendError(f"{backend} CLI cancelled", backend=backend)

    t0 = time.time()
    tmpdir = tempfile.mkdtemp(prefix="sculta_cli_")
    try:
        sys_text, prompt_text, image_paths = extract_prompt_and_images(messages, tmpdir, system=system)
        full_prompt = _format_cli_prompt(backend, sys_text, prompt_text, image_paths)
        last_msg_path = os.path.join(tmpdir, "last_message.txt") if backend == "codex" else None

        if backend == "codex":
            cmd = build_codex_cmd(exe, model=model, effort=effort, image_paths=image_paths,
                                  last_message_path=last_msg_path)
        elif backend == "claude":
            cmd = build_claude_cmd(exe, model=model, effort=effort, system=sys_text,
                                   image_paths=image_paths, add_dir=tmpdir)
        else:
            cmd = build_agent_cmd(exe, model=model, effort=effort, system=sys_text,
                                  image_paths=image_paths, add_dir=tmpdir)

        env = dict(os.environ)
        env.setdefault("NO_COLOR", "1")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=tmpdir,
        )

        stderr_lines: list[str] = []

        def _read_stderr() -> None:
            assert proc.stderr is not None
            for ln in proc.stderr:
                stderr_lines.append(ln.rstrip("\r\n"))

        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stderr_thread.start()

        assert proc.stdin is not None
        try:
            proc.stdin.write(full_prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

        chunks: list[str] = []
        state: dict[str, Any] = {
            "usage": _norm_usage({}),
            "errors": [],
            "raw_lines": [],
            "saw_delta": False,
            "partial_text": "",
            "completed_texts": [],
            "assistant_texts": [],
        }

        timed_out = False
        cancelled = False
        stop_watch = threading.Event()

        def _killer() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        def _cancel_watcher() -> None:
            nonlocal cancelled
            assert cancel_event is not None
            while not stop_watch.wait(0.1):
                if cancel_event.is_set():
                    cancelled = True
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return

        timer = threading.Timer(float(timeout), _killer) if timeout and timeout > 0 else None
        cancel_thread = threading.Thread(target=_cancel_watcher, daemon=True) if cancel_event is not None else None
        if timer:
            timer.start()
        if cancel_thread:
            cancel_thread.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                if backend == "codex":
                    parse_codex_line(line, chunks, state, on_chunk=on_chunk)
                else:
                    parse_stream_json_line(line, chunks, state, on_chunk=on_chunk)
            proc.wait()
        finally:
            stop_watch.set()
            if timer:
                timer.cancel()
            if cancel_thread:
                cancel_thread.join(timeout=1.0)
            stderr_thread.join(timeout=2.0)

        stderr_text = "\n".join(stderr_lines).strip()
        text = "".join(chunks)

        if not text and last_msg_path and os.path.isfile(last_msg_path):
            try:
                fallback = open(last_msg_path, encoding="utf-8", errors="replace").read().strip()
                if fallback:
                    _emit_delta(fallback, chunks, on_chunk)
                    text = fallback
            except OSError:
                pass
        if not text and state["assistant_texts"]:
            text = "\n".join(state["assistant_texts"])
        if not text and state["raw_lines"] and proc.returncode == 0 and backend == "agent":
            text = "\n".join(state["raw_lines"]).strip()

        diag = "\n".join(part for part in ("; ".join(state["errors"]), stderr_text) if part).strip()

        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            raise CLIBackendError(f"{backend} CLI cancelled", backend=backend)

        if timed_out:
            raise CLIBackendError(f"{backend} CLI timed out after {timeout}s", backend=backend)

        if proc.returncode != 0 or (state["errors"] and not text.strip()):
            combined = diag or f"{backend} CLI exited with code {proc.returncode}"
            if is_rate_limit_text(combined):
                raise CLIRateLimitError(
                    f"{backend}: {combined[:800]}",
                    retry_after=parse_retry_after(combined),
                    backend=backend,
                    returncode=proc.returncode,
                )
            raise CLIBackendError(
                f"{backend}: {combined[:800]}",
                backend=backend,
                returncode=proc.returncode,
            )

        if not text.strip() and is_rate_limit_text(diag):
            raise CLIRateLimitError(
                f"{backend}: {diag[:800]}",
                retry_after=parse_retry_after(diag),
                backend=backend,
                returncode=proc.returncode,
            )

        usage = state["usage"]
        usage["elapsed_s"] = round(time.time() - t0, 2)
        usage["attempts"] = 1
        usage["finish_reason"] = "stop"
        model_label = f"{backend}/{model}" if model else backend
        return CLIResult(text=text, backend=backend, model=model_label, usage=usage, finish_reason="stop")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
