"""Per-iteration checkpointing and resume of the generation pipeline."""
import json
import os
import shutil

import pytest
from PIL import Image

from sculta_gen import pipeline
from sculta_gen.pipeline import GenOptions, generate_model
from sculta_gen.worker_pool import WorkerUnavailableError

F = chr(96) * 3
SCULTA_REPLY = F + "sculta\na = box(1,1,1)\n" + F


@pytest.fixture
def png(tmp_path):
    p = tmp_path / "in.png"
    Image.new("RGB", (64, 32), (200, 30, 30)).save(p)
    return str(p)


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
    """Records calls; fails (raises) on the call numbers listed in fail_on (1-based)."""
    name = "openai"

    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = set(fail_on)

    def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
        self.calls.append(messages[0]["content"][0]["text"])
        if len(self.calls) in self.fail_on:
            raise WorkerUnavailableError("no healthy worker connected for backend 'any'")
        _SCULTA_CALLS["n"] += 1
        n = _SCULTA_CALLS["n"]
        return F + f"sculta\na = box(1,1,1)\n# call {n}\n" + F, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def install(monkeypatch, provider, blender=False):
    monkeypatch.setattr(pipeline, "get_provider", lambda name, **kw: provider)
    monkeypatch.setattr(pipeline, "ScultaRunner", lambda b=None: FakeRunner())
    monkeypatch.setattr(pipeline, "analyze_glb_connectivity", lambda g: {"status": "ok", "connected_components": 1,
                                                                         "floating_count": 0, "floating_parts": []})
    monkeypatch.setattr(pipeline, "run_lint", lambda p, runner=None, profile=None: {
        "available": True, "status": "clean", "clean": True, "issues": [], "counts": {}})
    if not blender:
        monkeypatch.setattr(pipeline, "resolve_blender", lambda b=None: None)


def opts(out, iters=3, postprocess=False):
    return GenOptions(provider="openai", model="m", out_dir=str(out), iters=iters, builder_mode="sculta",
                      postprocess=postprocess)


def ckpt(out):
    with open(os.path.join(out, "iterations", "checkpoint.json")) as f:
        return json.load(f)


