"""Run against the installed package on each release platform before publishing."""

import tempfile
from pathlib import Path

from sculta_gen.delivery import measure, options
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
    print("SMOKE_TEST_OK")
