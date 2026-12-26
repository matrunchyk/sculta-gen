"""Tests for sculta-gen connect (reverse-bridge workers) and SCULTA_GEN_AUTH_TOKEN."""
from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen.cli import build_connect_parser, build_parser
from sculta_gen.cli_backends import CLIBackendError, CLIRateLimitError, CLIResult, run_cli_backend
from sculta_gen.providers import EXTRA_PROVIDERS, PROVIDERS, ProviderError, ProviderResult, RateLimitError, get_provider
from sculta_gen.server import create_app, scrub_secrets
from sculta_gen.worker_client import build_worker_ws_url, resolve_worker_backends, run_worker_client
from sculta_gen.worker_pool import WorkerRegistry, parse_worker_model_spec


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (120, 140, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _fake_detector(avail: list[str]):
    def _det():
        return {b: {"available": b in avail, "path": f"/bin/{b}" if b in avail else None}
                for b in ("codex", "claude", "agent")}
    return _det


# ---------------- 1. Unit helpers ----------------

def test_providers_keep_core_list_and_include_worker():
    assert list(PROVIDERS) == ["openai", "anthropic", "gemini"]
    assert "worker" in EXTRA_PROVIDERS
    prov = get_provider("worker")
    assert prov.available is False
    with pytest.raises(ProviderError, match="sculta-gen connect"):
        prov.generate("sys", [{"role": "user", "content": "hi"}], "auto")


def test_parse_worker_model_spec():
    assert parse_worker_model_spec("") == (None, None)
    assert parse_worker_model_spec("auto") == (None, None)
    assert parse_worker_model_spec("worker") == (None, None)
    assert parse_worker_model_spec("codex") == ("codex", None)
    assert parse_worker_model_spec("codex/gpt-5") == ("codex", "gpt-5")
    assert parse_worker_model_spec("claude-code/sonnet") == ("claude", "sonnet")
    assert parse_worker_model_spec("cursor-agent") == ("agent", None)
    assert parse_worker_model_spec("auto/o4-mini") == (None, "o4-mini")
    assert parse_worker_model_spec("o4-mini") == (None, "o4-mini")


def test_build_worker_ws_url():
    assert build_worker_ws_url("https://demo.ngrok-free.app") == "wss://demo.ngrok-free.app/ws/worker"
    assert build_worker_ws_url("http://127.0.0.1:8000/") == "ws://127.0.0.1:8000/ws/worker"
    assert build_worker_ws_url("https://example.com/sculta") == "wss://example.com/sculta/ws/worker"
    assert build_worker_ws_url("wss://example.com/ws/worker?token=secret") == "wss://example.com/ws/worker"
    assert build_worker_ws_url("https://user:pass@example.com") == "wss://example.com/ws/worker"
    assert build_worker_ws_url("demo.ngrok-free.app") == "wss://demo.ngrok-free.app/ws/worker"
    with pytest.raises(ValueError):
        build_worker_ws_url("ftp://example.com")


def test_resolve_worker_backends():
    assert resolve_worker_backends(backend="auto", detector=_fake_detector(["codex", "claude"])) == (["codex", "claude"], "codex")
    assert resolve_worker_backends(backend="claude", detector=_fake_detector(["codex", "claude"])) == (["claude"], "claude")
    assert resolve_worker_backends(backend="claude", backends_csv="codex,claude,agent", detector=_fake_detector(["codex", "claude"])) == (["codex", "claude"], "claude")
    with pytest.raises(RuntimeError, match="not installed"):
        resolve_worker_backends(backend="codex", detector=_fake_detector(["claude"]))
    with pytest.raises(RuntimeError, match="no supported CLI"):
        resolve_worker_backends(backend="auto", detector=_fake_detector([]))


def test_connect_and_serve_cli_parsers():
    cargs = build_connect_parser().parse_args([
        "--server", "https://abc.ngrok-free.app",
        "--token", "my-tok",
        "--backends", "codex,claude",
        "--backend", "codex",
        "--name", "friend-mac",
        "--model", "gpt-5",
        "--concurrency", "2",
        "--timeout", "600",
    ])
    assert cargs.server == "https://abc.ngrok-free.app"
    assert cargs.token == "my-tok"
    assert cargs.backends == "codex,claude"
    assert cargs.backend == "codex"
    assert cargs.name == "friend-mac"
    assert cargs.model == "gpt-5"
    assert cargs.concurrency == 2
    assert cargs.timeout == 600.0

    sargs = build_parser().parse_args(["--serve", "--auth-token", "srv-tok", "--dashboard"])
    assert sargs.serve is True
    assert sargs.auth_token == "srv-tok"
    assert sargs.dashboard is True

    wargs = build_parser().parse_args(["--provider", "worker", "--model", "auto"])
    assert wargs.provider == "worker"


def test_run_cli_backend_respects_cancel_event():
    ev = threading.Event()
    ev.set()
    with pytest.raises(CLIBackendError, match="cancelled"):
        run_cli_backend("codex", [{"role": "user", "content": "hi"}], bin_path="/bin/true", cancel_event=ev)


# ---------------- 2. Server auth token ----------------

def test_server_auth_token_open_by_default(tmp_path: Path):
    app = create_app(str(tmp_path / "jobs"), api_workers=1, dashboard=True, auth_token="")
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["auth_required"] is False
        assert client.get("/jobs").status_code == 200
        assert client.get("/queue").status_code == 200
        assert client.get("/workers").status_code == 200
        assert client.get("/dashboard").status_code == 200


def test_server_auth_token_enforced_http_and_ws(tmp_path: Path):
    secret = "super-secret-token-xyz-9876"
    app = create_app(str(tmp_path / "jobs"), api_workers=1, dashboard=True, auth_token=secret)
    with TestClient(app) as client:
        # /health stays public but only reports liveness without a valid token; /dashboard stays public
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}
        assert secret not in h.text
        assert client.get("/health", headers={"Authorization": f"Bearer {secret}"}).json()["auth_required"] is True
        assert client.get("/dashboard").status_code == 200

        # Protected routes reject missing / invalid tokens
        for path in ("/jobs", "/queue", "/workers"):
            assert client.get(path).status_code == 401
            assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
            assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401

        # Accepted via Bearer, X-API-Key, and query token
        assert client.get("/jobs", headers={"Authorization": f"Bearer {secret}"}).status_code == 200
        assert client.get("/queue", headers={"X-API-Key": secret}).status_code == 200
        assert client.get(f"/workers?token={secret}").status_code == 200

        # Runtime secret is scrubbed even if not in os.environ
        assert secret not in scrub_secrets(f"failed with {secret} in header")

        # WebSocket /ws rejects unauthorized and accepts authorized
        with pytest.raises(Exception):
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
        with client.websocket_connect(f"/ws?token={secret}") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            assert "workers" in hello

        # WebSocket /ws/worker rejects unauthorized
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/worker") as ws:
                ws.receive_text()


