"""Dynamic remote-worker job concurrency and the --api-workers rename."""
from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen.cli import build_parser
from sculta_gen.server import create_app
from sculta_gen.worker_pool import WorkerRegistry


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (20, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _loop_thread():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    return loop


def _register(registry: WorkerRegistry, loop, worker_id: str, backends=None, concurrency: int = 1):
    q: asyncio.Queue = asyncio.Queue()
    return registry.register(
        loop,
        q,
        worker_id=worker_id,
        name=worker_id,
        backends=backends or ["codex"],
        concurrency=concurrency,
    )


def _submit(client: TestClient, provider: str, model: str, paused: bool) -> str:
    r = client.post(
        "/jobs",
        files={"image": ("t.png", _png(), "image/png")},
        data={"provider": provider, "model": model, "paused": "true" if paused else "false", "iters": "1"},
    )
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


def _status(client: TestClient, jid: str) -> str:
    return client.get(f"/jobs/{jid}").json()["status"]


def _wait(pred, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.03)
    return pred()


def _counts(client: TestClient, ids: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for jid in ids:
        st = _status(client, jid)
        out[st] = out.get(st, 0) + 1
    return out


class _Gate:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.started: list[str] = []
        self.lock = threading.Lock()

    def fake(self, image_path, opts, progress=None, log=None):
        with self.lock:
            self.started.append(opts.provider)
        self.release.wait(20)
        return {"final_iteration": 1, "glb": {"faces": 1, "watertight": True, "glb_bytes": 4}}


def test_zero_remote_workers_leave_worker_jobs_queued_while_api_jobs_run(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    gate = _Gate()
    monkeypatch.setattr("sculta_gen.server.generate_model", gate.fake)
    app = create_app(str(tmp_path / "jobs"), api_workers=2)
    try:
        with TestClient(app) as c:
            worker_ids = [_submit(c, "worker", "auto", paused=True) for _ in range(3)]
            for jid in worker_ids:
                assert c.post(f"/jobs/{jid}/resume").status_code == 200
            api_ids = [_submit(c, "openai", "m", paused=False) for _ in range(3)]
            assert _wait(lambda: _counts(c, api_ids).get("running", 0) == 2)
            time.sleep(0.4)
            assert _counts(c, worker_ids) == {"queued": 3}
            api = _counts(c, api_ids)
            assert api.get("running") == 2
            assert api.get("queued") == 1
            h = c.get("/health").json()
            assert h["api_workers"] == 2
            assert h["remote_worker_capacity"] == 0
            q = c.get("/queue").json()
            assert q["api_workers"] == 2
            assert q["remote_worker_capacity"] == 0
            assert "workers" not in h and "workers" not in q
    finally:
        gate.release.set()


def test_two_remote_workers_start_exactly_two_worker_jobs(tmp_path: Path, monkeypatch):
    gate = _Gate()
    monkeypatch.setattr("sculta_gen.server.generate_model", gate.fake)
    app = create_app(str(tmp_path / "jobs"), api_workers=1)
    registry: WorkerRegistry = app.state.worker_registry
    loop = _loop_thread()
    try:
        with TestClient(app) as c:
            ids = [_submit(c, "worker", "auto", paused=True) for _ in range(4)]
            for jid in ids:
                c.post(f"/jobs/{jid}/resume")
            time.sleep(0.3)
            assert _counts(c, ids) == {"queued": 4}
            _register(registry, loop, "w1")
            _register(registry, loop, "w2")
            assert _wait(lambda: _counts(c, ids).get("running", 0) == 2)
            time.sleep(0.4)
            counts = _counts(c, ids)
            assert counts.get("running") == 2
            assert counts.get("queued") == 2
            assert c.get("/health").json()["remote_worker_capacity"] == 2
    finally:
        gate.release.set()
        loop.call_soon_threadsafe(loop.stop)


def test_third_remote_worker_starts_third_queued_job_immediately(tmp_path: Path, monkeypatch):
    gate = _Gate()
    monkeypatch.setattr("sculta_gen.server.generate_model", gate.fake)
    app = create_app(str(tmp_path / "jobs"), api_workers=1)
    registry: WorkerRegistry = app.state.worker_registry
    loop = _loop_thread()
    try:
        with TestClient(app) as c:
            ids = [_submit(c, "worker", "auto", paused=True) for _ in range(4)]
            for jid in ids:
                c.post(f"/jobs/{jid}/resume")
            _register(registry, loop, "w1")
            _register(registry, loop, "w2")
            assert _wait(lambda: _counts(c, ids).get("running", 0) == 2)
            t0 = time.time()
            _register(registry, loop, "w3")
            assert _wait(lambda: _counts(c, ids).get("running", 0) == 3, timeout=2.0)
            assert time.time() - t0 < 1.5
            time.sleep(0.3)
            counts = _counts(c, ids)
            assert counts.get("running") == 3
            assert counts.get("queued") == 1
    finally:
        gate.release.set()
        loop.call_soon_threadsafe(loop.stop)


def test_worker_concurrency_counts_slots_not_just_workers(tmp_path: Path, monkeypatch):
    gate = _Gate()
    monkeypatch.setattr("sculta_gen.server.generate_model", gate.fake)
    app = create_app(str(tmp_path / "jobs"), api_workers=1)
    registry: WorkerRegistry = app.state.worker_registry
    loop = _loop_thread()
    try:
        with TestClient(app) as c:
            ids = [_submit(c, "worker", "auto", paused=True) for _ in range(4)]
            for jid in ids:
                c.post(f"/jobs/{jid}/resume")
            _register(registry, loop, "wide", concurrency=3)
            assert _wait(lambda: _counts(c, ids).get("running", 0) == 3)
            time.sleep(0.3)
            assert _counts(c, ids).get("queued") == 1
    finally:
        gate.release.set()
        loop.call_soon_threadsafe(loop.stop)


def test_backend_specific_job_waits_for_matching_worker(tmp_path: Path, monkeypatch):
    gate = _Gate()
    monkeypatch.setattr("sculta_gen.server.generate_model", gate.fake)
    app = create_app(str(tmp_path / "jobs"), api_workers=1)
    registry: WorkerRegistry = app.state.worker_registry
    loop = _loop_thread()
    try:
        with TestClient(app) as c:
            claude_job = _submit(c, "worker", "claude", paused=True)
            auto_job = _submit(c, "worker", "auto", paused=True)
            c.post(f"/jobs/{claude_job}/resume")
            c.post(f"/jobs/{auto_job}/resume")
            _register(registry, loop, "codex-only", backends=["codex"])
            assert _wait(lambda: _status(c, auto_job) == "running")
            time.sleep(0.3)
            assert _status(c, claude_job) == "queued"
            _register(registry, loop, "claude-one", backends=["claude"])
            assert _wait(lambda: _status(c, claude_job) == "running")
    finally:
        gate.release.set()
        loop.call_soon_threadsafe(loop.stop)


def test_api_workers_flag_and_env(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_API_WORKERS", raising=False)
    monkeypatch.setenv("SCULTA_GEN_WORKERS", "9")
    app = create_app(str(tmp_path / "old-env"))
    with TestClient(app) as c:
        assert c.get("/health").json()["api_workers"] == 2

    monkeypatch.setenv("SCULTA_GEN_API_WORKERS", "4")
    app = create_app(str(tmp_path / "new-env"))
    with TestClient(app) as c:
        assert c.get("/health").json()["api_workers"] == 4

    app = create_app(str(tmp_path / "explicit"), api_workers=3)
    with TestClient(app) as c:
        assert c.get("/health").json()["api_workers"] == 3

    args = build_parser().parse_args(["--serve", "--api-workers", "5"])
    assert args.api_workers == 5
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--serve", "--workers", "3"])


def test_healthy_capacity_excludes_cooldown_and_filters_backend():
    loop = _loop_thread()
    registry = WorkerRegistry()
    try:
        assert registry.healthy_capacity() == 0
        a = _register(registry, loop, "a", backends=["codex"], concurrency=2)
        _register(registry, loop, "b", backends=["claude"], concurrency=1)
        assert registry.healthy_capacity() == 3
        assert registry.healthy_capacity("codex") == 2
        assert registry.healthy_capacity("claude") == 1
        assert registry.healthy_capacity("agent") == 0
        a.cooldown_until = time.time() + 60
        assert registry.healthy_capacity() == 1
        assert registry.healthy_capacity("codex") == 0
    finally:
        loop.call_soon_threadsafe(loop.stop)
