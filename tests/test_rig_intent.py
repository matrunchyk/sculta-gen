"""Redistributable fixtures for remaining issue #4 intent, clearance and lights."""

import json

import numpy as np

from sculta_gen.rig import apply_rig_to_glb, read_glb, write_glb
from sculta_gen import recovery
from sculta_gen.clearance import classify_wheel_contacts, surface_gap


def _box(size=(1.0, 1.0, 1.0), center=(0.0, 0.0, 0.0)):
    sx, sy, sz = (s / 2 for s in size)
    cx, cy, cz = center
    v = np.array(
        [[cx + x, cy + y, cz + z] for x in (-sx, sx) for y in (-sy, sy) for z in (-sz, sz)],
        dtype="<f4",
    )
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
    return v, t


def write_scene(path, parts, materials=None):
    """Write a GLB of named box parts. Each part is a dict with name, size, translation, material."""
    materials = materials or [{"name": "plain"}]
    blobs = []
    views = []
    accessors = []
    meshes = []
    nodes = []
    offset = 0
    for part in parts:
        v, t = _box(part.get("size", (1, 1, 1)), part.get("center", (0, 0, 0)))
        data = v.tobytes() + t.tobytes()
        blobs.append(data)
        views.append(dict(buffer=0, byteOffset=offset, byteLength=v.nbytes))
        accessors.append(dict(bufferView=len(views) - 1, componentType=5126, count=8, type="VEC3"))
        offset += v.nbytes
        views.append(dict(buffer=0, byteOffset=offset, byteLength=t.nbytes))
        accessors.append(dict(bufferView=len(views) - 1, componentType=5125, count=36, type="SCALAR"))
        offset += t.nbytes
        meshes.append(
            dict(
                primitives=[
                    dict(
                        attributes={"POSITION": len(accessors) - 2},
                        indices=len(accessors) - 1,
                        material=part.get("material", 0),
                    )
                ]
            )
        )
        node = dict(name=part["name"], mesh=len(meshes) - 1)
        if part.get("translation"):
            node["translation"] = list(part["translation"])
        if part.get("children"):
            node["children"] = part["children"]
            if part.get("mesh") is False:
                node.pop("mesh")
        nodes.append(node)
    binary = b"".join(blobs)
    roots = [i for i, p in enumerate(parts) if not p.get("parent")]
    g = dict(
        asset={"version": "2.0"},
        nodes=nodes,
        meshes=meshes,
        scenes=[dict(nodes=roots)],
        materials=materials,
        buffers=[dict(byteLength=len(binary))],
        bufferViews=views,
        accessors=accessors,
    )
    write_glb(str(path), g, [(0x004E4942, binary)])
    return g


def test_ambiguous_bare_name_lists_candidate_paths(tmp_path):
    path = tmp_path / "doors.glb"
    write_scene(
        path,
        [
            {"name": "left", "mesh": False, "children": [1], "size": (0.1, 0.1, 0.1)},
            {"name": "door", "translation": [-1, 0, 0], "parent": True},
            {"name": "right", "mesh": False, "children": [3], "size": (0.1, 0.1, 0.1)},
            {"name": "door", "translation": [1, 0, 0], "parent": True},
        ],
    )
    # Rebuild with an explicit tree: write_scene currently treats every part as a root
    # unless parent is set. Author the hierarchy directly.
    g, rest = read_glb(str(path))
    g["nodes"] = [
        {"name": "left", "children": [1]},
        {"name": "door", "mesh": 0, "translation": [-1, 0, 0]},
        {"name": "right", "children": [3]},
        {"name": "door", "mesh": 1, "translation": [1, 0, 0]},
    ]
    g["scenes"] = [{"nodes": [0, 2]}]
    write_glb(str(path), g, rest)
    report = {}
    result = apply_rig_to_glb(
        str(path),
        {"nodes": {"door": {"motion": {"type": "hinge", "axis": "y"}}}},
        report=report,
    )
    assert result is None
    assert sorted(report["ambiguous"]["door"]) == ["left/door", "right/door"]
    assert any("left/door" in issue[1] and "right/door" in issue[1] for issue in report["issues"])


def test_missing_declaration_lists_candidates_and_does_not_invent_static(tmp_path):
    src = tmp_path / "v1.glb"
    write_scene(
        src,
        [
            {"name": "door_left", "translation": [-0.6, 0, 0], "size": (0.8, 1.6, 0.08)},
            {"name": "headlight", "translation": [0, 0.4, 1], "size": (0.2, 0.1, 0.1)},
        ],
    )
    recovery.response(tmp_path, 1, 0).write_text("no rig here")
    raw, report = recovery.intent(tmp_path, 1, 0, src)
    assert raw is None
    assert report["declaration"] == "missing"
    assert "door_left" in report["undeclared_candidates"]
    assert any("missing declaration" in issue[1] for issue in report["issues"])
    assert not any("static" == issue[1] for issue in report["issues"])