def test_server_auth_token_from_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_AUTH_TOKEN", "env-token-123456")
    app = create_app(str(tmp_path / "jobs"), api_workers=1)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/health", headers={"Authorization": "Bearer env-token-123456"}).json()["auth_required"] is True
        assert client.get("/workers").status_code == 401
        assert client.get("/workers", headers={"Authorization": "Bearer env-token-123456"}).status_code == 200


# ---------------- 3. Worker registration, streaming, failover & pool ----------------

class _LiveServer:
    def __init__(self, app):
        self.port = _free_port()
        self.config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 5.0
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        assert self.server.started, "uvicorn failed to start"
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


def _start_real_worker(url: str, *, worker_id: str, name: str, backends: list[str], handler, token: str | None = None):
    ready = threading.Event()
    holder: dict = {}

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        holder["loop"] = loop
        holder["stop"] = stop_ev

        def _fake_runner(model, messages, *, system=None, effort=None, timeout=1800.0,
                         default_backend="codex", on_chunk=None, cancel_event=None):
            return handler(model, messages, system=system, on_chunk=on_chunk)

        async def _go():
            ready.set()
            return await run_worker_client(
                url,
                token=token,
                backends_csv=",".join(backends),
                name=name,
                worker_id=worker_id,
                concurrency=1,
                backend_runner=_fake_runner,
                backend_detector=_fake_detector(backends),
                log=lambda _s: None,
                stop_event=stop_ev,
            )

        holder["rc"] = loop.run_until_complete(_go())
        loop.close()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert ready.wait(timeout=5.0)
    return t, holder


