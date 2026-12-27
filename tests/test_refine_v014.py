"""v0.14.0: refine iterations, stale error clearing, worker failover log, worker/Blender pipelining."""
from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen import pipeline, server
from sculta_gen.pipeline import GenOptions, generate_model
from sculta_gen.server import create_app
from sculta_gen.worker_pool import WorkerRegistry

ROOT = "root-admin-secret-for-refine-tests"
F = chr(96) * 3
SCULTA_REPLY = F + "sculta\na = box(1,1,1)\n" + F


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _wait(c, jid, statuses=("completed", "failed", "paused"), timeout=15.0):
    deadline = time.time() + timeout
    j = {}
    while time.time() < deadline:
        j = c.get(f"/jobs/{jid}").json()
        if j["status"] in statuses:
            return j
        time.sleep(0.05)
    raise AssertionError(f"job {jid} did not reach {statuses}: {j}")


def _write_checkpoint(job_dir: Path, n: int) -> None:
    itdir = job_dir / "out" / "iterations"
    itdir.mkdir(parents=True, exist_ok=True)
    entries = {}
    for it in range(1, n + 1):
        (itdir / f"v{it}.sculta").write_text("a = box(1,1,1)\n")
        from sculta_gen.rig import write_glb
        write_glb(str(itdir / f"v{it}.glb"), {"asset":{"version":"2.0"}}, [])
        (itdir / f"v{it}_sheet.png").write_bytes(b"sheet")
        entries[str(it)] = {"iteration": it, "compiled": True, "sculta_file": f"v{it}.sculta",
                            "glb_file": f"v{it}.glb", "sheet_file": f"v{it}_sheet.png"}
    (itdir / "checkpoint.json").write_text(json.dumps({"version": 1, "iterations": entries}))


def _submit(c, paused=True, iters=3, provider="openai", model="m", headers=None):
    r = c.post("/jobs", files={"image": ("in.png", _png(), "image/png")},
               data={"provider": provider, "model": model, "iters": str(iters),
                     "paused": "true" if paused else "false"}, headers=headers or {})
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


def _fake_done(image_path, opts, progress=None, log=None):
    os.makedirs(opts.out_dir, exist_ok=True)
    with open(os.path.join(opts.out_dir, "model.glb"), "wb") as f:
        f.write(b"glTF")
    return {"final_iteration": opts.iters, "glb": {"faces": 6}}


def test_refine_completed_job_happy_path(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(server, "generate_model", _fake_done)
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        jid = _submit(c, paused=False, iters=3)
        j = _wait(c, jid)
        assert j["status"] == "completed"
        _write_checkpoint(jobs / jid, 3)
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "  steering wheel must be controllable  "})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["iters"] == 4
        assert body["refinements"][0]["from_iteration"] == 3
        assert body["refinements"][0]["to_iteration"] == 4
        assert body["refinements"][0]["comment"] == "steering wheel must be controllable"
        req = json.loads((jobs / jid / "request.json").read_text())
        assert req["iters"] == 4 and len(req["refinements"]) == 1
        done = _wait(c, jid)
        assert done["status"] == "completed" and done["iters"] == 4
        assert done["error"] is None
        log = (jobs / jid / "job.log").read_text()
        assert f"REFINE job={jid} +1 iter (iters=4) comment=steering wheel must be controllable" in log


def test_refine_validation_and_conflicts(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        jid = _submit(c, paused=True, iters=3)
        d = jobs / jid
        assert c.post(f"/jobs/{jid}/refine", json={"comment": "x"}).status_code == 409
        job = json.loads((d / "job.json").read_text())
        job.update(status="failed", error="interrupted by server restart")
        (d / "job.json").write_text(json.dumps(job))
        assert c.post(f"/jobs/{jid}/refine", json={"comment": "x"}).status_code == 409
        _write_checkpoint(d, 1)
        for bad in ({}, {"comment": ""}, {"comment": "   "}, {"comment": 5},
                    {"comment": "x" * 4001},
                    {"comment": "x", "add_iters": 0}, {"comment": "x", "add_iters": 6},
                    {"comment": "x", "add_iters": "2"}, {"comment": "x", "add_iters": True},
                    {"comment": "x", "add_iters": 1.5}):
            r = c.post(f"/jobs/{jid}/refine", json=bad)
            assert r.status_code in (400, 422), (bad, r.status_code, r.text)
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "add mirrors", "add_iters": 2})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["iters"] == 3
        assert body["refinements"][0]["from_iteration"] == 1 and body["refinements"][0]["to_iteration"] == 3
        assert body["error"] is None
        assert c.post("/jobs/ffffffffffffffffffffffffffffffff/refine", json={"comment": "x"}).status_code == 404


