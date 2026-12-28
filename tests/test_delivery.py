"""Portable regressions for scene delivery and interactive metadata."""

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from sculta_gen import recovery
from sculta_gen.delivery import measure, options, prepare
from sculta_gen.rig import apply_rig_to_glb, convert_motion, read_glb, write_glb
from sculta_gen.sculta_runner import ScultaRunner


def scene(path, annotated=False, instances=2):
    v = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], dtype="<f4")
    t = np.array(
        [
            [0, 1, 3],
            [0, 3, 2],
            [4, 6, 7],
            [4, 7, 5],
            [0, 4, 5],
            [0, 5, 1],
            [2, 3, 7],
            [2, 7, 6],
            [0, 2, 6],
            [0, 6, 4],
            [1, 5, 7],
            [1, 7, 3],
        ],
        dtype="<u4",
    )
    data = v.tobytes() + t.tobytes()
    mesh = dict(primitives=[dict(attributes={"POSITION": 0}, indices=1, material=0)])
    if annotated:
        mesh["extras"] = dict(sculta_surfaces=[{"k": "plane"}])
    nodes = []
    for i in range(instances):
        nodes.extend(
            [
                dict(name=f"Root {i}", children=[2 * i + 1], translation=[3 * i, 0, 0]),
                dict(name="door", mesh=0, extras=dict(sculta={"pivot": "origin"}, game={"custom": 1})),
            ]
        )
    g = dict(
        asset={"version": "2.0"},
        nodes=nodes,
        meshes=[mesh],
        scenes=[dict(nodes=list(range(0, len(nodes), 2)))],
        materials=[dict(name="paint_primary")],
        buffers=[dict(byteLength=len(data))],
        bufferViews=[
            dict(buffer=0, byteLength=v.nbytes),
            dict(buffer=0, byteOffset=v.nbytes, byteLength=t.nbytes),
        ],
        accessors=[
            dict(bufferView=0, componentType=5126, count=8, type="VEC3"),
            dict(bufferView=1, componentType=5125, count=36, type="SCALAR"),
        ],
    )
    write_glb(str(path), g, [(0x004E4942, data)])
    return g


def test_nested_identity_geometry_and_inventory(tmp_path):
    src, dst = tmp_path / "src.glb", tmp_path / "dst.glb"
    g = scene(src, True)
    opts = options({"cleanup": False})
    prepare(str(src), str(dst), opts)
    motion = {"type": "hinge", "axis": "-z", "max": 70}
    raw = {
        "nodes": {"Root 0/door": {"motion": motion}, "door": {"motion": motion}},
        "materials": {"paint_primary": {"tags": ["paintable"]}, "absent": {"tags": ["paintable"]}},
    }
    report = {"inventory": [dict(kind="node", action="hinge", targets=["Root 0/door"], count=2)]}
    result = apply_rig_to_glb(str(dst), raw, report=report)
    assert list(result["nodes"]) == ["Root 0/door"]
    assert report["bound"]["motions"] == 1 and len(report["issues"]) == 3
    out, b = read_glb(str(dst))
    assert b == read_glb(str(src))[1] and out["meshes"] == g["meshes"]
    assert out["nodes"][3] == g["nodes"][3]
    game = out["nodes"][1]["extras"]["game"]
    assert game["motion"]["min"] == -70 and game["custom"] == 1
    assert game["target"] == "Root 0/door"
    assert out["materials"][0]["extensions"]["KHR_materials_clearcoat"]["clearcoatFactor"] == 0.45


def test_bevel_and_scene_budget(tmp_path):
    src, dst = tmp_path / "src.glb", tmp_path / "dst.glb"
    opts = options({"bevel": True})
    scene(src, instances=1)
    st = prepare(str(src), str(dst), opts)
    assert st["beveled"] == 1 and measure(dst)["triangles"] == 44
    scene(src, annotated=True, instances=1)
    assert prepare(str(src), str(dst), opts)["beveled"] == 0
    g, chunks = read_glb(str(src))
    g["meshes"][0]["extras"] = {
        "sculta_surfaces": [
            {"k": "plane", "n": [0, 0, 1], "o": [0, 0, 1], "x": [1, 0, 0]},
            {"k": "plane", "n": [0, 0, -1], "o": [0, 0, -1], "x": [1, 0, 0]},
            {"k": "plane", "n": [0, 1, 0], "o": [0, 1, 0], "x": [1, 0, 0]},
            {"k": "plane", "n": [0, -1, 0], "o": [0, -1, 0], "x": [1, 0, 0]},
            {"k": "plane", "n": [1, 0, 0], "o": [1, 0, 0], "x": [0, 1, 0]},
            {"k": "plane", "n": [-1, 0, 0], "o": [-1, 0, 0], "x": [0, 1, 0]},
        ]
    }
    g["meshes"][0]["primitives"][0]["extras"] = {"sculta_tri_surfaces": [[2, i] for i in range(1, 7)]}
    write_glb(str(src), g, chunks)
    st = prepare(str(src), str(dst), opts)
    out, _ = read_glb(str(dst))
    assert st["beveled"] == 1 and st["surfaces_remapped"] == 1
    assert measure(dst)["triangles"] == 44
    assert len(out["meshes"][0]["extras"]["sculta_surfaces"]) >= 6
    assert out["meshes"][0]["primitives"][0]["extras"]["sculta_tri_surfaces"]
    scene(src, instances=100)
    st = prepare(str(src), str(dst), opts)
    assert st["skipped"]["scene budget"] == 1 and st["after"]["meshes"] == 1
    assert st["after"]["triangles"] == 1200