def test_passive_emission_and_exclusions_keep_source_evidence(tmp_path):
    path = tmp_path / "room.glb"
    write_scene(
        path,
        [
            {"name": "shelf", "material": 0},
            {"name": "marker", "material": 1, "translation": [2, 0, 0]},
        ],
        materials=[
            {"name": "wood_shelf", "emissiveFactor": [0.2, 0.1, 0.0]},
            {"name": "light_marker_white", "emissiveFactor": [1, 1, 1]},
        ],
    )
    raw = {
        "inventory": [
            {"role": "trim", "action": "static", "kind": "material", "targets": ["light_marker_white"], "count": 1}
        ],
        "materials": {},
        "nodes": {},
        "source_space": "gltf_y_up",
    }
    report = {"inventory": raw["inventory"]}
    apply_rig_to_glb(str(path), raw, report=report)
    assert report["emission"]["wood_shelf"] == "passive candidate"
    assert report["emission"]["light_marker_white"] == "declared static or excluded"
    assert report["emission_evidence"]["wood_shelf"]["owners"] == ["shelf"]
    assert "light_marker_white" in report["exclusions"]
    g, _ = read_glb(str(path))
    assert "game" not in g["materials"][0].get("extras", {})
    assert "game" not in g["materials"][1].get("extras", {})


def test_fused_door_geometry_is_reported_and_not_split(tmp_path):
    path = tmp_path / "fused.glb"
    write_scene(path, [{"name": "doors", "size": (1.8, 1.6, 0.08)}])
    raw = {
        "space": "gltf_y_up",
        "inventory": [
            {
                "role": "cab doors",
                "action": "hinge",
                "kind": "node",
                "count": 2,
                "targets": ["door_left", "door_right"],
            }
        ],
        "nodes": {
            "door_left": {"motion": {"type": "hinge", "axis": "y", "min": 0, "max": 70}},
            "door_right": {"motion": {"type": "hinge", "axis": "y", "min": -70, "max": 0}},
        },
    }
    report = {"inventory": raw["inventory"]}
    apply_rig_to_glb(str(path), raw, report=report)
    assert report["fused_geometry"] == ["doors"]
    assert any("fused door geometry" in issue[1] for issue in report["issues"])
    g, _ = read_glb(str(path))
    assert [n["name"] for n in g["nodes"]] == ["doors"]


def test_beacon_inventory_group_is_assigned_without_losing_the_switch(tmp_path):
    path = tmp_path / "beacon.glb"
    write_scene(
        path,
        [{"name": "beacon", "material": 0, "size": (0.2, 0.2, 0.2)}],
        materials=[{"name": "beacon_amber", "emissiveFactor": [1, 0.55, 0]}],
    )
    raw = {
        "inventory": [
            {
                "role": "beacon",
                "action": "blink",
                "kind": "material",
                "group": "beacon",
                "count": 1,
                "targets": ["beacon_amber"],
            }
        ],
        "materials": {
            "beacon_amber": {
                "label": "Roof Beacon",
                "tags": ["emissive", "beacon"],
                "light": {"role": "beacon", "mode": "blink", "color": "#ff9500", "intensity": 4},
            }
        },
    }
    report = {"inventory": raw["inventory"]}
    result = apply_rig_to_glb(str(path), raw, str(tmp_path / "rig.json"), report=report)
    assert result["materials"]["beacon_amber"]["light"]["group"] == "beacon"
    assert result["materials"]["beacon_amber"]["light"]["mode"] == "blink"
    assert any(n.get("status") == "assigned from inventory" and n.get("switch") == "working" for n in report["light_groups"])
    assert not any(issue[1] == "unexpected light group" for issue in report["issues"])
    saved = json.loads((tmp_path / "rig.json").read_text())
    assert saved["materials"]["beacon_amber"]["light"]["group"] == "beacon"


def test_intentional_pivot_offset_is_classified(tmp_path):
    path = tmp_path / "monitor.glb"
    write_scene(
        path,
        [{"name": "monitor", "size": (0.8, 0.2, 0.3), "center": (0.25, 0, 0)}],
    )
    report = {}
    apply_rig_to_glb(
        str(path),
        {"space": "gltf_y_up", "nodes": {"monitor": {"motion": {"type": "spin", "axis": "y", "speed": 1}}}},
        report=report,
    )
    assert report["poses"]["monitor"]["offset_reason"] == "intentional pivot offset"
    assert not any("off-axis spin center" in issue[1] for issue in report["issues"])