def test_refine_viewer_token_forbidden(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs), auth_token=ROOT)) as c:
        jid = _submit(c, paused=True, headers=_bearer(ROOT))
        d = jobs / jid
        job = json.loads((d / "job.json").read_text())
        job["status"] = "completed"
        (d / "job.json").write_text(json.dumps(job))
        _write_checkpoint(d, 3)
        viewer = c.post("/tokens", json={"name": "v", "scopes": ["viewer"]}, headers=_bearer(ROOT)).json()["token"]
        submit = c.post("/tokens", json={"name": "s", "scopes": ["submit"]}, headers=_bearer(ROOT)).json()["token"]
        assert c.post(f"/jobs/{jid}/refine", json={"comment": "x"}, headers=_bearer(viewer)).status_code == 403
        assert c.post(f"/jobs/{jid}/refine", json={"comment": "x"}).status_code == 401
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "x"}, headers=_bearer(submit))
        assert r.status_code == 202, r.text


def test_refine_running_job_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    started, release = threading.Event(), threading.Event()

    def slow(image_path, opts, progress=None, log=None):
        started.set()
        release.wait(10)
        return _fake_done(image_path, opts)

    monkeypatch.setattr(server, "generate_model", slow)
    with TestClient(create_app(str(tmp_path / "jobs"))) as c:
        jid = _submit(c, paused=False)
        assert started.wait(5)
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "x"})
        assert r.status_code == 409 and "running" in r.json()["detail"]
        release.set()
        _wait(c, jid)


def test_stale_error_cleared_on_resume_and_start(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(server, "generate_model", _fake_done)
    jobs = tmp_path / "jobs"
    with TestClient(create_app(str(jobs))) as c:
        ids = []
        for _ in range(2):
            jid = _submit(c, paused=True)
            p = jobs / jid / "job.json"
            job = json.loads(p.read_text())
            job.update(error="interrupted by server restart", finished_at=123.0)
            p.write_text(json.dumps(job))
            ids.append(jid)
        r = c.post(f"/jobs/{ids[0]}/resume")
        assert r.status_code == 200 and r.json()["error"] is None
        j = _wait(c, ids[0])
        assert j["status"] == "completed" and j["error"] is None
        r = c.post("/jobs/resume-all")
        assert ids[1] in r.json()["job_ids"]
        j = _wait(c, ids[1])
        assert j["status"] == "completed" and j["error"] is None
        assert json.loads((jobs / ids[1] / "job.json").read_text())["error"] is None


def test_run_job_start_clears_stale_error(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "generate_model", _fake_done)
    d = tmp_path / "job"
    (d / "out").mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({"job_id": "a" * 32, "status": "running",
                                           "error": "interrupted by server restart", "finished_at": 5.0}))
    img = tmp_path / "in.png"
    img.write_bytes(_png())
    server._run_job("a" * 32, str(img), GenOptions(provider="openai", model="m", out_dir=str(d / "out")), str(d))
    job = json.loads((d / "job.json").read_text())
    assert job["status"] == "completed" and job["error"] is None


class FakeRunner:
    binary = "/fake/sculta"

    def compile_script(self, path, glb):
        from sculta_gen.rig import write_glb
        write_glb(str(glb), {"asset":{"version":"2.0"}}, [])
        return True, "", {}

    def render_hero(self, s, i, out):
        with open(out, "wb") as f:
            f.write(b"hero")
        return True

    def render_sheet(self, s, i, out):
        with open(out, "wb") as f:
            f.write(b"sheet")
        return True

    def inspect_glb(self, g, s=None):
        return {"faces": 6, "parts": 1, "instances": 1, "watertight": True, "glb_bytes": 8}


_SCULTA_CALLS = {"n": 0}


class Provider:
    name = "openai"

    def __init__(self):
        self.calls = []

    def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
        self.calls.append(messages[0]["content"][0]["text"])
        _SCULTA_CALLS["n"] += 1
        n = _SCULTA_CALLS["n"]
        return F + f"sculta\na = box(1,1,1)\n# call {n}\n" + F, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def _install(monkeypatch, provider):
    monkeypatch.setattr(pipeline, "get_provider", lambda name, **kw: provider)
    monkeypatch.setattr(pipeline, "ScultaRunner", lambda b=None: FakeRunner())
    monkeypatch.setattr(pipeline, "analyze_glb_connectivity", lambda g: {"status": "ok", "connected_components": 1,
                                                                         "floating_count": 0, "floating_parts": []})
    monkeypatch.setattr(pipeline, "run_lint", lambda p, runner=None, profile=None: {
        "available": True, "status": "clean", "clean": True, "issues": [], "counts": {}})
    monkeypatch.setattr(pipeline, "resolve_blender", lambda b=None: None)