def test_mid_pipeline_resume_skips_finished_iteration(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    p1 = Provider(fail_on={2})
    install(monkeypatch, p1)
    with pytest.raises(WorkerUnavailableError):
        generate_model(png, opts(out))
    assert len(p1.calls) == 2
    assert os.path.exists(out / "iterations" / "v1_sheet.png")
    assert sorted(ckpt(out)["iterations"]) == ["1"]

    p2 = Provider()
    install(monkeypatch, p2)
    logs = []
    m = generate_model(png, opts(out), log=logs.append)
    assert m["status"] == "completed"
    assert len(p2.calls) == 2, p2.calls  # only iterations 2 and 3
    assert "iteration 2" in p2.calls[0]  # refinement prompt, built from restored iteration 1
    assert any("iter 1: restored from checkpoint (skipping LLM call)" in l for l in logs)
    assert (out / "model.glb").exists()
    assert [r["iteration"] for r in m["iterations"]] == [1, 2, 3]
    assert m["final_iteration"] == 3
    assert sorted(ckpt(out)["iterations"]) == ["1", "2", "3"]
    # prior LLM call metrics are preserved: 1 call before the crash + 2 after
    assert len(m["calls"]) == 3
    assert m["usage_total"]["input_tokens"] == 30


def test_resume_after_all_iterations_makes_no_llm_calls(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    p1 = Provider()
    install(monkeypatch, p1)
    real_copy = shutil.copyfile

    def crash_on_final(src, dst, *a, **k):
        if os.path.basename(dst) == "model.glb" and os.path.dirname(dst) == str(out):
            raise RuntimeError("simulated crash before final export")
        return real_copy(src, dst, *a, **k)

    monkeypatch.setattr(pipeline.shutil, "copyfile", crash_on_final)
    with pytest.raises(RuntimeError):
        generate_model(png, opts(out))
    assert len(p1.calls) == 3
    monkeypatch.setattr(pipeline.shutil, "copyfile", real_copy)

    p2 = Provider()
    install(monkeypatch, p2)
    m = generate_model(png, opts(out))
    assert p2.calls == []
    assert m["status"] == "completed" and (out / "model.glb").exists() and (out / "preview_sheet.png").exists()
    assert len(m["calls"]) == 3
    assert [r["iteration"] for r in m["iterations"]] == [1, 2, 3]


def _fake_blender(monkeypatch, crash: bool):
    monkeypatch.setattr(pipeline, "resolve_blender", lambda b=None: "/fake/blender")
    monkeypatch.setattr(pipeline, "blender_version", lambda b: "4.2.0")
    runs = []

    def post(raw_glb, post_glb, sheet, label, blender_bin, timeout, log):
        runs.append(label)
        if crash:
            raise KeyboardInterrupt("simulated container stop during Blender")
        from sculta_gen.rig import write_glb
        write_glb(str(post_glb), {"asset":{"version":"2.0","generator":"mock-post"}}, [])
        return {"ok": True, "rendered": False, "postprocess_elapsed_s": 0.1}

    monkeypatch.setattr(pipeline, "_postprocess_iteration", post)
    return runs


def test_crash_during_blender_resumes_without_llm(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    p1 = Provider()
    install(monkeypatch, p1, blender=True)
    _fake_blender(monkeypatch, crash=True)
    with pytest.raises(KeyboardInterrupt):
        generate_model(png, opts(out, iters=2, postprocess=True))
    assert len(p1.calls) == 1
    e = ckpt(out)["iterations"]["1"]
    assert e["compiled"] and e["rendered"] and not e["postprocessed"]
    assert not os.path.exists(out / "iterations" / "v1_post.glb")

    p2 = Provider()
    install(monkeypatch, p2, blender=True)
    runs = _fake_blender(monkeypatch, crash=False)
    logs = []
    m = generate_model(png, opts(out, iters=2, postprocess=True), log=logs.append)
    assert len(p2.calls) == 1, p2.calls  # iteration 1 skipped, only iteration 2 calls the LLM
    assert runs == ["iter 1", "iter 2"]
    assert any("iter 1: restored compiled model from checkpoint (skipping LLM call, running Blender post-process)"
               in l for l in logs)
    assert m["status"] == "completed"
    assert (out / "iterations" / "v1_post.glb").exists()
    assert b"mock-post" in (out / "model.glb").read_bytes()
    assert all(ckpt(out)["iterations"][k]["postprocessed"] for k in ("1", "2"))
    assert len(m["calls"]) == 2


def test_legacy_v0123_folder_without_checkpoint(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    p1 = Provider(fail_on={2})
    install(monkeypatch, p1)
    with pytest.raises(WorkerUnavailableError):
        generate_model(png, opts(out))
    os.remove(out / "iterations" / "checkpoint.json")  # folders written by v0.12.3 have no checkpoint

    p2 = Provider()
    install(monkeypatch, p2)
    logs = []
    m = generate_model(png, opts(out), log=logs.append)
    assert len(p2.calls) == 2, p2.calls
    assert any("iter 1: restored from checkpoint (skipping LLM call)" in l for l in logs)
    assert m["status"] == "completed" and (out / "model.glb").exists()
    assert [r["iteration"] for r in m["iterations"]] == [1, 2, 3]
    assert m["iterations"][0]["faces"] == 6
    assert len(m["calls"]) == 3  # restored from metrics.json
    assert sorted(ckpt(out)["iterations"]) == ["1", "2", "3"]


def test_legacy_python_builder_restores_build_py(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    itd = out / "iterations"
    # simulate a v0.12.3 python-builder run: no checkpoint, iteration 1 done
    p1 = Provider(fail_on={2})
    install(monkeypatch, p1)
    with pytest.raises(WorkerUnavailableError):
        generate_model(png, opts(out))
    os.remove(itd / "checkpoint.json")
    (itd / "v1_build.py").write_text("from sculta_dsl import *\nbox('a', (1, 1, 1))\n")
    ev = json.loads((itd / "v1_eval.json").read_text())
    ev["builder"] = "python"
    (itd / "v1_eval.json").write_text(json.dumps(ev))

    p2 = Provider()
    install(monkeypatch, p2)
    m = generate_model(png, GenOptions(provider="openai", model="m", out_dir=str(out), iters=2,
                                       builder_mode="python", postprocess=False))
    assert len(p2.calls) == 1
    assert m["builder_used"] == "sculta"  # iteration 2 (fresh) answered with raw sculta
    assert ckpt(out)["iterations"]["1"]["mode"] == "python"


def test_fresh_job_unchanged_and_invalid_checkpoint_ignored(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    p1 = Provider()
    install(monkeypatch, p1)
    logs = []
    m = generate_model(png, opts(out), log=logs.append)
    assert len(p1.calls) == 3 and m["status"] == "completed"
    assert not any("restored" in l or l.startswith("resume:") for l in logs)

    # corrupt checkpoint + missing sheet for iteration 2 -> iteration 2 is recomputed, others restored
    (out / "iterations" / "checkpoint.json").write_text("{not json")
    os.remove(out / "iterations" / "v2_sheet.png")
    p2 = Provider()
    install(monkeypatch, p2)
    m = generate_model(png, opts(out))
    assert len(p2.calls) == 1  # only iteration 2; iteration 3 is still intact and restored
    assert m["status"] == "completed"


def test_legacy_folder_crashed_in_blender_runs_only_blender(tmp_path, png, monkeypatch):
    out = tmp_path / "o"
    p1 = Provider()
    install(monkeypatch, p1, blender=True)
    _fake_blender(monkeypatch, crash=True)
    with pytest.raises(KeyboardInterrupt):
        generate_model(png, opts(out, iters=1, postprocess=True))
    os.remove(out / "iterations" / "checkpoint.json")

    p2 = Provider()
    install(monkeypatch, p2, blender=True)
    runs = _fake_blender(monkeypatch, crash=False)
    logs = []
    m = generate_model(png, opts(out, iters=1, postprocess=True), log=logs.append)
    assert p2.calls == [] and runs == ["iter 1"]
    assert any("running Blender post-process" in l for l in logs)
    assert m["status"] == "completed" and b"mock-post" in (out / "model.glb").read_bytes()


def test_variant_and_corruption_invalidate_cached_output_without_regeneration(tmp_path, png, monkeypatch):
    out = tmp_path / "variant"
    provider = Provider()
    install(monkeypatch, provider, blender=True)
    passes = _fake_blender(monkeypatch, crash=False)
    request = opts(out, iters=1, postprocess=True)
    generate_model(png, request)
    generate_model(png, request)
    assert len(passes) == 1
    request.post_options = {"weighted_normals": True}
    generate_model(png, request)
    assert len(passes) == 2
    (out / "iterations" / "v1_post.glb").write_bytes(b"corrupted")
    generate_model(png, request)
    assert len(passes) == 3
    request.postprocess = False
    m = generate_model(png, request)
    assert not m["postprocess_stats"]["applied"]
    assert b"mock-post" not in (out / "model.glb").read_bytes()
    assert not (out / "model_raw.glb").exists()
    assert len(provider.calls) == 1
