"""Job cancellation: POST /jobs/{id}/cancel, in-flight abort (worker, Blender, build.py), worker protocol."""
from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen import builder, pipeline, postprocess, server
from sculta_gen.pipeline import GenOptions, JobCanceledError
from sculta_gen.server import create_app
from sculta_gen.worker_client import run_worker_client
from sculta_gen.worker_pool import WorkerRegistry

ROOT = "root-admin-secret-for-cancel-tests"


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _wait(c, jid, statuses=("completed", "failed", "paused", "canceled"), timeout=15.0):
    deadline = time.time() + timeout
    j = {}
    while time.time() < deadline:
        j = c.get(f"/jobs/{jid}").json()
        if j["status"] in statuses:
            return j
        time.sleep(0.05)
    raise AssertionError(f"job {jid} did not reach {statuses}: {j}")


def _submit(c, paused=True, provider="openai", model="m", headers=None):
    r = c.post("/jobs", files={"image": ("in.png", _png(), "image/png")},
               data={"provider": provider, "model": model, "iters": "3",
                     "paused": "true" if paused else "false"}, headers=headers or {})
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


def _write_checkpoint(job_dir: Path, n: int) -> None:
    itdir = job_dir / "out" / "iterations"
    itdir.mkdir(parents=True, exist_ok=True)
    entries = {}
    for it in range(1, n + 1):
        (itdir / f"v{it}.sculta").write_text("a = box(1,1,1)\n")
        (itdir / f"v{it}.glb").write_bytes(b"glTF")
        (itdir / f"v{it}_sheet.png").write_bytes(b"sheet")
        entries[str(it)] = {"iteration": it, "compiled": True, "sculta_file": f"v{it}.sculta",
                            "glb_file": f"v{it}.glb", "sheet_file": f"v{it}_sheet.png"}
    (itdir / "checkpoint.json").write_text(json.dumps({"version": 1, "iterations": entries}))


def _fake_done(image_path, opts, progress=None, log=None):
    os.makedirs(opts.out_dir, exist_ok=True)
    with open(os.path.join(opts.out_dir, "model.glb"), "wb") as f:
        f.write(b"glTF")
    return {"final_iteration": opts.iters, "glb": {"faces": 6}}


def _blocking_generate(started: threading.Event, stage: str = "generating"):
    """Fake generate_model that waits on opts.cancel_event like the real pipeline does."""

    def fake(image_path, opts, progress=None, log=None):
        if progress:
            progress({"iteration": 1, "stage": stage})
        started.set()
        ev = opts.cancel_event
        deadline = time.time() + 20
        while time.time() < deadline:
            if ev is not None and ev.wait(0.05):
                raise JobCanceledError("job canceled")
        raise RuntimeError("not canceled in time")

    return fake


# ------------------------------------------------------------------ queued / paused
def test_cancel_paused_job(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        jid = _submit(c, paused=True)
        r = c.post(f"/jobs/{jid}/cancel")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "canceled" and body["stage"] == "canceled"
        assert body["error"] is None and body["finished_at"]
        assert "CANCELED job=" + jid in (jobs / jid / "job.log").read_text()
        q = c.get("/queue").json()
        assert q["counts"]["canceled"] == 1 and q["counts"]["paused"] == 0
        # idempotent
        r2 = c.post(f"/jobs/{jid}/cancel")
        assert r2.status_code == 200 and r2.json()["status"] == "canceled"


def test_cancel_queued_job_removed_from_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(server, "generate_model", _fake_done)
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        assert c.post("/queue/pause").status_code == 200
        jid = _submit(c, paused=False)
        assert c.get(f"/jobs/{jid}").json()["status"] == "queued"
        assert c.get("/queue").json()["pending"] == 1
        r = c.post(f"/jobs/{jid}/cancel")
        assert r.status_code == 200 and r.json()["status"] == "canceled"
        assert c.get("/queue").json()["pending"] == 0
        c.post("/queue/resume")
        time.sleep(0.6)
        assert c.get(f"/jobs/{jid}").json()["status"] == "canceled"


def test_cancel_viewer_forbidden_and_terminal_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(server, "generate_model", _fake_done)
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs), auth_token=ROOT)) as c:
        h = _bearer(ROOT)
        jid = _submit(c, paused=True, headers=h)
        viewer = c.post("/tokens", json={"name": "v", "scopes": ["viewer"]}, headers=h).json()["token"]
        assert c.post(f"/jobs/{jid}/cancel", headers=_bearer(viewer)).status_code == 403
        assert c.get(f"/jobs/{jid}", headers=h).json()["status"] == "paused"
        submit = c.post("/tokens", json={"name": "s", "scopes": ["submit"]}, headers=h).json()["token"]
        assert c.post(f"/jobs/{jid}/cancel", headers=_bearer(submit)).status_code == 200

        done = _submit(c, paused=False, headers=h)
        assert _wait_auth(c, done, h)["status"] == "completed"
        r = c.post(f"/jobs/{done}/cancel", headers=h)
        assert r.status_code == 409 and "completed" in r.json()["detail"]

        def boom(image_path, opts, progress=None, log=None):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(server, "generate_model", boom)
        bad = _submit(c, paused=False, headers=h)
        assert _wait_auth(c, bad, h)["status"] == "failed"
        assert c.post(f"/jobs/{bad}/cancel", headers=h).status_code == 409
        assert c.post("/jobs/" + "0" * 32 + "/cancel", headers=h).status_code == 404