def test_refine_restores_checkpoints_and_injects_comment(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    out = tmp_path / "o"
    p1 = Provider()
    _install(monkeypatch, p1)
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=3,
                                            builder_mode="sculta", postprocess=False))
    assert m["status"] == "completed" and len(p1.calls) == 3

    p2 = Provider()
    _install(monkeypatch, p2)
    logs = []
    refs = [{"from_iteration": 3, "to_iteration": 4, "comment": "steering wheel must be controllable",
             "created_at": 1.0}]
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=4,
                                            builder_mode="sculta", postprocess=False, refinements=refs),
                       log=logs.append)
    assert m["status"] == "completed"
    assert len(p2.calls) == 1, "only the new iteration should call the LLM"
    prompt = p2.calls[0]
    assert "## User Refinement Request" in prompt
    assert "steering wheel must be controllable" in prompt
    assert "SEPARATE named part" in prompt and "pivot" in prompt
    assert "iteration 4" in prompt
    assert "Build on the previous successful script" in prompt
    assert "Keep existing part names" in prompt
    assert "SCULTA LANGUAGE REFERENCE START" in prompt
    assert "Generation budgets" in prompt
    for it in (1, 2, 3):
        assert any(f"iter {it}: restored from checkpoint (skipping LLM call)" in l for l in logs)
    assert [r["iteration"] for r in m["iterations"]] == [1, 2, 3, 4]

    p3 = Provider()
    _install(monkeypatch, p3)
    refs.append({"from_iteration": 4, "to_iteration": 5, "comment": "make the tires rubber", "created_at": 2.0})
    generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=5,
                                        builder_mode="sculta", postprocess=False, refinements=refs))
    assert len(p3.calls) == 1
    assert "make the tires rubber" in p3.calls[0]
    assert "do not regress" in p3.calls[0] and "steering wheel must be controllable" in p3.calls[0]


def test_refine_end_to_end_through_server_uses_real_pipeline(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    p1 = Provider()
    _install(monkeypatch, p1)
    with TestClient(create_app(str(jobs))) as c:
        jid = _submit(c, paused=False, iters=2)
        assert _wait(c, jid)["status"] == "completed"
        assert len(p1.calls) == 2
        p2 = Provider()
        _install(monkeypatch, p2)
        r = c.post(f"/jobs/{jid}/refine", json={"comment": "doors must open"})
        assert r.status_code == 202, r.text
        j = _wait(c, jid)
        assert j["status"] == "completed" and j["iters"] == 3
        assert len(p2.calls) == 1 and "doors must open" in p2.calls[0]
        assert j["refinements"][0]["comment"] == "doors must open"


def _loop_thread():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    return loop


def _register(registry, loop, worker_id, name):
    q: asyncio.Queue = asyncio.Queue()
    registry.register(loop, q, worker_id=worker_id, name=name, backends=["codex"], concurrency=1)
    return q


def _wid(registry, q):
    for w in list(registry._workers.values()):
        if w.send_queue is q:
            return w.worker_id
    raise AssertionError("not registered")


def _get(loop, q, timeout=3.0):
    return asyncio.run_coroutine_threadsafe(q.get(), loop).result(timeout=timeout)


def test_worker_disconnect_midstream_logs_failover():
    loop = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=2.0)
    q1 = _register(registry, loop, "w1", "nick-codex")
    events = []

    def scenario():
        msg = _get(loop, q1)
        registry.handle_message(_wid(registry, q1), {"type": "llm_chunk", "request_id": msg["request_id"],
                                                     "delta": "abc"})
        time.sleep(0.05)
        registry.unregister("w1")
        time.sleep(0.1)
        q2 = _register(registry, loop, "w2", "oleg-codex")
        m2 = _get(loop, q2)
        registry.handle_message("w2", {"type": "llm_result", "request_id": m2["request_id"], "text": "ok"})

    threading.Thread(target=scenario, daemon=True).start()
    res = registry.dispatch("codex", [{"role": "user", "content": "hi"}], on_progress=events.append, heartbeat_s=5)
    assert res.text == "ok"
    msgs = [e.get("message", "") for e in events if isinstance(e, dict)]
    assert any("worker nick-codex disconnected after 3 chars" in m and "retrying on another worker" in m
               for m in msgs), msgs
    assert any("retrying on worker oleg-codex" in m for m in msgs), msgs
    loop.call_soon_threadsafe(loop.stop)