def test_wheel_contact_and_sweep_are_separated():
    rolling = np.array([[0.0, 0.0, 0.0], [0.0, 0.3, 0.0], [0.0, 0.0, 0.3]])
    touching = np.array([[[0.0, -0.1, -0.1], [0.0, 0.1, -0.1], [0.0, 0.0, 0.1]]])
    far = touching + np.array([0.4, 0.0, 0.0])
    labels = np.array(["arch", "liner"])
    tri = np.concatenate((touching, far))
    labels = np.array(["arch", "liner"])
    check = {
        "margin_m": 0.002,
        "rest": ["arch", "liner"],
        "left": {"degrees": 0, "blockers": ["arch", "liner"]},
        "right": {"degrees": 25, "blockers": []},
    }
    classify_wheel_contacts(check, rolling, tri, labels)
    assert check["rest_contact"] == ["arch"]
    assert check["rest_sweep"] == ["liner"]
    gap = surface_gap(rolling, far, cutoff=0.002)
    assert gap > 0.002


def test_dual_leaf_travel_and_reset(tmp_path):
    path = tmp_path / "cabinet.glb"
    write_scene(
        path,
        [
            {"name": "door_left", "size": (0.7, 1.4, 0.06), "center": (0.35, 0, 0), "translation": [-0.75, 0, 0]},
            {"name": "handle_left", "size": (0.04, 0.12, 0.04), "center": (0.62, 0, 0.05), "translation": [-0.75, 0, 0]},
            {"name": "door_right", "size": (0.7, 1.4, 0.06), "center": (-0.35, 0, 0), "translation": [0.75, 0, 0]},
            {"name": "handle_right", "size": (0.04, 0.12, 0.04), "center": (-0.62, 0, 0.05), "translation": [0.75, 0, 0]},
            {"name": "carcass", "size": (1.6, 1.5, 0.4), "translation": [0, 0, -0.55]},
        ],
    )
    g, rest = read_glb(str(path))
    g["nodes"] = [
        {"name": "door_left", "children": [1], "translation": [-0.75, 0, 0]},
        {"name": "panel_left", "mesh": 0},
        {"name": "door_right", "children": [3], "translation": [0.75, 0, 0]},
        {"name": "panel_right", "mesh": 2},
        {"name": "carcass", "mesh": 4},
    ]
    # Keep handles as children so they travel with each leaf.
    g["nodes"][0]["children"] = [1, 5]
    g["nodes"].append({"name": "handle_left", "mesh": 1})
    g["nodes"][2]["children"] = [3, 6]
    g["nodes"].append({"name": "handle_right", "mesh": 3})
    g["scenes"] = [{"nodes": [0, 2, 4]}]
    write_glb(str(path), g, rest)
    raw = {
        "space": "gltf_y_up",
        "nodes": {
            "door_left": {"motion": {"type": "hinge", "axis": "y", "min": -75, "max": 0}},
            "door_right": {"motion": {"type": "hinge", "axis": "y", "min": 0, "max": 75}},
        },
    }
    report = {}
    result = apply_rig_to_glb(str(path), raw, report=report)
    assert set(result["nodes"]) == {"door_left", "door_right"}
    assert report["travel"]["door_left"]["reset"] is True
    assert report["travel"]["door_right"]["reset"] is True
    assert report["travel"]["pairs"][0]["reset"] is True
    assert report["travel"]["pairs"][0]["contact"] is False
    assert report["travel"]["pairs"][0]["leaves"] == ["door_left", "door_right"]
    assert not any("dual-leaf contact" in issue[1] for issue in report["issues"])


def test_headlight_isolation_does_not_assign_beacon_group(tmp_path):
    path = tmp_path / "lamps.glb"
    write_scene(
        path,
        [
            {"name": "lamp_l", "material": 0, "translation": [-0.4, 0, 0]},
            {"name": "lamp_r", "material": 0, "translation": [0.4, 0, 0]},
            {"name": "beacon", "material": 1, "translation": [0, 1, 0]},
        ],
        materials=[
            {"name": "light_headlight", "emissiveFactor": [1, 0.95, 0.8]},
            {"name": "beacon_amber", "emissiveFactor": [1, 0.55, 0]},
        ],
    )
    raw = {
        "materials": {
            "light_headlight": {"light": {"role": "headlight", "mode": "toggle", "group": "headlights"}},
            "beacon_amber": {"light": {"role": "beacon", "mode": "blink"}},
        }
    }
    result = apply_rig_to_glb(str(path), raw)
    assert result["materials"]["light_headlight"]["light"]["group"] == "headlights"
    assert "group" not in result["materials"]["beacon_amber"]["light"]


def test_detached_spin_origin_still_warns(tmp_path):
    path = tmp_path / "wheel.glb"
    write_scene(path, [{"name": "wheel", "size": (0.2, 0.6, 0.6), "center": (0, 1.4, 0)}])
    report = {}
    apply_rig_to_glb(
        str(path),
        {"space": "gltf_y_up", "nodes": {"wheel": {"motion": {"type": "spin", "axis": "x", "speed": 1}}}},
        report=report,
    )
    assert "offset_reason" not in report["poses"]["wheel"]
    assert any("off-axis spin center" in issue[1] for issue in report["issues"])
