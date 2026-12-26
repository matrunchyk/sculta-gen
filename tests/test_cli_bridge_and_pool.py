"""Tests for CLI subscription backends, local OpenAI-compatible bridge, and persistent job pool."""
from __future__ import annotations

import base64
import json
import os
import stat
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen.bridge import create_bridge_app
from sculta_gen.cli import build_bridge_parser, build_parser
from sculta_gen.cli_backends import (
    CLIBackendError,
    CLIRateLimitError,
    CLIResult,
    build_agent_cmd,
    build_claude_cmd,
    build_codex_cmd,
    extract_prompt_and_images,
    is_rate_limit_text,
    parse_codex_line,
    parse_model_spec,
    parse_retry_after,
    parse_stream_json_line,
    run_cli_backend,
)
from sculta_gen.providers import RateLimitError, get_provider
from sculta_gen.providers.cli_provider import CLIProvider
from sculta_gen.providers.openai_provider import OpenAICompatProvider


@pytest.fixture
def png_path(tmp_path):
    p = tmp_path / "sample.png"
    Image.new("RGB", (32, 32), (255, 0, 0)).save(p)
    return str(p)


@pytest.fixture
def png_data_url(png_path):
    raw = open(png_path, "rb").read()
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


# ------------------------------------------------------------------ cli_backends
def test_parse_model_spec():
    assert parse_model_spec("codex") == ("codex", None)
    assert parse_model_spec("codex/gpt-5.4") == ("codex", "gpt-5.4")
    assert parse_model_spec("codex:o3") == ("codex", "o3")
    assert parse_model_spec("claude") == ("claude", None)
    assert parse_model_spec("claude/opus") == ("claude", "opus")
    assert parse_model_spec("agent") == ("agent", None)
    assert parse_model_spec("cursor-agent/auto") == ("agent", "auto")
    assert parse_model_spec("gpt-5.4", default_backend="codex") == ("codex", "gpt-5.4")
    assert parse_model_spec("", default_backend="claude") == ("claude", None)
    with pytest.raises(ValueError):
        parse_model_spec("unknown/model")


def test_command_builders():
    codex_cmd = build_codex_cmd(
        "/opt/homebrew/bin/codex",
        model="gpt-5.4",
        effort="high",
        image_paths=["/tmp/a.png", "/tmp/b.png"],
        last_message_path="/tmp/last.txt",
    )
    assert codex_cmd[0:2] == ["/opt/homebrew/bin/codex", "exec"]
    assert "--skip-git-repo-check" in codex_cmd and "--ephemeral" in codex_cmd
    assert "-s" in codex_cmd and "read-only" in codex_cmd
    assert "--json" in codex_cmd
    assert "-m" in codex_cmd and "gpt-5.4" in codex_cmd
    assert "-o" in codex_cmd and "/tmp/last.txt" in codex_cmd
    assert codex_cmd.count("-i") == 2
    assert codex_cmd[-1] == "-"

    claude_cmd = build_claude_cmd(
        "/opt/homebrew/bin/claude",
        model="opus",
        effort="medium",
        system="SYS",
        image_paths=["/tmp/a.png"],
        add_dir="/tmp/d",
    )
    assert "-p" in claude_cmd and "--output-format" in claude_cmd and "stream-json" in claude_cmd
    assert "--include-partial-messages" in claude_cmd and "--no-session-persistence" in claude_cmd
    assert "--tools" in claude_cmd and "Read" in claude_cmd and "--add-dir" in claude_cmd
    assert "--system-prompt" in claude_cmd and "SYS" in claude_cmd

    claude_text_only = build_claude_cmd("/opt/homebrew/bin/claude")
    assert claude_text_only[claude_text_only.index("--tools") + 1] == ""

    agent_cmd = build_agent_cmd(
        "/usr/local/bin/agent",
        model="grok-4",
        image_paths=["/tmp/a.png"],
        add_dir="/tmp/d",
    )
    assert "-p" in agent_cmd and "--output-format" in agent_cmd and "--include-partial-messages" in agent_cmd
    assert "--add-dir" in agent_cmd and "/tmp/d" in agent_cmd