def _wait_auth(c, jid, h, statuses=("completed", "failed", "paused", "canceled"), timeout=15.0):
    deadline = time.time() + timeout
    j = {}
    while time.time() < deadline:
        j = c.get(f"/jobs/{jid}", headers=h).json()
        if j["status"] in statuses:
            return j
        time.sleep(0.05)
    raise AssertionError(f"job {jid} did not reach {statuses}: {j}")


# ------------------------------------------------------------------ running
def test_cancel_running_job_mid_llm_wait(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    started = threading.Event()
    monkeypatch.setattr(server, "generate_model", _blocking_generate(started))
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs), api_workers=1)) as c:
        jid = _submit(c, paused=False)
        assert started.wait(5)
        r = c.post(f"/jobs/{jid}/cancel")
        assert r.status_code == 202, r.text
        assert r.json()["stage"] == "canceling" and r.json()["status"] == "running"
        t0 = time.time()
        j = _wait(c, jid, ("canceled", "failed", "completed"), timeout=5)
        assert j["status"] == "canceled", j
        assert time.time() - t0 < 3
        assert j["stage"] == "canceled" and j["error"] is None and j["finished_at"]
        log = (jobs / jid / "job.log").read_text()
        assert f"CANCEL requested job={jid}" in log
        assert f"DONE job={jid} status=canceled" in log
        assert "FAILED" not in log
        # second click after it finished canceling is idempotent
        assert c.post(f"/jobs/{jid}/cancel").status_code == 200
        q = c.get("/queue").json()
        assert q["running_api_jobs"] == 0 and q["counts"]["canceled"] == 1


def test_cancel_running_job_in_blender_frees_slot_and_keeps_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    started = threading.Event()
    monkeypatch.setattr(server, "generate_model", _blocking_generate(started, "post-processing (Blender)"))
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs), api_workers=1)) as c:
        jid = _submit(c, paused=False)
        assert started.wait(5)
        _write_checkpoint(jobs / jid, 1)
        assert c.post(f"/jobs/{jid}/cancel").status_code == 202
        j = _wait(c, jid, ("canceled", "failed", "completed"), timeout=5)
        assert j["status"] == "canceled"
        assert j["checkpoint_iteration"] == 1
        assert (jobs / jid / "out" / "iterations" / "checkpoint.json").is_file()
        # slot freed: the next job starts right away
        monkeypatch.setattr(server, "generate_model", _fake_done)
        nxt = _submit(c, paused=False)
        assert _wait(c, nxt)["status"] == "completed"


def test_canceled_job_can_be_resumed_or_refined(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    started = threading.Event()
    monkeypatch.setattr(server, "generate_model", _blocking_generate(started))
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        jid = _submit(c, paused=False)
        assert started.wait(5)
        c.post(f"/jobs/{jid}/cancel")
        assert _wait(c, jid)["status"] == "canceled"
        # refine without checkpoint -> 409
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "make it red"})
        assert r.status_code == 409
        _write_checkpoint(jobs / jid, 1)
        monkeypatch.setattr(server, "generate_model", _fake_done)
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "make it red", "add_iters": 1})
        assert r.status_code == 202, r.text
        assert r.json()["iters"] == 2
        assert _wait(c, jid)["status"] == "completed"

        started2 = threading.Event()
        monkeypatch.setattr(server, "generate_model", _blocking_generate(started2))
        jid2 = _submit(c, paused=False)
        assert started2.wait(5)
        c.post(f"/jobs/{jid2}/cancel")
        assert _wait(c, jid2)["status"] == "canceled"
        monkeypatch.setattr(server, "generate_model", _fake_done)
        r = c.post(f"/jobs/{jid2}/resume")
        assert r.status_code == 200 and r.json()["status"] == "queued"
        assert _wait(c, jid2)["status"] == "completed"
        assert c.get(f"/jobs/{jid2}").json()["error"] is None


