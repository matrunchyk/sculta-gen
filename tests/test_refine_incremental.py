"""Incremental refine prompts, repair fallback context, and configurable build budgets."""
from __future__ import annotations

import io

import pytest
from PIL import Image

from sculta_gen import pipeline
from sculta_gen.builder import (
    configured_build_timeout_s,
    configured_max_sculta_bytes,
    configured_max_sculta_mb,
    run_build_py,
    sandbox_fsize_limit,
)
from sculta_gen.pipeline import (
    GenOptions,
    budget_prompt_section,
    generate_model,
    prompt_refine,
    prompt_repair,
)

F = chr(96) * 3
PY_OK = F + "python\nfrom sculta_dsl import *\nbox('Body', (1, 1, 1))\n" + F
PY_OK2 = F + "python\nfrom sculta_dsl import *\nbox('Body', (1.1, 1, 1))\n" + F
PY_OK3 = F + "python\nfrom sculta_dsl import *\nbox('Body', (1.2, 1, 1))\n" + F
PY_BAD = F + "python\nfrom sculta_dsl import *\nraise RuntimeError('broken refine')\n" + F


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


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


class SeqProvider:
    name = "openai"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
        self.calls.append(messages[0]["content"][0]["text"])
        text = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        return text, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def _install(monkeypatch, provider):
    monkeypatch.setattr(pipeline, "get_provider", lambda name, **kw: provider)
    monkeypatch.setattr(pipeline, "ScultaRunner", lambda b=None: FakeRunner())
    monkeypatch.setattr(pipeline, "analyze_glb_connectivity", lambda g: {
        "status": "ok", "connected_components": 1, "floating_count": 0, "floating_parts": []})
    monkeypatch.setattr(pipeline, "run_lint", lambda p, runner=None, profile=None: {
        "available": True, "status": "clean", "clean": True, "issues": [], "counts": {}})
    monkeypatch.setattr(pipeline, "resolve_blender", lambda b=None: None)