def test_rate_limit_detection_and_retry_after():
    assert is_rate_limit_text("You have hit your usage limit. Try again in 15 minutes.")
    assert is_rate_limit_text("HTTP 429: Too Many Requests")
    assert is_rate_limit_text("5-hour limit reached")
    assert is_rate_limit_text("weekly limit exceeded")
    assert is_rate_limit_text("insufficient_quota")
    assert not is_rate_limit_text("syntax error near line 12")
    assert parse_retry_after("Retry-After: 42") == 42.0
    assert parse_retry_after("Please try again in 15m") == 900.0
    assert parse_retry_after("Rate limit resets in 1h 30m 5s") == 5405.0
    assert parse_retry_after("no hint here") is None


def test_parse_codex_and_stream_json_lines():
    chunks: list[str] = []
    state = {"usage": {}, "errors": [], "raw_lines": [], "saw_delta": False, "partial_text": "", "completed_texts": []}
    parse_codex_line(
        json.dumps({"type": "item.completed", "item": {"type": "error", "message": "Codex is ignoring 1 unrecognized configuration setting."}}),
        chunks, state,
    )
    assert state["errors"] == []  # harmless config warning ignored
    seen = []
    parse_codex_line(
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "red"}}),
        chunks, state, on_chunk=seen.append,
    )
    parse_codex_line(
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 5}}),
        chunks, state,
    )
    assert "".join(chunks) == "red" and seen == ["red"]
    assert state["usage"]["input_tokens"] == 100 and state["usage"]["cached_tokens"] == 40

    # Claude / agent stream-json deltas
    c2: list[str] = []
    s2 = {"usage": {}, "errors": [], "raw_lines": [], "saw_delta": False, "assistant_texts": []}
    dseen = []
    parse_stream_json_line(
        json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hel"}}}),
        c2, s2, on_chunk=dseen.append,
    )
    parse_stream_json_line(
        json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}}}),
        c2, s2, on_chunk=dseen.append,
    )
    parse_stream_json_line(
        json.dumps({"type": "result", "usage": {"input_tokens": 20, "output_tokens": 2, "cache_read_input_tokens": 5}}),
        c2, s2,
    )
    assert "".join(c2) == "hello" and dseen == ["hel", "lo"]
    assert s2["usage"]["cached_tokens"] == 5


def test_extract_prompt_and_images(tmp_path, png_data_url):
    sys_t, prompt_t, imgs = extract_prompt_and_images([
        {"role": "system", "content": "Be brief"},
        {"role": "user", "content": [
            {"type": "text", "text": "Describe"},
            {"type": "image_url", "image_url": {"url": png_data_url}},
        ]},
    ], str(tmp_path))
    assert sys_t == "Be brief"
    assert prompt_t == "Describe"
    assert len(imgs) == 1 and os.path.isfile(imgs[0]) and imgs[0].endswith(".png")