def _stop_real_worker(t: threading.Thread, holder: dict):
    if "loop" in holder and "stop" in holder and not holder["loop"].is_closed():
        try:
            holder["loop"].call_soon_threadsafe(holder["stop"].set)
        except RuntimeError:
            pass
    t.join(timeout=5.0)


def test_worker_streaming_and_per_worker_429_failover(tmp_path: Path):
    import httpx

    app = create_app(str(tmp_path / "jobs"), api_workers=1, worker_cooldown_s=120.0, worker_slot_wait_s=5.0)
    registry: WorkerRegistry = app.state.worker_registry
    calls: list[str] = []

    def handler_a(model, messages, *, system=None, on_chunk=None):
        calls.append("A")
        raise CLIRateLimitError("usage limit reached", retry_after=60.0, backend="codex")

    def handler_b(model, messages, *, system=None, on_chunk=None):
        calls.append("B")
        if on_chunk:
            on_chunk("hello ")
            on_chunk("world")
        return CLIResult(
            text="hello world",
            backend="codex",
            model="codex/test",
            usage={"input_tokens": 12, "output_tokens": 4},
        )

    with _LiveServer(app) as srv:
        with httpx.Client(base_url=srv.url, timeout=5.0) as client:
            # paused=true upload allowed with 0 workers; paused=false rejected
            r_bad = client.post(
                "/jobs",
                files={"image": ("t.png", _png_bytes(), "image/png")},
                data={"provider": "worker", "model": "codex", "paused": "false"},
            )
            assert r_bad.status_code == 400

            r_paused = client.post(
                "/jobs",
                files={"image": ("t.png", _png_bytes(), "image/png")},
                data={"provider": "worker", "model": "codex", "paused": "true"},
            )
            assert r_paused.status_code == 202
            assert r_paused.json()["status"] == "paused"

            ta, ha = _start_real_worker(srv.url, worker_id="w-a", name="friend-a", backends=["codex"], handler=handler_a)
            tb, hb = _start_real_worker(srv.url, worker_id="w-b", name="friend-b", backends=["codex"], handler=handler_b)
            try:
                dl = time.time() + 5.0
                while registry.summary()["workers_online"] < 2 and time.time() < dl:
                    time.sleep(0.03)
                wdata = client.get("/workers").json()
                assert wdata["summary"]["workers_online"] == 2
                assert wdata["summary"]["workers_healthy"] == 2
                h = client.get("/health").json()
                assert h["workers_online"] == 2
                assert h["providers_configured"]["worker"] is True

                # Dispatch hits A (429 -> cooldown on A only), automatically fails over to B
                res = registry.dispatch("codex", [{"role": "user", "content": "hi"}])
                assert res.text == "hello world"
                assert res.response_model == "codex/test"
                assert set(calls) == {"A", "B"} or calls == ["B"]

                if "A" in calls:
                    after = {w["worker_id"]: w for w in client.get("/workers").json()["workers"]}
                    assert after["w-a"]["healthy"] is False
                    assert after["w-a"]["cooldown_remaining_s"] > 0
                    assert after["w-a"]["rate_limits"] == 1
                    assert after["w-b"]["healthy"] is True
                    assert after["w-b"]["completed"] == 1
                    # Next call skips A on cooldown and goes straight to B
                    calls.clear()
                    res2 = registry.dispatch("codex", [{"role": "user", "content": "again"}])
                    assert res2.text == "hello world"
                    assert calls == ["B"]
                else:
                    # Force A cooldown test explicitly via dispatch with B paused
                    registry._workers["w-b"].cooldown_until = time.time() + 60
                    with pytest.raises(RateLimitError):
                        registry.dispatch("codex", [{"role": "user", "content": "trigger-a"}])
                    assert "A" in calls
                    after = {w["worker_id"]: w for w in client.get("/workers").json()["workers"]}
                    assert after["w-a"]["healthy"] is False
                    assert after["w-a"]["rate_limits"] == 1
            finally:
                _stop_real_worker(ta, ha)
                _stop_real_worker(tb, hb)