def test_worker_rate_limit_logs_failover():
    loop = _loop_thread()
    registry = WorkerRegistry(worker_wait_timeout_s=2.0)
    q1 = _register(registry, loop, "w1", "nick-codex")
    q2 = _register(registry, loop, "w2", "oleg-codex")
    events = []

    def scenario():
        msg = _get(loop, q1)
        registry.handle_message("w1", {"type": "llm_error", "request_id": msg["request_id"],
                                       "error": "429 rate limit", "rate_limited": True, "retry_after": 60})
        deadline = time.time() + 4
        while time.time() < deadline:
            try:
                m2 = _get(loop, q2, timeout=0.3)
            except Exception:
                continue
            if m2.get("type") == "llm_request":
                registry.handle_message("w2", {"type": "llm_result", "request_id": m2["request_id"], "text": "ok2"})
                return

    threading.Thread(target=scenario, daemon=True).start()
    res = registry.dispatch("codex", [{"role": "user", "content": "hi"}], on_progress=events.append, heartbeat_s=5)
    assert res.text == "ok2"
    msgs = [e.get("message", "") for e in events if isinstance(e, dict)]
    assert any("worker nick-codex rate limited after 0 chars" in m and "retrying on another worker" in m
               for m in msgs), msgs
    loop.call_soon_threadsafe(loop.stop)


def test_pipeline_logs_worker_failover_message(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())

    class P(Provider):
        def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
            on_progress({"message": "worker nick disconnected after 12 chars (3.0s); retrying on another worker..."})
            on_progress({"chars": 5, "elapsed_s": 15})
            return SCULTA_REPLY, {}

    _install(monkeypatch, P())
    logs = []
    generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(tmp_path / "o"), iters=1,
                                        builder_mode="sculta", postprocess=False), log=logs.append)
    assert "iter 1: worker nick disconnected after 12 chars (3.0s); retrying on another worker..." in logs, logs
    assert "iter 1: streaming... 5 chars (15s)" in logs


def test_worker_job_starts_while_others_in_local_blender(tmp_path, monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_BLENDER_CONCURRENCY", "1")
    app = create_app(str(tmp_path / "jobs"))
    registry: WorkerRegistry = app.state.worker_registry
    loop = _loop_thread()
    in_blender = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    order = []
    lock = threading.Lock()

    def fake(image_path, opts, progress=None, log=None):
        with lock:
            order.append(opts.out_dir)
            idx = len(order)
        if idx == 1:
            progress({"iteration": 1, "stage": "generating"})
            time.sleep(0.3)
            progress({"iteration": 1, "stage": "post-processing (Blender)"})
            in_blender.set()
            release.wait(15)
        else:
            second_started.set()
            release.wait(15)
        return _fake_done(image_path, opts)

    monkeypatch.setattr(server, "generate_model", fake)
    with TestClient(app) as c:
        _register(registry, loop, "w1", "solo")
        a = _submit(c, paused=False, provider="worker", model="codex")
        b = _submit(c, paused=True, provider="worker", model="codex")
        assert in_blender.wait(5)
        time.sleep(0.8)
        assert c.get(f"/jobs/{b}").json()["status"] == "paused"
        assert c.post(f"/jobs/{b}/resume").status_code == 200
        assert second_started.wait(5), "queued worker job did not start while the first was in Blender"
        assert c.get(f"/jobs/{a}").json()["status"] == "running"
        release.set()
        assert _wait(c, a)["status"] == "completed"
        assert _wait(c, b)["status"] == "completed"
    loop.call_soon_threadsafe(loop.stop)


def test_worker_jobs_do_not_overlap_while_all_generating(tmp_path, monkeypatch):
    app = create_app(str(tmp_path / "jobs"))
    registry: WorkerRegistry = app.state.worker_registry
    loop = _loop_thread()
    generating = threading.Event()
    release = threading.Event()
    started = []

    def fake(image_path, opts, progress=None, log=None):
        started.append(opts.out_dir)
        progress({"iteration": 1, "stage": "generating"})
        generating.set()
        release.wait(15)
        return _fake_done(image_path, opts)

    monkeypatch.setattr(server, "generate_model", fake)
    with TestClient(app) as c:
        _register(registry, loop, "w1", "solo")
        a = _submit(c, paused=False, provider="worker", model="codex")
        assert generating.wait(5)
        b = _submit(c, paused=False, provider="worker", model="codex")
        time.sleep(1.2)
        assert c.get(f"/jobs/{b}").json()["status"] == "queued"
        assert len(started) == 1
        release.set()
        assert _wait(c, a)["status"] == "completed"
        assert _wait(c, b)["status"] == "completed"
    loop.call_soon_threadsafe(loop.stop)
