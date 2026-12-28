"""Acceptance checks for lightweight delivery, counts, fallbacks, and the vehicle fixture."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from sculta_gen.connectivity import analyze_glb_connectivity
from sculta_gen.delivery import annotate_inspect, measure, options, prepare
from sculta_gen.postprocess import resolve_blender, run_blender_post
from delivery_fixtures import vehicle

BLENDER = resolve_blender(None)
needs_blender = pytest.mark.skipif(not BLENDER, reason="blender binary not available")


def test_annotate_inspect_keeps_missing_counts_unavailable(tmp_path):
    src = tmp_path / "vehicle.glb"
    vehicle(src)
    filled = annotate_inspect({"faces": None, "tris": None}, str(src))
    measured = measure(src)
    assert filled["faces"] is None and filled["tris"] is None
    assert filled["scene_triangles"] == measured["triangles"]
    assert filled["stored_triangles"] == measured["stored_triangles"]
    assert filled["scene_triangles"] != filled["stored_triangles"]
    zero = annotate_inspect({"faces": 0, "tris": 0}, str(src))
    assert zero["faces"] == 0 and zero["tris"] == 0


def test_vehicle_default_preserves_geometry_and_sharing(tmp_path):
    src, dst = tmp_path / "vehicle.glb", tmp_path / "default.glb"
    vehicle(src)
    before = measure(src)
    stats = prepare(str(src), str(dst), options())
    after = measure(dst)
    assert stats["triangles_before"] == before["triangles"]
    assert stats["triangles_after"] == after["triangles"] == before["triangles"]
    assert after["meshes"] == before["meshes"]
    assert after["instances"] == before["instances"]
    assert stats["beveled"] == 0
    raw_conn = analyze_glb_connectivity(str(src))
    out_conn = analyze_glb_connectivity(str(dst))
    assert out_conn["connected_components"] <= raw_conn["connected_components"]
    assert out_conn["floating_count"] <= raw_conn["floating_count"]


def test_vehicle_opt_in_bevel_hits_eligible_boxes_only(tmp_path):
    src, dst = tmp_path / "vehicle.glb", tmp_path / "bevel.glb"
    vehicle(src)
    before = measure(src)
    stats = prepare(str(src), str(dst), options({"bevel": True}))
    after = measure(dst)
    assert stats["beveled"] >= 3
    assert after["triangles"] == before["triangles"] + 32 * stats["beveled"]
    skipped = stats["skipped"]
    assert skipped["transparent"] >= 1
    assert skipped["scene budget"] + skipped["not a large flat box"] >= 1
    assert after["meshes"] == before["meshes"]
    assert after["instances"] == before["instances"]


def test_compiled_sculta_box_bevel_remaps_surfaces(tmp_path):
    import os
    import shutil

    from sculta_gen.rig import read_glb
    from sculta_gen.sculta_runner import ScultaRunner

    binary = os.environ.get("SCULTA_BIN") or shutil.which("sculta")
    if not binary:
        pytest.skip("sculta binary not available")
    src = tmp_path / "box.sculta"
    src.write_text('body = box(1.0, 0.8, 0.5, z0=0) | mat("paint_primary")\n')
    raw, dst = tmp_path / "box.glb", tmp_path / "bevel.glb"
    ok, err, _ = ScultaRunner(binary).compile_script(str(src), str(raw))
    assert ok, err
    stats = prepare(str(raw), str(dst), options({"bevel": True}))
    out, _ = read_glb(str(dst))
    assert stats["beveled"] == 1 and stats["surfaces_remapped"] == 1
    assert measure(dst)["triangles"] == 44
    assert out["meshes"][0]["extras"]["sculta_surfaces"]
    assert out["meshes"][0]["primitives"][0]["extras"]["sculta_tri_surfaces"]


def test_cylinder_is_not_bevel_eligible(tmp_path):
    from delivery_fixtures import Scene, cylinder_mesh

    src, dst = tmp_path / "cyl.glb", tmp_path / "out.glb"
    scene = Scene()
    mat = scene.material("paint_primary")
    mesh = scene.mesh(*cylinder_mesh(0.2, 0.4, 16), mat)
    scene.node("wheel", mesh)
    scene.write(src)
    stats = prepare(str(src), str(dst), options({"bevel": True}))
    assert stats["beveled"] == 0
    assert stats["skipped"]["not a large flat box"] == 1
    assert measure(src)["triangles"] == measure(dst)["triangles"]


def test_native_fallback_records_timing_without_blender(tmp_path, monkeypatch):
    from sculta_gen import postprocess

    monkeypatch.setattr(postprocess, "resolve_blender", lambda x: None)
    src, dst = tmp_path / "vehicle.glb", tmp_path / "out.glb"
    vehicle(src)
    started = time.perf_counter()
    stats = run_blender_post(
        str(src),
        str(dst),
        post_options=options({"studio_render": False}),
    )
    elapsed = time.perf_counter() - started
    assert stats["ok"] and dst.exists()
    assert stats["render_disabled"] is True
    assert isinstance(stats["postprocess_elapsed_s"], float)
    assert stats["postprocess_elapsed_s"] <= elapsed + 0.05
    assert stats["triangles_before"] == stats["triangles_after"]
    assert measure(src)["triangles"] == measure(dst)["triangles"]


def test_invalid_candidate_does_not_mark_pass_applied(tmp_path, monkeypatch):
    from sculta_gen import postprocess

    src, dst = tmp_path / "vehicle.glb", tmp_path / "out.glb"
    vehicle(src)

    def boom(*_a, **_k):
        raise ValueError("bad mesh")

    monkeypatch.setattr(postprocess, "resolve_blender", lambda x: None)
    monkeypatch.setattr("sculta_gen.delivery.prepare", boom)
    stats = run_blender_post(str(src), str(dst), post_options=options({"studio_render": False}))
    assert stats["ok"] is False
    assert "Invalid delivery candidate" in stats["error"]
    assert not dst.exists()


@needs_blender
def test_blender_timing_separates_process_and_cycles(tmp_path):
    src = tmp_path / "vehicle.glb"
    vehicle(src)
    results = {}
    for name, opts in (
        ("raw", None),
        ("default", options({"studio_render": True})),
        ("bevel", options({"studio_render": True, "bevel": True})),
    ):
        if name == "raw":
            results[name] = dict(measure=measure(src), elapsed=0.0)
            continue
        dst = tmp_path / f"{name}.glb"
        sheet = tmp_path / f"{name}.png"
        stats = run_blender_post(str(src), str(dst), str(sheet), blender_bin=BLENDER, samples=4, post_options=opts)
        assert stats["ok"] and stats["rendered"], stats
        assert isinstance(stats["postprocess_elapsed_s"], (int, float))
        assert isinstance(stats["render_elapsed_s"], (int, float))
        results[name] = dict(measure=measure(dst), stats=stats, sheet=sheet)
        assert sheet.exists() and sheet.stat().st_size > 0
    assert results["default"]["measure"]["triangles"] == results["raw"]["measure"]["triangles"]
    assert results["bevel"]["measure"]["triangles"] > results["raw"]["measure"]["triangles"]
    report = tmp_path / "timing.json"
    report.write_text(json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "sheet"} for k, v in results.items()}, default=str))
    assert report.exists()


def test_dashboard_distinguishes_faces_triangles_and_unavailable():
    html = Path(__file__).resolve().parents[1] / "sculta_gen" / "assets" / "dashboard.html"
    text = html.read_text(encoding="utf-8")
    for needle in (
        "scene triangles",
        "Inspect triangles",
        "Stored triangles",
        "Connectivity unavailable",
        "fmtCount",
        "final_connectivity",
        "Scene triangles",
    ):
        assert needle in text
    assert 'fmtCount(g && g.faces) + " faces"' in text
    assert "counts unavailable" in text