def test_canceled_queued_job_stays_canceled_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(server, "generate_model", _fake_done)
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        jid = _submit(c, paused=True)
        assert c.post(f"/jobs/{jid}/cancel").status_code == 200
    with TestClient(create_app(str(jobs))) as c:
        assert c.get(f"/jobs/{jid}").json()["status"] == "canceled"


# ------------------------------------------------------------------ worker pool protocol
def _loop_thread():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    return loop


def _register(registry, loop, worker_id, name, concurrency=1):
    q: asyncio.Queue = asyncio.Queue()
    registry.register(loop, q, worker_id=worker_id, name=name, backends=["codex"], concurrency=concurrency)
    return q


def _get(loop, q, timeout=3.0):
    return asyncio.run_coroutine_threadsafe(q.get(), loop).result(timeout=timeout)


def test_dispatch_cancel_mid_stream_sends_cancel_and_frees_slot():
    loop = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=2.0)
    q = _register(registry, loop, "w1", "nick")
    ev = threading.Event()
    out: dict = {}

    def run():
        try:
            registry.dispatch("codex", [{"role": "user", "content": "hi"}], cancel_event=ev)
        except BaseException as e:  # noqa: BLE001
            out["exc"] = e

    t = threading.Thread(target=run)
    t.start()
    msg = _get(loop, q)
    assert msg["type"] == "llm_request"
    registry.handle_message("w1", {"type": "llm_chunk", "request_id": msg["request_id"], "delta": "abc"})
    assert registry.list_workers()[0]["active"] == 1
    t0 = time.time()
    ev.set()
    t.join(timeout=3)
    assert not t.is_alive()
    assert isinstance(out.get("exc"), JobCanceledError), out
    assert time.time() - t0 < 1.5
    cancel = _get(loop, q)
    assert cancel == {"type": "cancel", "req_id": msg["request_id"]}
    assert registry.list_workers()[0]["active"] == 0
    loop.call_soon_threadsafe(loop.stop)


def test_dispatch_cancel_while_waiting_for_busy_worker_slot():
    loop = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=5.0)
    session_q = _register(registry, loop, "busy", "busy")
    for w in registry._workers.values():
        w.active = w.concurrency
    ev = threading.Event()
    out: dict = {}

    def run():
        try:
            registry.dispatch("codex", [{"role": "user", "content": "hi"}], cancel_event=ev)
        except BaseException as e:  # noqa: BLE001
            out["exc"] = e

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.3)
    assert t.is_alive()
    t0 = time.time()
    ev.set()
    t.join(timeout=3)
    assert isinstance(out.get("exc"), JobCanceledError), out
    assert time.time() - t0 < 1.0
    assert session_q.empty()
    loop.call_soon_threadsafe(loop.stop)


def test_worker_client_handles_cancel_message_and_frees_slot():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    started = threading.Event()
    killed = threading.Event()
    second_done = threading.Event()

    def runner(model, messages, *, system=None, effort=None, timeout=1800.0,
               default_backend="codex", on_chunk=None, cancel_event=None):
        from sculta_gen.cli_backends import CLIResult
        text = messages[-1]["content"] if isinstance(messages[-1]["content"], str) else ""
        if "slow" in json.dumps(messages):
            started.set()
            deadline = time.time() + 15
            while time.time() < deadline:
                if cancel_event is not None and cancel_event.wait(0.05):
                    killed.set()
                    from sculta_gen.cli_backends import CLIBackendError
                    raise CLIBackendError("codex CLI cancelled", backend="codex")
            raise RuntimeError("slow request was never canceled")
        second_done.set()
        return CLIResult(text="ok " + text, backend="codex", model="codex", usage={})

    async def fake_server(ws):
        reg = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "registered", "server_version": "test"}))
        await ws.send(json.dumps({"type": "llm_request", "request_id": "slowreq1", "model": "codex",
                                  "messages": [{"role": "user", "content": "slow"}]}))
        while not started.is_set():
            await asyncio.sleep(0.02)
        await ws.send(json.dumps({"type": "cancel", "req_id": "slowreq1"}))
        while not killed.is_set():
            await asyncio.sleep(0.02)
        # slot must be free now: concurrency=1, so this only runs if the canceled request released it
        await ws.send(json.dumps({"type": "llm_request", "request_id": "nextreq2", "model": "codex",
                                  "messages": [{"role": "user", "content": "fast"}]}))
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if msg.get("type") == "llm_result" and msg.get("request_id") == "nextreq2":
                return
            if msg.get("request_id") == "slowreq1" and msg.get("type") in ("llm_result", "llm_error"):
                raise AssertionError(f"canceled request reported back: {msg}")

    async def main():
        import websockets
        stop = asyncio.Event()
        async with websockets.serve(fake_server, "127.0.0.1", port):
            client = asyncio.create_task(run_worker_client(
                f"http://127.0.0.1:{port}", backends_csv="codex", backend_runner=runner,
                backend_detector=lambda: {"codex": {"available": True}}, log=lambda _s: None,
                stop_event=stop, concurrency=1, max_reconnects=0))
            await asyncio.wait_for(_wait_async(second_done), timeout=15)
            stop.set()
            try:
                await asyncio.wait_for(client, timeout=5)
            except asyncio.TimeoutError:
                client.cancel()

    async def _wait_async(ev):
        while not ev.is_set():
            await asyncio.sleep(0.02)

    asyncio.run(main())
    assert killed.is_set() and second_done.is_set()