@pytest.mark.parametrize("case", ["equal", "worse", "missing", "pivot", "metadata", "timeout", "empty", "good"])
def test_candidate(case, tmp_path, monkeypatch):
    src = tmp_path / "src.glb"
    g = scene(src)
    original = src.read_bytes()

    def convert(cmd, *a, **kw):
        if case == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1)
        if case == "pivot":
            g["nodes"][0]["translation"] = [42, 0, 0]
        if case == "metadata":
            del g["nodes"][1]["extras"]
        if case != "empty":
            binary = bytearray(read_glb(str(src))[1][0][1])
            binary[100:104], binary[104:108] = binary[104:108], binary[100:104]
            write_glb(cmd[-1], g, [(0x004E4942, bytes(binary))])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("sculta_gen.sculta_runner.run_cancellable", convert)
    runner = ScultaRunner(shutil.which("sh"))

    def health(path):
        before = path == str(src)
        return dict(
            watertight=False,
            boundary_edges=2 if before or case == "equal" else 0,
            non_manifold_edges=None if case == "missing" else int(not before and case == "worse"),
        )

    monkeypatch.setattr(runner, "_glb_health", health)
    report = runner.repair_glb(str(src))
    assert report["applied"] == (case == "good"), report
    assert (Path(str(src) + ".direct") if report["applied"] else src).read_bytes() == original


def test_retain_and_explicit_deletion(tmp_path):
    src = tmp_path / "v1.glb"
    scene(src)
    raw = {"nodes": {"Root 1/door": {"motion": {"type": "slide", "axis": [1, 2, 3]}}}}
    recovery.response(tmp_path, 1, 0).write_text("```rig\n" + json.dumps(raw) + "\n```")
    file = recovery.response(tmp_path, 1, 1)
    file.write_text("no metadata")
    assert recovery.intent(tmp_path, 1, 1, src)[0] == raw
    file.write_text("```rig\n{}\n```")
    assert recovery.intent(tmp_path, 1, 1, src)[0] == {}
    recovery.response(tmp_path, 1, 0).write_text(file.read_text())
    file.write_text("no metadata")
    raw_empty, report = recovery.intent(tmp_path, 1, 1, src)
    assert raw_empty == {} and report["prior_intent"] == "explicitly empty"
    assert not report["issues"]
    assert convert_motion({"type": "spin", "axis": [1, 2, 3]}, "sculta_z_up")["axis"] == pytest.approx(
        np.array([1, 3, -2]) / np.sqrt(14), abs=1e-6
    )


def test_inst_tuple(tmp_path):
    from sculta_gen.builder import run_build_py

    text = """from sculta_dsl import *
box("_p",(1,1,1))
inst("copies","_p",[(0,0,0),(2,0,0)],group=("root/door",(1,2,3)))
"""
    run_build_py(text, str(tmp_path))
    result = (tmp_path / "model.sculta").read_text()
    assert 'group="root/door"' in result and 'group("root/door", [], pivot=(1, 2, 3))' in result


def test_recovery_source_and_overwrite(tmp_path):
    src = tmp_path / "source"
    dst = tmp_path / "result"
    folder = src / "iterations"
    folder.mkdir(parents=True)
    (src / "metrics.json").write_text('{"final_iteration":1}')
    with pytest.raises(ValueError, match="source"):
        recovery.recover(src, dst, None)
    for f in (src / "model.sculta", folder / "v1.sculta"):
        f.write_text("body = box(1,1,1)")
    (folder / "v1_eval.json").write_text('{"compiled":true,"repairs":1}')
    raw = {"nodes": {"Root 0/door": {"motion": {"type": "slide", "axis": "x", "min": -1.2, "max": 0}}}}
    recovery.response(folder, 1, 0).write_text("```rig\n" + json.dumps(raw) + "\n```")
    recovery.response(folder, 1, 1).write_text("repair without rig")

    class Runner:
        binary = "/not/installed"

        def compile_script(self, path, out):
            scene(out)
            return True, "", {}

    result = recovery.recover(src, dst, Runner())
    assert result["delivery"]["rig"]["bound"]["motions"] == 1
    assert (dst / "rig.json").exists() and not (src / "rig.json").exists()
    with pytest.raises(FileExistsError):
        recovery.recover(src, dst, Runner())
    again = recovery.recover(src, tmp_path / "other", Runner())
    assert result["delivery"]["final"] == again["delivery"]["final"]
    (src / "model.sculta").write_text("changed")
    with pytest.raises(ValueError, match="mismatched"):
        recovery.recover(src, tmp_path / "new", Runner())


