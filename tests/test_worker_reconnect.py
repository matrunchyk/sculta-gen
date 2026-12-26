"""Worker disconnect resilience: wait for reconnect, retry, pause instead of fail."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from sculta_gen.providers.base import ProviderError
from sculta_gen.server import create_app
from sculta_gen.worker_pool import WorkerRegistry, WorkerUnavailableError


def _loop_thread():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    return loop, t


def _register(registry: WorkerRegistry, loop, worker_id: str = "w1", name: str = "nick"):
    q: asyncio.Queue = asyncio.Queue()
    session = registry.register(
        loop,
        q,
        worker_id=worker_id,
        name=name,
        backends=["codex"],
        concurrency=1,
    )
    return session, q


def _drain_request(loop, q: asyncio.Queue, timeout: float = 3.0) -> dict:
    fut = asyncio.run_coroutine_threadsafe(q.get(), loop)
    return fut.result(timeout=timeout)


def _reply_when_requested(registry, loop, q, text: str, stop: threading.Event):
    def _run():
        deadline = time.time() + 5.0
        while not stop.is_set() and time.time() < deadline:
            try:
                msg = _drain_request(loop, q, timeout=0.2)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("type") == "llm_request":
                registry.handle_message(
                    msg_worker_id(registry, q),
                    {
                        "type": "llm_result",
                        "request_id": msg["request_id"],
                        "text": text,
                        "response_model": "codex",
                        "finish_reason": "stop",
                    },
                )
                return
    threading.Thread(target=_run, daemon=True).start()


def msg_worker_id(registry: WorkerRegistry, q: asyncio.Queue) -> str:
    for w in list(registry._workers.values()):
        if w.send_queue is q:
            return w.worker_id
    raise AssertionError("worker queue not registered")


def test_dispatch_waits_for_worker_that_reconnects():
    loop, _t = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=2.0, slot_wait_s=1.0)
    stop = threading.Event()

    def reconnect():
        time.sleep(0.1)
        _session, q = _register(registry, loop)
        _reply_when_requested(registry, loop, q, "reconnected-ok", stop)

    threading.Thread(target=reconnect, daemon=True).start()
    t0 = time.time()
    res = registry.dispatch("codex", [{"role": "user", "content": "hi"}], heartbeat_s=0.1)
    stop.set()
    assert res.text == "reconnected-ok"
    assert time.time() - t0 < 2.0
    loop.call_soon_threadsafe(loop.stop)


def test_dispatch_retries_after_midflight_disconnect():
    loop, _t = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=2.0, slot_wait_s=1.0)
    _session, q = _register(registry, loop, worker_id="nick-codex", name="nick-codex")
    stop = threading.Event()

    def drop_then_reconnect():
        msg = _drain_request(loop, q, timeout=3.0)
        assert msg["type"] == "llm_request"
        registry.unregister("nick-codex")
        time.sleep(0.1)
        _s2, q2 = _register(registry, loop, worker_id="nick-codex", name="nick-codex")
        _reply_when_requested(registry, loop, q2, "retry-ok", stop)

    threading.Thread(target=drop_then_reconnect, daemon=True).start()
    res = registry.dispatch("codex", [{"role": "user", "content": "hi"}], heartbeat_s=0.1, timeout=5.0)
    stop.set()
    assert res.text == "retry-ok"
    loop.call_soon_threadsafe(loop.stop)


def test_dispatch_timeout_raises_worker_unavailable():
    registry = WorkerRegistry(worker_wait_timeout_s=0.15, slot_wait_s=0.1)
    t0 = time.time()
    with pytest.raises(WorkerUnavailableError, match="no healthy worker connected") as ei:
        registry.dispatch("any", [{"role": "user", "content": "hi"}])
    assert isinstance(ei.value, ProviderError)
    assert time.time() - t0 < 2.0


def test_server_pauses_job_when_worker_grace_expires(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_WORKER_WAIT_TIMEOUT_S", "0.2")
    app = create_app(str(tmp_path / "jobs"), workers=1, worker_slot_wait_s=0.2)
    registry: WorkerRegistry = app.state.worker_registry
    registry._worker_wait_timeout_s = 0.2

    def _fake_generate_model(image_path, opts, progress=None, log=None):
        from sculta_gen.providers import get_provider
        prov = get_provider("worker", registry=opts.extra["worker_registry"])
        prov.generate("sys", [{"role": "user", "content": "make a cube"}], opts.model)
        return {}

    from fastapi.testclient import TestClient
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="PNG")
    png = buf.getvalue()

    with patch("sculta_gen.server.generate_model", side_effect=_fake_generate_model):
        with TestClient(app) as client:
            # paused upload is allowed with zero workers, then resume starts it
            r = client.post(
                "/jobs",
                files={"image": ("t.png", png, "image/png")},
                data={"provider": "worker", "model": "codex", "paused": "true"},
            )
            assert r.status_code == 202, r.text
            jid = r.json()["job_id"]
            rr = client.post(f"/jobs/{jid}/resume")
            assert rr.status_code == 200, rr.text

            deadline = time.time() + 5.0
            final = None
            while time.time() < deadline:
                j = client.get(f"/jobs/{jid}").json()
                if j["status"] in ("paused", "failed", "completed"):
                    final = j
                    break
                time.sleep(0.05)
            assert final is not None
            assert final["status"] == "paused", final
            assert "grace window" in (final.get("status_note") or "").lower()


def test_dispatch_waits_for_busy_healthy_worker_longer_than_grace():
    """A busy healthy worker is not 'no healthy worker': queue behind it patiently."""
    loop, _t = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=0.15, slot_wait_s=0.1)
    _session, q = _register(registry, loop, worker_id="nick-codex", name="nick-codex")
    stop = threading.Event()

    def serve():
        # First request holds the only slot for ~0.35s (> grace 0.15s), then both are answered.
        first = _drain_request(loop, q, timeout=3.0)
        assert first["type"] == "llm_request"
        time.sleep(0.35)
        registry.handle_message("nick-codex", {
            "type": "llm_result", "request_id": first["request_id"],
            "text": "first-ok", "response_model": "codex", "finish_reason": "stop",
        })
        deadline = time.time() + 5.0
        while not stop.is_set() and time.time() < deadline:
            try:
                msg = _drain_request(loop, q, timeout=0.2)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("type") == "llm_request":
                registry.handle_message("nick-codex", {
                    "type": "llm_result", "request_id": msg["request_id"],
                    "text": "second-ok", "response_model": "codex", "finish_reason": "stop",
                })
                return

    threading.Thread(target=serve, daemon=True).start()
    results: dict[str, object] = {}

    def run(key: str):
        try:
            results[key] = registry.dispatch("any", [{"role": "user", "content": key}],
                                             heartbeat_s=0.1, timeout=5.0).text
        except Exception as e:  # noqa: BLE001
            results[key] = e

    t1 = threading.Thread(target=run, args=("first",))
    t1.start()
    time.sleep(0.05)  # let the first dispatch take the slot
    t0 = time.time()
    t2 = threading.Thread(target=run, args=("second",))
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    stop.set()
    assert results.get("first") == "first-ok", results
    assert results.get("second") == "second-ok", results
    assert time.time() - t0 >= 0.2
    loop.call_soon_threadsafe(loop.stop)


def test_dispatch_explicit_slot_wait_still_caps_busy_wait():
    loop, _t = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=0.15, slot_wait_s=0.1)
    session, _q = _register(registry, loop, worker_id="busy", name="busy")
    session.active = session.concurrency  # hold the only slot forever
    t0 = time.time()
    with pytest.raises(ProviderError, match="no healthy worker connected"):
        registry.dispatch("any", [{"role": "user", "content": "hi"}], slot_wait_s=0.2)
    assert 0.15 <= time.time() - t0 < 3.0
    loop.call_soon_threadsafe(loop.stop)


def test_busy_worker_disconnect_starts_reconnect_grace():
    loop, _t = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=0.3, slot_wait_s=0.1)
    session, _q = _register(registry, loop, worker_id="busy", name="busy")
    session.active = session.concurrency

    def drop():
        time.sleep(0.4)  # longer than the grace window, while still busy
        registry.unregister("busy")

    threading.Thread(target=drop, daemon=True).start()
    t0 = time.time()
    with pytest.raises(WorkerUnavailableError, match="grace window"):
        registry.dispatch("any", [{"role": "user", "content": "hi"}])
    elapsed = time.time() - t0
    # waited while busy (~0.4s), then the 0.3s grace window after the disconnect
    assert 0.6 <= elapsed < 3.0, elapsed
    loop.call_soon_threadsafe(loop.stop)
