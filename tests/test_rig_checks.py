import numpy as np
import pytest

from sculta_gen.rig import scene_index
from sculta_gen.rig_checks import caster_axes, clock_pair, emitters
from sculta_gen.steering import steering


def test_offset_requires_a_coaxial_hand():
    g = {
        "nodes": [{"name": "hour_hand"}, {"name": "minute_hand"}],
        "scenes": [{"nodes": [0, 1]}],
    }

    def paired():
        return clock_pair(
            g,
            0,
            "hour_hand",
            np.array([0, 0, 1]),
            np.array([-0.02, -0.02, 0]),
            np.array([0.3, 0.1, 0.01]),
        )

    assert paired()
    g["nodes"][1]["translation"] = [0.1, 0, 0]
    assert not paired()


def test_emitter_roles_require_owners_and_respect_exclusions():
    g = {
        "nodes": [
            {"name": v, "mesh": i} for i, v in enumerate(["front_marker", "book", "shelf", "marker", "lamp"])
        ],
        "meshes": [{"primitives": [{"material": i}]} for i in range(5)],
        "materials": [
            {"name": v, "emissiveFactor": [1, 0, 0]}
            for v in [
                "light_marker_red",
                "wood_shelf",
                "light_marker_blue",
                "light_marker_white",
                "custom",
            ]
        ],
    }
    rig = {"nodes": {}, "materials": {}}
    report = {}
    emitters(g, scene_index(g)[0], rig, report, {"light_marker_white"}, True)
    assert list(rig["materials"]) == ["light_marker_red"]
    assert report["emission"]["wood_shelf"] == "passive candidate"
    assert "custom" not in report["emission"]


def test_measure_rim_and_steer_only_front(monkeypatch):
    nodes = [
        {"name": "wheel_" + k, "translation": [x, 0, z]}
        for k, x, z in [("fl", 1, 2), ("fr", -1, 2), ("rl", 1, -2), ("rr", -1, -2)]
    ]
    nodes.append({"name": "steering_wheel"})
    g = {"nodes": nodes}
    paths, idx = scene_index(g)
    specs = {n["name"]: {"motion": {"type": "spin", "axis": "x"}} for n in nodes[:4]}
    targets = {k: idx[k] for k in specs}
    t = np.arange(32) * np.pi / 16

    def geometry(g, b, i):
        if i == 4:
            yield (
                "rim",
                np.stack((np.cos(t), 0.8 * np.sin(t), 0.6 * np.sin(t)), axis=1) + [0.4, 1, 0.25],
            )
        else:
            yield "tire", np.stack((0 * t, np.cos(t), np.sin(t)), axis=1)

    monkeypatch.setattr("sculta_gen.steering.geometry", geometry)
    monkeypatch.setattr(
        "sculta_gen.clearance.wheel_clearance",
        lambda *args: {
            "wheel_fl": {
                "rest": [],
                "left": {"degrees": 9, "blockers": ["arch"]},
                "right": {"degrees": 25, "blockers": []},
            }
        },
    )
    report = {"issues": []}
    steering(g, None, paths, targets, specs, report, {"steering_wheel"})
    assert "steering" not in report
    steering(g, None, paths, targets, specs, report, set())
    assert report["steering"]["clear_sweep_degrees"] == {"left": 9, "right": 25}
    assert "arch" in report["issues"][0][1]
    motion = specs["steering_wheel"]["motion"]
    assert motion["pivot"] == pytest.approx([0.4, 1, 0.25])
    # Positive travel turns right. The top of the tilted rim travels toward
    # vehicle right (-X for this +Z-forward fixture).
    assert motion["axis"] == pytest.approx([0, -0.6, 0.8])
    assert np.cross(motion["axis"], [0, 0.8, 0.6])[0] < 0
    assert [x["target"] for x in motion["steering"]["links"]] == [
        "wheel_fl",
        "wheel_fr",
    ]
    assert all(specs[k]["motion"]["type"] == "spin" for k in targets if k.startswith("wheel"))


