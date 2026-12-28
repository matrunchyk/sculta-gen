"""Run against the installed package on each release platform before publishing."""

import tempfile
from pathlib import Path

from sculta_gen.connectivity import analyze_glb_connectivity
from sculta_gen.delivery import annotate_inspect, measure, options
from sculta_gen.postprocess import run_blender_post
from sculta_gen.rig import apply_rig_to_glb, read_glb
from sculta_gen.sculta_runner import ScultaRunner

with tempfile.TemporaryDirectory() as work:
    src = Path(work) / "scene.sculta"
    src.write_text(
        'body = box(1.0, 0.8, 0.5, z0=0) | mat("paint_primary", color=(0.2,0.5,0.8))\n'
        'cap = cyl(0.22, 0.25, z0=0.5) | group("fixture/lid", pivot=(0,0,0.5))\n'
        "_p = box(0.01,0.01,0.01)\n"
        'copies = inst(_p, at=[(0,0,0.8),(0,0,0.9)], group="fixture/lid")\n'
    )
    raw, post = str(src.with_suffix(".glb")), str(src.with_name("post.glb"))
    ok, err, _ = ScultaRunner().compile_script(str(src), raw)
    assert ok, err
    result = run_blender_post(raw, post, str(src.with_suffix(".png")), samples=4, post_options=options())
    assert result["ok"] and result["rendered"], result
    assert measure(raw)["meshes"] == measure(post)["meshes"] < measure(raw)["instances"]
    rig = apply_rig_to_glb(post, {"nodes": {"fixture/lid": {"motion": {"type": "spin", "axis": "z"}}}})
    assert rig["nodes"]["fixture/lid"]["motion"]["axis"] == "y"
    a, ab = read_glb(raw)
    b, bb = read_glb(post)
    assert ab == bb and a["meshes"] == b["meshes"]
    assert "KHR_materials_clearcoat" in b["extensionsUsed"]
    assert isinstance(result.get("postprocess_elapsed_s"), (int, float))
    assert isinstance(result.get("render_elapsed_s"), (int, float))
    inspected = annotate_inspect(ScultaRunner().inspect_glb(post), post)
    assert inspected["scene_triangles"] == measure(post)["triangles"]
    if inspected.get("faces") is None:
        assert "faces" in inspected

    vehicle = Path(work) / "vehicle.sculta"
    vehicle.write_text(
        'chassis = box(1.8, 0.8, 0.28, z0=0.14) | mat("paint_primary", color=(0.75,0.12,0.1))\n'
        'cabin = box(0.7, 0.72, 0.38) | move(-0.15, 0, 0.61) | mat("paint_primary")\n'
        'bumper = box(1.7, 0.14, 0.16) | move(0, -0.47, 0.22) | mat("paint_primary")\n'
        'windshield = box(0.62, 0.04, 0.28) | move(0.18, 0, 0.62) | mat("window_glass", color=(0.6,0.8,0.9), alpha=0.35)\n'
        'trim = box(1.6, 0.03, 0.04) | move(0, 0.41, 0.4) | mat("chrome", color=(0.8,0.82,0.85), metallic=1)\n'
        'wheel = cyl(0.16, 0.1) | mat("rubber_tyre", color=(0.08,0.08,0.08))\n'
        'wheel_fl = wheel | move(0.55, 0.48, 0.16)\n'
        'wheel_fr = wheel | move(0.55, -0.48, 0.16)\n'
        'wheel_rl = wheel | move(-0.55, 0.48, 0.16)\n'
        'wheel_rr = wheel | move(-0.55, -0.48, 0.16)\n'
    )
    vraw = str(vehicle.with_suffix(".glb"))
    ok, err, _ = ScultaRunner().compile_script(str(vehicle), vraw)
    assert ok, err
    before = measure(vraw)
    default_glb, bevel_glb = str(vehicle.with_name("default.glb")), str(vehicle.with_name("bevel.glb"))
    default = run_blender_post(
        vraw, default_glb, str(vehicle.with_name("default.png")), samples=4, post_options=options()
    )
    bevel = run_blender_post(
        vraw,
        bevel_glb,
        str(vehicle.with_name("bevel.png")),
        samples=4,
        post_options=options({"bevel": True}),
    )
    assert default["ok"] and default["rendered"], default
    assert bevel["ok"] and bevel["rendered"], bevel
    assert measure(default_glb)["triangles"] == before["triangles"]
    assert measure(default_glb)["meshes"] == before["meshes"]
    assert bevel.get("beveled", 0) >= 1, bevel
    assert measure(bevel_glb)["triangles"] > before["triangles"]
    raw_conn = analyze_glb_connectivity(vraw)
    final_conn = analyze_glb_connectivity(default_glb)
    assert final_conn["floating_count"] <= raw_conn["floating_count"]
    print("SMOKE_TEST_OK")