# ------------------------------------------------------------------ local subprocesses
def _sleep_script(path: Path) -> str:
    path.write_text("#!/bin/sh\nsleep 60\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_blender_subprocess_terminated_on_cancel(tmp_path, monkeypatch):
    fake = _sleep_script(tmp_path / "blender")
    src = tmp_path / "in.glb"
    from sculta_gen.rig import write_glb
    write_glb(str(src), {"asset": {"version":"2.0"}, "nodes":[]}, [])
    ev = threading.Event()
    out: dict = {}

    def run():
        try:
            postprocess.run_blender_post(str(src), str(tmp_path / "out.glb"), blender_bin=fake, timeout=60,
                                         cancel_event=ev)
        except BaseException as e:  # noqa: BLE001
            out["exc"] = e

    procs_before = _sleep_pids()
    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.6)
    t0 = time.time()
    ev.set()
    t.join(timeout=6)
    assert isinstance(out.get("exc"), JobCanceledError), out
    assert time.time() - t0 < 4
    time.sleep(0.2)
    assert _sleep_pids() <= procs_before


def _sleep_pids() -> set[int]:
    res = subprocess.run(["pgrep", "-f", "sleep 60"], capture_output=True, text=True)
    return {int(x) for x in res.stdout.split()}


def test_blender_slot_wait_wakes_on_cancel(monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_BLENDER_CONCURRENCY", "1")
    held = postprocess.blender_slot()
    held.__enter__()
    try:
        ev = threading.Event()
        out: dict = {}

        def run():
            try:
                with postprocess.blender_slot(cancel_event=ev):
                    out["entered"] = True
            except BaseException as e:  # noqa: BLE001
                out["exc"] = e

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.3)
        ev.set()
        t.join(timeout=3)
        assert isinstance(out.get("exc"), JobCanceledError), out
        assert "entered" not in out
    finally:
        held.__exit__(None, None, None)
    # slot released properly afterwards
    with postprocess.blender_slot():
        pass


def test_build_py_terminated_on_cancel(tmp_path):
    ev = threading.Event()
    out: dict = {}

    def run():
        try:
            builder.run_build_py("import time\ntime.sleep(60)\n", str(tmp_path / "b"), timeout=60, cancel_event=ev)
        except BaseException as e:  # noqa: BLE001
            out["exc"] = e

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.8)
    t0 = time.time()
    ev.set()
    t.join(timeout=6)
    assert isinstance(out.get("exc"), JobCanceledError), out
    assert time.time() - t0 < 4


def test_pipeline_checks_cancel_before_llm_call(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    calls = []

    class P:
        def generate(self, *a, **k):
            calls.append(1)
            return "x", {}

    monkeypatch.setattr(pipeline, "get_provider", lambda name, **kw: P())
    monkeypatch.setattr(pipeline, "ScultaRunner", lambda binary=None: type("R", (), {"binary": "sculta", "cancel_event": None})())
    ev = threading.Event()
    ev.set()
    with pytest.raises(JobCanceledError):
        pipeline.generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(tmp_path / "o"),
                                                     iters=1, postprocess=False, cancel_event=ev))
    assert calls == []
    m = json.loads((tmp_path / "o" / "metrics.json").read_text())
    assert m["status"] == "canceled"


def test_dashboard_has_cancel_controls():
    html = (Path(server.__file__).parent / "assets" / "dashboard.html").read_text()
    assert 'id="dCancel"' in html
    assert "Confirm cancel" in html
    assert 'window.confirm("Cancel' not in html
    assert '["canceled", "Canceled"]' in html
    assert ".pill.canceled" in html