def test_caster_has_two_distinct_axes(monkeypatch):
    g = {
        "nodes": [
            {"name": "caster_1", "children": [1]},
            {"name": "wheels", "translation": [0.1, -0.3, 0]},
        ]
    }
    targets = {"caster_1": [0]}
    specs = {"caster_1": {"motion": {"type": "spin", "axis": "y"}}}

    def geometry(*_):
        for z, side in [(-0.2, "inner"), (0.2, "outer")]:
            yield side, np.array([[x, y, z] for x in [-0.1, 0.1] for y in [-0.1, 0.1]])

    monkeypatch.setattr("sculta_gen.rig_checks.geometry", geometry)
    report = {}
    caster_axes(g, None, scene_index(g)[0], targets, specs, report, set())
    assert specs["caster_1"]["motion"]["axis"] == "y"
    assert specs["caster_1/wheels"]["motion"]["axis"] == pytest.approx([0, 0, -1])


def test_wheel_components_only_follow_matching_rigid_frames(monkeypatch):
    from sculta_gen.steering import split_vehicle

    nodes = [
        {"name": "headlights", "translation": [0, 0, 3]},
        {"name": "taillights", "translation": [0, 0, -3]},
        {"name": "steering_wheel"},
    ]
    for i, (x, z) in enumerate([(1, 2), (1, -2), (-1, 2), (-1, -2)]):
        nodes.extend(
            {"name": f"{role}_{i}", "mesh": 0, "translation": [x, 0, z]} for role in ["tire", "rim", "hub"]
        )
    g = {"nodes": nodes}

    def geometry(*_):
        yield "tire", np.array([[x, y, z] for x in [-0.1, 0.1] for y in [-0.4, 0.4] for z in [-0.4, 0.4]])

    monkeypatch.setattr("sculta_gen.steering.geometry", geometry)
    paths, _ = scene_index(g)
    order, groups = split_vehicle(g, None, paths)
    assert set(order[:2]) == {"tire_0", "tire_2"}
    assert set(groups["tire_2"]["members"]) == {"rim_2", "hub_2"}
    nodes[-1]["translation"][0] = 100
    assert split_vehicle(g, None, paths) is None


def test_lenses_do_not_switch_passive_reflectors():
    g = {
        "nodes": [
            {"name": "rear_reflector_l", "mesh": 0},
            {"name": "taillight_l", "mesh": 0},
            {"name": "stop", "mesh": 1},
        ],
        "meshes": [{"primitives": [{"material": i}]} for i in range(2)],
        "materials": [{"name": k, "emissiveFactor": [1, 0, 0]} for k in ("lamp_red", "light_brake")],
    }
    rig = {"nodes": {}, "materials": {"light_brake": {"light": {"mode": "toggle"}}}}
    emitters(g, scene_index(g)[0], rig, {}, set(), True)
    assert list(rig["nodes"]) == ["taillight_l"]
    assert rig["nodes"]["taillight_l"]["light"]["group"] == rig["materials"]["light_brake"]["light"]["group"]
    assert "lamp_red" not in rig["materials"]


def test_sweep_checks_triangle_interiors_both_ways_and_hollow_rim():
    from sculta_gen.clearance import sweep

    axis = np.array([1.0, 0, 0])
    names = np.array(["panel"])
    crossing = np.array([[[0.0, -3, -3], [0, 3, -3], [0, 0, 3]]])
    assert sweep(crossing, names, axis, -0.1, 0.1, 1)["rest"] == ["panel"]
    inner = crossing * 0.05
    assert not sweep(inner, names, axis, -0.1, 0.1, 1, profiles=[(-0.1, 0.1, 1, 0.6)])["rest"]
    panel = np.array([[[0.3, 0, 0.8], [0.3, 0.05, 0.8], [0.3, 0, 0.85]]])
    result = sweep(panel, names, axis, -0.1, 0.1, 1)
    assert not result["rest"]
    assert 0 < result["left"]["degrees"] < 25
    assert result["right"] == {"degrees": 25, "blockers": []}