def test_budget_section_uses_configured_values_and_current_usage(monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_BUILD_TIMEOUT_S", "22")
    monkeypatch.setenv("SCULTA_GEN_MAX_SCULTA_MB", "8")
    text = budget_prompt_section(configured_build_timeout_s(), configured_max_sculta_bytes(), 1024)
    assert "22 seconds" in text
    assert str(8 * 1024 * 1024) in text
    assert "8 MB" in text
    assert "512" in text
    assert "4096" in text
    assert "200000" in text
    assert "thickness `t`" in text
    assert "Current successful model uses 1024 bytes" in text


def test_prompt_refine_is_incremental_and_includes_reference_and_budgets():
    src = "from sculta_dsl import *\nbox('Seated_trunk', (1, 1, 1))\n"
    out = prompt_refine(src, 2, "auto", "", "python", cheat="LIMITS_FROM_CHEAT 512",
                        build_timeout=15, max_sculta_bytes=4 * 1024 * 1024,
                        current_sculta_bytes=2396760)
    assert "Build on the previous successful script" in out
    assert "Keep existing part names" in out
    assert "10x detailed" in out
    assert "explicitly asks for a redesign" in out
    assert "SCULTA LANGUAGE REFERENCE START" in out
    assert "LIMITS_FROM_CHEAT 512" in out
    assert "build.py sandbox timeout: 15 seconds" in out
    assert "4194304 bytes" in out
    assert "Current successful model uses 2396760 bytes" in out
    assert "Seated_trunk" in out
    assert "complete improved" in out


def test_prompt_repair_keeps_refine_comment_and_last_successful_script():
    failed = "from sculta_dsl import *\nraise RuntimeError('nope')\n"
    last = "from sculta_dsl import *\nbox('Seated_trunk', (1, 1, 1))\n"
    block = "\n## User Refinement Request\n\n- make this cat 10x detailed\n"
    out = prompt_repair(failed, "RuntimeError: nope", "cheat-limits", mode="python",
                        last_successful_src=last, refinement_block=block,
                        build_timeout=15, max_sculta_bytes=4 * 1024 * 1024,
                        current_sculta_bytes=1000)
    assert "make this cat 10x detailed" in out
    assert "Last successful script" in out
    assert "Seated_trunk" in out
    assert "fall back to this" in out
    assert "Generation budgets" in out
    assert "SCULTA LANGUAGE REFERENCE START" in out
    assert "cheat-limits" in out


def test_env_budget_defaults_and_validation(monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_MAX_SCULTA_MB", raising=False)
    monkeypatch.delenv("SCULTA_GEN_BUILD_TIMEOUT_S", raising=False)
    assert configured_max_sculta_mb() == 4.0
    assert configured_max_sculta_bytes() == 4 * 1024 * 1024
    assert configured_build_timeout_s() == 15.0
    monkeypatch.setenv("SCULTA_GEN_MAX_SCULTA_MB", "6.5")
    assert configured_max_sculta_mb() == 6.5
    assert configured_max_sculta_bytes() == int(6.5 * 1024 * 1024)
    monkeypatch.setenv("SCULTA_GEN_BUILD_TIMEOUT_S", "30")
    assert configured_build_timeout_s() == 30.0
    for bad in ("0", "-1", "nope", "inf"):
        monkeypatch.setenv("SCULTA_GEN_MAX_SCULTA_MB", bad)
        with pytest.raises(ValueError, match="SCULTA_GEN_MAX_SCULTA_MB"):
            configured_max_sculta_mb()
        monkeypatch.setenv("SCULTA_GEN_BUILD_TIMEOUT_S", bad)
        with pytest.raises(ValueError, match="SCULTA_GEN_BUILD_TIMEOUT_S"):
            configured_build_timeout_s()
        monkeypatch.setenv("SCULTA_GEN_MAX_SCULTA_MB", "4")
        monkeypatch.setenv("SCULTA_GEN_BUILD_TIMEOUT_S", "15")


def test_sandbox_fsize_limit_scales_with_cap():
    floor = 16 * 1024 * 1024
    assert sandbox_fsize_limit(4 * 1024 * 1024) == floor
    assert sandbox_fsize_limit(8 * 1024 * 1024) == floor
    assert sandbox_fsize_limit(32 * 1024 * 1024) == 64 * 1024 * 1024
    assert sandbox_fsize_limit(100) == floor


def test_run_build_py_honors_configured_size_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_MAX_SCULTA_MB", "0.001")  # 1048 bytes
    r = run_build_py("print('x = box(1,1,1)\\n' * 200)\n", str(tmp_path / "cap"))
    assert not r.ok
    assert "limit" in r.error
    assert str(configured_max_sculta_bytes()) in r.error


def test_generate_model_rejects_invalid_budget_env(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    monkeypatch.setenv("SCULTA_GEN_MAX_SCULTA_MB", "0")
    with pytest.raises(pipeline.GenerationError, match="SCULTA_GEN_MAX_SCULTA_MB"):
        generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(tmp_path / "o"),
                                            iters=1, builder_mode="python", postprocess=False))


def test_refine_and_repair_prompts_in_pipeline(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    out = tmp_path / "o"
    p1 = SeqProvider([PY_OK])
    _install(monkeypatch, p1)
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=1,
                                            builder_mode="python", postprocess=False))
    assert m["status"] == "completed" and m["final_iteration"] == 1

    p2 = SeqProvider([PY_BAD, PY_OK2])
    _install(monkeypatch, p2)
    refs = [{"from_iteration": 1, "to_iteration": 2, "comment": "make this cat 10x detailed",
             "created_at": 1.0}]
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=2,
                                            builder_mode="python", postprocess=False, refinements=refs))
    assert m["status"] == "completed"
    assert m["final_iteration"] == 2
    assert len(p2.calls) == 2
    refine_prompt, repair_prompt = p2.calls
    assert "triangle_cost" in refine_prompt
    assert "circle_segments" in refine_prompt
    assert "Increasing segment counts alone" in refine_prompt
    assert "make this cat 10x detailed" in refine_prompt
    assert "Build on the previous successful script" in refine_prompt
    assert "Generation budgets" in refine_prompt
    assert "Current successful model uses" in refine_prompt
    assert "SCULTA LANGUAGE REFERENCE START" in refine_prompt
    assert "make this cat 10x detailed" in repair_prompt
    assert "Last successful script" in repair_prompt
    assert "box('Body'" in repair_prompt
    assert "Generation budgets" in repair_prompt
    assert m["iteration"] if "iteration" in m else True
    assert "final_iteration" in m


