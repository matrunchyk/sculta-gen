"""SCULTA_GEN_BLENDER_RENDER toggle and SCULTA_MAX_FACES passthrough to sculta subprocesses."""
from __future__ import annotations

import io
import os
import stat

import pytest
from PIL import Image

from sculta_gen import pipeline, postprocess
from sculta_gen.pipeline import GenOptions, generate_model
from sculta_gen.rig import write_glb
from sculta_gen.sculta_runner import ScultaRunner, export_model, sculta_subprocess_env

F = chr(96) * 3
PY_OK = F + "python\nfrom sculta_dsl import *\nbox('Body', (1, 1, 1))\n" + F


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _fake_blender(tmp_path):
    p = tmp_path / "fake_blender"
    p.write_text(r'''#!/usr/bin/env python3
import json, os, shutil, sys
if "--version" in sys.argv:
    print("Blender 4.2.23 LTS (fake)"); sys.exit(0)
a = sys.argv[sys.argv.index("--") + 1:]
open(os.path.join(os.path.dirname(__file__), "blender_argv.txt"), "w").write("\n".join(a))
shutil.copyfile(a[0], a[1])
stats = {"blender_version": "4.2.23 LTS", "meshes": 1, "beveled": 1, "triangles_before": 6, "triangles_after": 6,
         "postprocess_elapsed_s": 0.1, "render_elapsed_s": None, "glass": [], "paint": [],
         "metal": [], "rubber": [], "emissive": [], "ok": True}
if len(a) > 2 and not a[2].startswith("--"):
    td = a[a.index("--tiles-dir") + 1]
    os.makedirs(td, exist_ok=True)
    stats["tiles"] = []
    for i in range(4):
        tp = os.path.join(td, f"tile{i}.png")
        open(tp, "wb").write(open(os.path.join(os.path.dirname(__file__), "tile.png"), "rb").read())
        stats["tiles"].append({"label": f"view {i}", "path": tp})
    stats["render_elapsed_s"] = 0.2
sp = a[a.index("--json-stats") + 1]
json.dump(stats, open(sp, "w"))
''')
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    Image.new("RGB", (32, 32), (200, 200, 200)).save(tmp_path / "tile.png")
    return str(p)


class FakeRunner:
    binary = "/fake/sculta"

    def compile_script(self, path, glb):
        write_glb(glb, {"asset": {"version": "2.0"}, "nodes": []}, [])
        return True, "", {}

    def render_hero(self, s, i, out):
        Image.new("RGB", (16, 16), (10, 20, 30)).save(out)
        return True

    def render_sheet(self, s, i, out):
        Image.new("RGB", (32, 32), (40, 50, 60)).save(out)
        return True

    def inspect_glb(self, g, s=None):
        return {"faces": 6, "parts": 1, "instances": 1, "watertight": True, "glb_bytes": 8}


class Provider:
    name = "openai"

    def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
        return PY_OK, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def _install(monkeypatch, provider):
    monkeypatch.setattr(pipeline, "get_provider", lambda name, **kw: provider)
    monkeypatch.setattr(pipeline, "ScultaRunner", lambda b=None: FakeRunner())
    monkeypatch.setattr(pipeline, "analyze_glb_connectivity", lambda g: {
        "status": "ok", "connected_components": 1, "floating_count": 0, "floating_parts": []})
    monkeypatch.setattr(pipeline, "run_lint", lambda p, runner=None, profile=None: {
        "available": True, "status": "clean", "clean": True, "issues": [], "counts": {}})