def test_run_cli_backend_cleans_tmpdir_and_streams(tmp_path, png_data_url):
    seen_img_record = tmp_path / "seen_img.txt"
    fake = tmp_path / "fake_codex"
    fake.write_text(f"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
img = args[args.index("-i") + 1]
with open({str(seen_img_record)!r}, "w") as f:
    f.write(img + chr(10) + str(os.path.isfile(img)))
_ = sys.stdin.read()
print(json.dumps({{"type": "agent_message.delta", "delta": "re"}}), flush=True)
print(json.dumps({{"type": "agent_message.delta", "delta": "d"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "red"}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 11, "output_tokens": 1}}}}), flush=True)
""")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    deltas = []
    res = run_cli_backend(
        "codex/gpt-5.4",
        [{"role": "user", "content": [
            {"type": "text", "text": "Color?"},
            {"type": "image_url", "image_url": {"url": png_data_url}},
        ]}],
        on_chunk=deltas.append,
        bin_path=str(fake),
    )
    assert res.text == "red" and deltas == ["re", "d"]
    assert res.usage["input_tokens"] == 11 and res.usage["output_tokens"] == 1
    recorded_path, existed = seen_img_record.read_text().splitlines()
    assert existed == "True"
    assert not os.path.exists(recorded_path)  # cleaned up in finally
    assert not os.path.exists(os.path.dirname(recorded_path))


def test_run_cli_backend_rate_limit_and_cleanup(tmp_path, png_data_url):
    seen_img_record = tmp_path / "rl_img.txt"
    fake = tmp_path / "fake_codex_rl"
    fake.write_text(f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
img = args[args.index("-i") + 1]
with open({str(seen_img_record)!r}, "w") as _f: _f.write(img)
sys.stderr.write("Error: rate limit exceeded. Try again in 2m" + chr(10))
sys.exit(1)
""")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(CLIRateLimitError) as exc:
        run_cli_backend(
            "codex",
            [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": png_data_url}}]}],
            bin_path=str(fake),
        )
    assert exc.value.retry_after == 120.0
    assert not os.path.exists(seen_img_record.read_text())


# ------------------------------------------------------------------ bridge.py
def test_bridge_health_models_and_completions():
    def fake_detect():
        return {
            "codex": {"available": True, "path": "/opt/homebrew/bin/codex"},
            "claude": {"available": False, "path": None},
            "agent": {"available": True, "path": "/Users/x/.local/bin/agent"},
        }

    def fake_runner(model_spec, messages, *, effort=None, timeout=1800.0, default_backend="codex", on_chunk=None):
        if on_chunk:
            on_chunk("hello ")
            on_chunk("world")
        return CLIResult(
            text="hello world",
            backend="codex",
            model=model_spec or "codex",
            usage={"input_tokens": 12, "output_tokens": 2, "cached_tokens": 4, "total_tokens": 14},
        )

    app = create_bridge_app(default_backend="codex", backend_runner=fake_runner, backend_detector=fake_detect)
    with TestClient(app) as c:
        h = c.get("/health").json()
        assert h["status"] == "ok" and h["available"] == ["codex", "agent"] and not h["auth_required"]

        models = c.get("/v1/models").json()
        assert models["object"] == "list"
        assert [m["id"] for m in models["data"]] == ["codex", "agent"]

        # Non-streaming
        r = c.post("/v1/chat/completions", json={
            "model": "codex",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        })
        assert r.status_code == 200
        body = r.json()
        assert body["choices"][0]["message"]["content"] == "hello world"
        assert body["usage"]["prompt_tokens"] == 12

        # Streaming SSE
        r2 = c.post("/v1/chat/completions", json={
            "model": "codex",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        assert r2.status_code == 200
        assert r2.headers["content-type"].startswith("text/event-stream")
        raw = r2.text
        assert "data: [DONE]" in raw
        assert '"hello "' in raw and '"world"' in raw


def test_bridge_rate_limit_429_and_bearer_auth():
    def rl_runner(*args, **kwargs):
        raise CLIRateLimitError("codex: usage limit reached", retry_after=90.0, backend="codex")

    app = create_bridge_app(token="secret-tok", backend_runner=rl_runner)
    with TestClient(app) as c:
        assert c.get("/v1/models").status_code == 401
        assert c.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get("/v1/models", headers={"Authorization": "Bearer secret-tok"}).status_code == 200

        # Both non-stream and stream return HTTP 429 + Retry-After before SSE starts
        for stream in (False, True):
            r = c.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret-tok"},
                json={"model": "codex", "messages": [{"role": "user", "content": "hi"}], "stream": stream},
            )
            assert r.status_code == 429
            assert r.headers.get("retry-after") == "90"
            assert r.json()["error"]["type"] == "rate_limit_error"


def test_openai_compat_provider_uses_bridge_without_openai_key(monkeypatch, png_path):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("SCULTA_GEN_BRIDGE_TOKEN", raising=False)
    monkeypatch.setenv("SCULTA_GEN_OPENAI_BASE_URL", "http://bridge.local/v1")

    def fake_runner(model_spec, messages, **kwargs):
        on_chunk = kwargs.get("on_chunk")
        if on_chunk:
            on_chunk("ok-from-codex")
        return CLIResult(text="ok-from-codex", backend="codex", model=model_spec, usage={"input_tokens": 5, "output_tokens": 3, "total_tokens": 8})

    app = create_bridge_app(backend_runner=fake_runner)
    prov = get_provider("openai-compat")
    assert isinstance(prov, OpenAICompatProvider) and prov.available
    assert parse_model_spec("codex")[0] == "codex"
    # Verify CLI args parse openai-compat / cli / --base-url
    a = build_parser().parse_args(["in.png", "--provider", "openai-compat", "--base-url", "http://x/v1", "--model", "codex"])
    assert a.provider == "openai-compat" and a.base_url == "http://x/v1"
    ba = build_bridge_parser().parse_args(["--host", "127.0.0.1", "--port", "9000", "--default-backend", "codex"])
    assert ba.port == 9000 and ba.default_backend == "codex"
    # Sanity test transport against real bridge app
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json={"model": "codex", "messages": [{"role": "user", "content": "hi"}], "stream": True})
        assert r.status_code == 200 and "ok-from-codex" in r.text


def test_cli_provider_maps_rate_limit(monkeypatch):
    monkeypatch.setattr("sculta_gen.providers.cli_provider.available_backends", lambda: ["codex"])

    def raise_rl(*args, **kwargs):
        raise CLIRateLimitError("hit limit", retry_after=30.0, backend="codex")

    monkeypatch.setattr("sculta_gen.providers.cli_provider.run_cli_backend", raise_rl)
    prov = CLIProvider()
    assert prov.available
    with pytest.raises(RateLimitError) as exc:
        prov.generate("SYS", [{"role": "user", "content": "hi"}], "codex")
    assert exc.value.retry_after == 30.0


# ------------------------------------------------------------------ server pool & persistence
def _wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_server_paused_pool_controls_and_no_secret_persisted(tmp_path, monkeypatch, png_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-SUPER-SECRET-KEY-999")
    monkeypatch.setattr(
        "sculta_gen.server.generate_model",
        lambda img, opts, progress=None, log=None: {"status": "completed", "final_iteration": 1, "glb": {"faces": 10}},
    )
    from sculta_gen.server import create_app

    jobs_root = str(tmp_path / "jobs")
    with TestClient(create_app(jobs_root, api_workers=1, dashboard=True)) as c:
        # Submit two paused jobs
        jids = []
        for _ in range(2):
            with open(png_path, "rb") as f:
                r = c.post("/jobs", files={"image": ("in.png", f, "image/png")},
                           data={"provider": "openai", "model": "gpt-test", "paused": "true",
                                 "base_url": "http://user:pass@localhost:8765/v1"})
            assert r.status_code == 202
            body = r.json()
            assert body["status"] == "paused"
            jids.append(body["job_id"])

        # request.json exists, has no secrets, and stripped userinfo from base_url
        req_text = open(os.path.join(jobs_root, jids[0], "request.json")).read()
        assert "sk-SUPER-SECRET-KEY-999" not in req_text
        assert "user:pass" not in req_text
        req_data = json.loads(req_text)
        assert req_data["base_url"] == "http://localhost:8765/v1"

        # Verify queue pause prevents resumed jobs from running
        assert c.post("/queue/pause", json={"reason": "manual check"}).json()["paused"] is True
        assert c.post(f"/jobs/{jids[0]}/resume").json()["status"] == "queued"
        assert c.post(f"/jobs/{jids[0]}/pause").json()["status"] == "paused"
        assert c.post(f"/jobs/{jids[0]}/resume").json()["status"] == "queued"
        time.sleep(0.2)
        assert c.get(f"/jobs/{jids[0]}").json()["status"] == "queued"

        # Pause all queued -> both paused
        pa = c.post("/jobs/pause-all").json()
        assert pa["paused"] == 1
        assert c.get("/queue").json()["counts"]["paused"] == 2

        # Resume all -> still waiting while queue is paused
        ra = c.post("/jobs/resume-all").json()
        assert ra["resumed"] == 2 and ra["job_ids"] == jids
        time.sleep(0.15)
        assert c.get(f"/jobs/{jids[0]}").json()["status"] == "queued"

        # Resume global queue -> both run and complete
        assert c.post("/queue/resume").json()["paused"] is False
        assert _wait_for(lambda: all(c.get(f"/jobs/{j}").json()["status"] == "completed" for j in jids))

        # Dashboard UI includes new pool controls
        dash = c.get("/dashboard").text
        assert "pausedChk" in dash and "multiple" in dash and "queueBar" in dash and "Start All Paused" in dash


def test_server_persistence_across_restart(tmp_path, monkeypatch, png_path):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen.server import create_app

    jobs_root = str(tmp_path / "jobs")
    # First instance: pause queue, create one paused job and one queued job
    with TestClient(create_app(jobs_root, api_workers=1)) as c1:
        c1.post("/queue/pause")
        with open(png_path, "rb") as f:
            j_paused = c1.post("/jobs", files={"image": ("a.png", f, "image/png")},
                               data={"provider": "openai", "model": "m", "paused": "true"}).json()["job_id"]
        with open(png_path, "rb") as f:
            j_queued = c1.post("/jobs", files={"image": ("b.png", f, "image/png")},
                               data={"provider": "openai", "model": "m", "paused": "false"}).json()["job_id"]

    # Second instance: queue_state.json stays paused, paused stays paused, queued stays queued
    monkeypatch.setattr(
        "sculta_gen.server.generate_model",
        lambda img, opts, progress=None, log=None: {"status": "completed", "final_iteration": 1, "glb": {"faces": 5}},
    )
    with TestClient(create_app(jobs_root, api_workers=1)) as c2:
        assert c2.get("/health").json()["queue_paused"] is True
        assert c2.get(f"/jobs/{j_paused}").json()["status"] == "paused"
        assert c2.get(f"/jobs/{j_queued}").json()["status"] == "queued"
        # Resume queue -> queued job runs and completes, paused job remains paused
        c2.post("/queue/resume")
        assert _wait_for(lambda: c2.get(f"/jobs/{j_queued}").json()["status"] == "completed")
        assert c2.get(f"/jobs/{j_paused}").json()["status"] == "paused"


def test_server_auto_pause_on_rate_limit(tmp_path, monkeypatch, png_path):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.setenv("SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT", "true")

    def boom_rl(img, opts, progress=None, log=None):
        raise RateLimitError("codex: weekly limit reached", retry_after=120.0)

    monkeypatch.setattr("sculta_gen.server.generate_model", boom_rl)
    from sculta_gen.server import create_app

    jobs_root = str(tmp_path / "jobs")
    with TestClient(create_app(jobs_root, api_workers=1)) as c:
        with open(png_path, "rb") as f:
            jid = c.post("/jobs", files={"image": ("rl.png", f, "image/png")},
                         data={"provider": "openai", "model": "m"}).json()["job_id"]
        assert _wait_for(lambda: c.get(f"/jobs/{jid}").json()["status"] == "paused")
        job = c.get(f"/jobs/{jid}").json()
        assert job["status"] == "paused"
        assert job["error"] is None
        assert "rate limit" in (job["status_note"] or "").lower()
        q = c.get("/queue").json()
        assert q["paused"] is True and "rate limit" in (q["reason"] or "").lower()


def test_health_cli_availability_only_when_present(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen.server import create_app

    monkeypatch.setattr("sculta_gen.server.available_backends", lambda: [])
    with TestClient(create_app(str(tmp_path / "j1"))) as c:
        h = c.get("/health").json()
        assert "cli_available" not in h and "cli" not in h["providers_configured"]

    monkeypatch.setattr("sculta_gen.server.available_backends", lambda: ["codex"])
    with TestClient(create_app(str(tmp_path / "j2"))) as c:
        h = c.get("/health").json()
        assert h["cli_available"] is True and h["cli_backends"] == ["codex"]
        assert h["providers_configured"]["cli"] is True