def test_prompt_repair_labels_last_success_in_its_own_builder_mode():
    failed = "body = box(1,1,1)\n"
    last = "from sculta_dsl import *\nbox('Seated_trunk', (1, 1, 1))\n"
    out = prompt_repair(failed, "parse error", "cheat", mode="sculta",
                        last_successful_src=last, last_successful_mode="python")
    assert "```python\nfrom sculta_dsl import *" in out
    assert "```sculta\nfrom sculta_dsl import *" not in out
    unlabeled = prompt_repair(failed, "parse error", "cheat", mode="sculta",
                              last_successful_src=last, last_successful_mode=None)
    assert last.strip() in unlabeled
    assert "```python\nfrom sculta_dsl import *" not in unlabeled
    assert "```sculta\nfrom sculta_dsl import *" not in unlabeled


def test_failed_iteration_uses_last_successful_sculta_size(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    out = tmp_path / "o"
    p1 = SeqProvider([PY_OK, PY_BAD])
    _install(monkeypatch, p1)
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=2,
                                            builder_mode="python", postprocess=False, max_repairs=0))
    assert m["status"] == "completed"
    assert m["final_iteration"] == 1
    v1_bytes = (out / "iterations" / "v1.sculta").stat().st_size
    # A failed iteration may still leave a partial/failed v2.sculta; the next refine must ignore it.
    (out / "iterations" / "v2.sculta").write_text("failed = box(9,9,9)\n" + ("#" * 5000))

    p2 = SeqProvider([PY_OK2, PY_OK3])
    _install(monkeypatch, p2)
    refs = [{"from_iteration": 2, "to_iteration": 3, "comment": "make this cat 10x detailed",
             "created_at": 1.0}]
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=3,
                                            builder_mode="python", postprocess=False, refinements=refs))
    assert m["final_iteration"] == 3
    assert p2.calls, "expected a refine call after the failed iteration"
    # Iteration 2 is retried first; last successful model is still v1, not the leftover v2.sculta.
    assert f"Current successful model uses {v1_bytes} bytes" in p2.calls[0]
    assert "failed = box(9,9,9)" not in p2.calls[0]


def test_unchanged_refine_does_not_advance_final_iteration(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    out = tmp_path / "o"
    p1 = SeqProvider([PY_OK])
    _install(monkeypatch, p1)
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=1,
                                            builder_mode="python", postprocess=False))
    assert m["final_iteration"] == 1

    p2 = SeqProvider([PY_OK])  # identical script and generated .sculta
    _install(monkeypatch, p2)
    refs = [{"from_iteration": 1, "to_iteration": 2, "comment": "make this cat 10x detailed",
             "created_at": 1.0}]
    logs = []
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=2,
                                            builder_mode="python", postprocess=False, refinements=refs,
                                            max_repairs=2),
                       log=logs.append)
    assert m["status"] == "completed"
    assert m["final_iteration"] == 1
    assert len(p2.calls) == 3  # initial + 2 repairs, all unchanged
    assert any("identical to the last successful model" in c for c in p2.calls[1:])
    assert any("rejected unchanged result" in line for line in logs)


def test_legacy_budget_env_names_are_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("SCULTA_MAX_SCULTA_MB", "32")
    monkeypatch.setenv("SCULTA_BUILD_TIMEOUT_S", "90")
    monkeypatch.delenv("SCULTA_GEN_MAX_SCULTA_MB", raising=False)
    monkeypatch.delenv("SCULTA_GEN_BUILD_TIMEOUT_S", raising=False)
    assert configured_max_sculta_mb() == 4.0
    assert configured_build_timeout_s() == 15.0