def test_blender_render_default_on_and_accepted_values(monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_BLENDER_RENDER", raising=False)
    assert postprocess.blender_render_enabled() is True
    for v in ("true", "1", "yes", "on", "TRUE", "Off"):
        monkeypatch.setenv("SCULTA_GEN_BLENDER_RENDER", v)
        assert postprocess.blender_render_enabled() is (v.lower() != "off")
    for v in ("false", "0", "no", "off"):
        monkeypatch.setenv("SCULTA_GEN_BLENDER_RENDER", v)
        assert postprocess.blender_render_enabled() is False
    monkeypatch.setenv("SCULTA_GEN_BLENDER_RENDER", "maybe")
    with pytest.raises(ValueError, match="SCULTA_GEN_BLENDER_RENDER"):
        postprocess.blender_render_enabled()
    monkeypatch.setenv("SCULTA_BLENDER_RENDER", "false")
    monkeypatch.delenv("SCULTA_GEN_BLENDER_RENDER", raising=False)
    assert postprocess.blender_render_enabled() is True


def test_run_blender_post_skips_render_when_disabled(tmp_path, monkeypatch):
    fb = _fake_blender(tmp_path)
    src = tmp_path / "raw.glb"
    write_glb(str(src), {"asset": {"version": "2.0"}, "nodes": []}, [])
    out = tmp_path / "post.glb"
    sheet = tmp_path / "sheet.png"
    monkeypatch.setenv("SCULTA_GEN_BLENDER_RENDER", "false")
    st = postprocess.run_blender_post(str(src), str(out), str(sheet), blender_bin=fb)
    assert st["ok"] is True
    assert st["rendered"] is False
    assert st["render_disabled"] is True
    assert out.exists()
    assert not sheet.exists()
    argv = (tmp_path / "blender_argv.txt").read_text().splitlines()
    assert str(sheet) not in argv
    assert "--tiles-dir" not in argv


def test_pipeline_keeps_sculta_sheet_when_studio_render_disabled(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    out = tmp_path / "o"
    fb = _fake_blender(tmp_path)
    monkeypatch.setenv("SCULTA_GEN_BLENDER_BIN", fb)
    monkeypatch.setenv("SCULTA_GEN_BLENDER_RENDER", "0")
    _install(monkeypatch, Provider())
    logs = []
    m = generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(out), iters=1,
                                            builder_mode="python", postprocess=True), log=logs.append)
    assert m["status"] == "completed"
    assert m["final_iteration"] == 1
    st = m["postprocess_stats"]
    assert st["applied"] is True
    assert st["final_render"] == "sculta"
    assert st["studio_render_disabled"] is True
    assert m["iterations"][0]["postprocess"]["applied"] is True
    assert m["iterations"][0]["postprocess"]["studio_render"] is False
    assert m["iterations"][0]["postprocess"]["studio_render_disabled"] is True
    assert (out / "model_raw.glb").exists()
    assert (out / "iterations" / "v1_post.glb").exists()
    assert Image.open(out / "preview_sheet.png").size == (32, 32)
    assert any("Cycles studio render disabled" in line for line in logs)
    assert not any("Cycles studio render failed" in line for line in logs)
    # Native processing no longer starts a render subprocess when preview is disabled.
    assert not (tmp_path / "blender_argv.txt").exists()


def test_invalid_blender_render_env_fails_generation(tmp_path, monkeypatch):
    png = tmp_path / "in.png"
    png.write_bytes(_png())
    monkeypatch.setenv("SCULTA_GEN_BLENDER_RENDER", "sometimes")
    with pytest.raises(pipeline.GenerationError, match="SCULTA_GEN_BLENDER_RENDER"):
        generate_model(str(png), GenOptions(provider="openai", model="m", out_dir=str(tmp_path / "o"),
                                            iters=1, builder_mode="python", postprocess=False))


def _fake_sculta(tmp_path):
    p = tmp_path / "fake_sculta"
    log = tmp_path / "sculta_env.log"
    p.write_text(f'''#!/usr/bin/env python3
import json, os, sys
log = {str(log)!r}
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
with open(log, "a") as f:
    f.write(cmd + " MAX_FACES=" + os.environ.get("SCULTA_MAX_FACES", "") + "\\n")
if "--version" in sys.argv:
    print("sculta 0.6.0"); sys.exit(0)
if cmd == "inspect":
    print(json.dumps({{"ok": True, "invariants": {{"faces": 6, "verts": 4, "watertight": True,
        "boundary_edges": 0, "non_manifold_edges": 0}}, "parts": [{{"name": "Body"}}]}}))
    sys.exit(0)
if cmd == "convert":
    out = sys.argv[sys.argv.index("-o") + 1]
    open(out, "wb").write(b"glTF-repaired")
    sys.exit(0)
if cmd == "eval":
    out = sys.argv[sys.argv.index("--out") + 1]
    open(out, "wb").write(b"exported")
    print(json.dumps({{"ok": True}}))
    sys.exit(0)
sys.exit(1)
''')
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p), str(log)


def test_sculta_max_faces_reaches_repair_inspect_and_export(tmp_path, monkeypatch):
    binary, log = _fake_sculta(tmp_path)
    monkeypatch.setenv("SCULTA_MAX_FACES", "123456")
    assert sculta_subprocess_env()["SCULTA_MAX_FACES"] == "123456"
    glb = tmp_path / "model.glb"
    glb.write_bytes(b"glTF-raw")
    runner = ScultaRunner(binary)
    runner.repair_glb(str(glb))
    runner.inspect_glb(str(glb))
    script = tmp_path / "model.sculta"
    script.write_text("a = box(1,1,1)\n")
    ok, err = export_model(str(script), str(tmp_path / "out.stl"), "stl", binary=binary)
    assert ok, err
    text = open(log).read()
    for cmd in ("convert", "inspect", "eval"):
        assert f"{cmd} MAX_FACES=123456" in text, text