def test_worker_all_rate_limited_auto_pauses_queue(tmp_path: Path, monkeypatch):
    import httpx

    monkeypatch.setenv("SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT", "true")
    app = create_app(str(tmp_path / "jobs"), api_workers=1, worker_cooldown_s=120.0, worker_slot_wait_s=0.5)
    registry: WorkerRegistry = app.state.worker_registry

    def handler_rl(model, messages, *, system=None, on_chunk=None):
        raise CLIRateLimitError("5-hour limit reached", retry_after=120.0, backend="codex")

    def _fake_generate_model(image_path, opts, progress=None, log=None):
        prov = get_provider("worker", registry=opts.extra["worker_registry"])
        prov.generate("sys", [{"role": "user", "content": "make a cube"}], opts.model)
        return {}

    with patch("sculta_gen.server.generate_model", side_effect=_fake_generate_model):
        with _LiveServer(app) as srv:
            tw, hw = _start_real_worker(srv.url, worker_id="w-only", name="solo-worker", backends=["codex"], handler=handler_rl)
            try:
                dl = time.time() + 5.0
                while registry.summary()["workers_online"] < 1 and time.time() < dl:
                    time.sleep(0.03)
                assert registry.summary()["workers_online"] == 1

                with httpx.Client(base_url=srv.url, timeout=5.0) as client:
                    r = client.post(
                        "/jobs",
                        files={"image": ("t.png", _png_bytes(), "image/png")},
                        data={"provider": "worker", "model": "codex", "paused": "false"},
                    )
                    assert r.status_code == 202
                    jid = r.json()["job_id"]

                    deadline = time.time() + 5.0
                    final_job = None
                    while time.time() < deadline:
                        j = client.get(f"/jobs/{jid}").json()
                        if j["status"] == "paused":
                            final_job = j
                            break
                        time.sleep(0.05)

                    assert final_job is not None, "job should have auto-paused when all workers hit 429"
                    assert "rate limit" in (final_job.get("status_note") or "").lower()
                    q = client.get("/queue").json()
                    assert q["paused"] is True
            finally:
                _stop_real_worker(tw, hw)


# ---------------- 4. End-to-end real uvicorn + run_worker_client ----------------

def test_worker_client_end_to_end_real_websocket(tmp_path: Path):
    token = "e2e-secret-token-7788"
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token=token, worker_slot_wait_s=5.0)
    registry: WorkerRegistry = app.state.worker_registry
    logs: list[str] = []

    def fake_runner(model, messages, *, system=None, effort=None, timeout=1800.0,
                    default_backend="codex", on_chunk=None, cancel_event=None):
        if on_chunk:
            on_chunk("part1-")
            on_chunk("part2")
        return CLIResult(text="part1-part2", backend="codex", model=f"{model}-ok", usage={"input_tokens": 5, "output_tokens": 3})

    with _LiveServer(app) as srv:
        # Bad token exits cleanly with code 2 (does not infinite-loop)
        bad_rc = asyncio.run(run_worker_client(
            srv.url,
            token="wrong-token",
            backend="codex",
            name="bad-worker",
            backend_runner=fake_runner,
            backend_detector=_fake_detector(["codex"]),
            log=logs.append,
            max_reconnects=1,
        ))
        assert bad_rc == 2

        # Good token connects, receives real dispatch, streams chunks, returns result
        ct, holder = _start_real_worker(
            srv.url,
            worker_id="e2e-1",
            name="friend-e2e",
            backends=["codex"],
            token=token,
            handler=lambda model, messages, *, system=None, on_chunk=None: fake_runner(
                model, messages, system=system, on_chunk=on_chunk
            ),
        )
        try:
            wait_dl = time.time() + 5.0
            while registry.summary()["workers_online"] < 1 and time.time() < wait_dl:
                time.sleep(0.03)
            assert registry.summary()["workers_online"] == 1
            assert registry.list_workers()[0]["name"] == "friend-e2e"

            progress_events = []
            res = registry.dispatch(
                "codex",
                [{"role": "user", "content": "test prompt"}],
                system="sys",
                on_progress=progress_events.append,
                heartbeat_s=0.1,
            )
            assert res.text == "part1-part2"
            assert res.response_model == "codex-ok"
            assert res.usage["input_tokens"] == 5
        finally:
            _stop_real_worker(ct, holder)

        assert holder.get("rc") == 0
        # Worker disconnects cleanly from registry
        wait_dc = time.time() + 3.0
        while registry.summary()["workers_online"] > 0 and time.time() < wait_dc:
            time.sleep(0.03)
        assert registry.summary()["workers_online"] == 0

        # Token MUST never appear in any log line
        joined = "\n".join(logs)
        assert token not in joined
        assert "wrong-token" not in joined