def test_settings_and_native_materials(tmp_path, monkeypatch):
    from sculta_gen import cli, server, postprocess

    args = cli.build_parser().parse_args(["input.png", "--no-cleanup", "--no-studio-render", "--bevel"])
    opts = recovery.cli_options(args)
    assert opts == dict(options(), cleanup=False, studio_render=False, bevel=True)
    (tmp_path / "input.png").touch()
    server._write_request(str(tmp_path), dict(image_filename="input.png", post_options=opts))
    _, job = server._request_to_options(str(tmp_path), server._read_request(str(tmp_path)))
    assert job.post_options == opts
    monkeypatch.setattr(postprocess, "resolve_blender", lambda x: None)
    raw = tmp_path / "scene.glb"
    scene(raw, annotated=True)
    dst = tmp_path / "output.glb"
    st = postprocess.run_blender_post(str(raw), str(dst), post_options=opts)
    assert st["ok"] and not st["rendered"]
    assert read_glb(str(raw))[1] == read_glb(str(dst))[1]
    with pytest.raises(ValueError):
        options({"bevel": "false"})


def test_refinement_matches_independent_targets(tmp_path):
    old, new = tmp_path / "old.glb", tmp_path / "new.glb"
    scene(old)
    g, chunks = read_glb(str(old))
    g["nodes"][0]["translation"] = [42, 0, 0]
    write_glb(str(new), g, chunks)
    raw = {"nodes": {k: {"motion": {"type": "hinge", "axis": "z"}} for k in ("Root 0/door", "Root 1/door")}}
    report = {"issues": []}
    remaining = recovery.compatible(raw, old, new, report)
    assert set(remaining["nodes"]) == {"Root 1/door"}
    assert report["issues"][0][0] == "Root 0/door"


def test_repair_compiler_profile(tmp_path, monkeypatch):
    path = str(tmp_path / "out.glb")
    scene(path)
    runner = ScultaRunner(shutil.which("sh"))
    monkeypatch.setattr(runner, "_eval", lambda a, b, strict: (not strict, "invariant violation", {}))
    monkeypatch.setattr(runner, "repair_glb", lambda p: {"applied": False, "before": {"watertight": False}})
    assert runner.compile_script("x", path)[2]["repair"]["warning"]
    runner.profile = "print"
    assert not runner.compile_script("x", path)[0]


def test_light_paint_pbr(tmp_path):
    raw = tmp_path / "scene.glb"
    scene(raw)
    g, rest = read_glb(str(raw))
    g["materials"] += [
        {"name": "window_glass"},
        {"name": "rubber_tyre"},
        {"name": "chrome", "pbrMetallicRoughness": {"roughnessFactor": 0.02}},
        {"name": "paint_beacon", "emissiveFactor": [1, 0.1, 0]},
    ]
    write_glb(str(raw), g, rest)
    dst = tmp_path / "out.glb"
    prepare(str(raw), str(dst), options())
    m = read_glb(str(dst))[0]["materials"]
    assert m[1]["extensions"]["KHR_materials_transmission"]["transmissionFactor"] == 0.65
    assert m[1]["extensions"]["KHR_materials_ior"]["ior"] == 1.48
    assert m[2]["pbrMetallicRoughness"]["metallicFactor"] == 0
    assert m[3:] == g["materials"][3:]


def test_sampling_cost_and_density_only(tmp_path):
    from sculta_gen.delivery import triangle_cost
    from sculta_gen.pipeline import density_only
    from sculta_gen.assets import sculta_dsl as dsl

    assert "circle_segments" in dsl.__all__
    for radius in (.001, .04, .35, 1):
        n = dsl.circle_segments(radius, .002)
        assert radius * (1 - np.cos(np.pi / n)) <= .002
        assert n == 8 or radius * (1 - np.cos(np.pi / (n - 1))) > .002
    with pytest.raises(ValueError):
        dsl.circle_segments(1, 0)
    a, b = tmp_path / "a.glb", tmp_path / "b.glb"
    scene(a, instances=1)
    scene(b, instances=2)
    assert triangle_cost(b)["triangles"] == 24
    assert triangle_cost(b)["largest"][0]["instances"] == 2
    old, new = "cyl(1,1,segs=8)", "cyl(1,1,segs=16)"
    assert density_only(old, new, a, b, "more detail")
    assert not density_only(old, new, a, b, "згладити контур")
    assert not density_only(old, new, b, a, "")
    assert not density_only(old, new + " | move(1,0,0)", a, b, "")
