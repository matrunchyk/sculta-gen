"""Rig a verified, paired front axle without changing the GLB hierarchy."""

import numpy as np

from .connectivity import _accessor, _node_matrix, _transform


def geometry(g, binary, root):
    """Descendant positions in the target frame, including instanced meshes."""
    stack = [(root, np.eye(4))]
    while stack:
        i, transform = stack.pop()
        n = g["nodes"][i]
        stack.extend((j, transform @ _node_matrix(g["nodes"][j])) for j in n.get("children", []))
        if "mesh" in n:
            for p in g["meshes"][n["mesh"]]["primitives"]:
                yield (
                    n.get("name", ""),
                    _transform(_accessor(g, binary, p["attributes"]["POSITION"]), transform),
                )


def steering(g, binary, paths, targets, specs, report, protected):
    from .rig import _axis_vector

    by_id = {ids[0]: k for k, ids in targets.items() if len(ids) == 1}
    names = {}
    for i in paths:
        names.setdefault(g["nodes"][i].get("name", "").lower(), []).append(i)
    wheel_sets = [
        ("wheel_fl", "wheel_fr", "wheel_rl", "wheel_rr"),
        (
            "wheel_front_left",
            "wheel_front_right",
            "wheel_rear_left",
            "wheel_rear_right",
        ),
        (
            "wheel_front_driver",
            "wheel_front_passenger",
            "wheel_rear_driver",
            "wheel_rear_passenger",
        ),
    ]
    if report.get("split_axles"):
        wheel_sets.append(report["split_axles"])
    sets = [row for row in wheel_sets if all(len(names.get(k, [])) == 1 for k in row)]
    if len(sets) != 1:
        return
    ids = [names[k][0] for k in sets[0]]
    if any(i not in by_id or specs[by_id[i]].get("motion", {}).get("type") != "spin" for i in ids):
        return
    # A single common vehicle frame, never nested caster or knuckle controls.
    if len({paths[i].rpartition("/")[0] for i in ids}) != 1:
        return
    drivers = next(
        (names[k] for k in ("steering_wheel", "steering_wheel_rim", "steering") if k in names),
        [],
    )
    if any(len(targets[by_id[i]]) != 1 or by_id[i] in protected or paths[i] in protected for i in ids):
        return
    if len(drivers) != 1:
        return
    driver = drivers[0]
    parent = {c: i for i in paths for c in g["nodes"][i].get("children", [])}
    if paths[driver] in protected or paths[driver].split("/")[-1] in protected:
        return
    if driver in parent and parent[driver] in names.get("steering", []):
        driver = parent[driver]
    key = by_id.get(driver, paths[driver])
    if key in protected or paths[driver].split("/")[-1] in protected:
        return
    if key in specs and driver not in by_id:
        return
    old = specs.get(key, {}).get("motion", {})
    if old and (old["type"] != "hinge" or old.get("default") or not old["min"] < 0 < old["max"]):
        return

    def world(i):
        m = _node_matrix(g["nodes"][i])
        while i in parent:
            i = parent[i]
            m = _node_matrix(g["nodes"][i]) @ m
        return m

    frames = [world(i) for i in ids + [driver]]
    if any(
        not np.allclose(m[:3, :3].T @ m[:3, :3], np.eye(3), atol=1e-5) or np.linalg.det(m[:3, :3]) < 0
        for m in frames
    ):
        return
    a, b, c, d = [m[:3, 3] for m in frames[:4]]
    track = a - b
    forward = (a + b - c - d) / 2
    width = np.linalg.norm(track)
    length = np.linalg.norm(forward)
    if width < 1e-6 or length < width * 0.6 or np.linalg.norm(track - c + d) > width * 0.25:
        return
    forward /= length
    track /= width
    if abs(track[1]) > 0.1 or abs(forward[1]) > 0.2 or abs(track @ forward) > 0.1:
        return
    # Require centered rolling assemblies and agree with the measured axle.
    for i, m in zip(ids[:2], frames):
        roll = np.array(_axis_vector(specs[by_id[i]]["motion"]["axis"]))
        if abs(track @ m[:3, :3] @ roll) < 0.99:
            return
        chunks = list(geometry(g, binary, i))
        tires = [x for name, x in chunks if "tire" in name.lower() or "tyre" in name.lower()]
        if not chunks:
            return
        pts = np.vstack(tires or [x for _, x in chunks])
        mid = (pts.max(0) + pts.min(0)) / 2
        if np.linalg.norm(np.cross(mid, roll)) > np.linalg.norm(np.ptp(pts, axis=0)) * 0.01:
            report["issues"].append([by_id[i], "steering blocked by off-axis hub"])
            return
    parts = list(geometry(g, binary, driver))
    if not parts:
        return
    rim = [x for name, x in parts if "rim" in name.lower() or "ring" in name.lower().replace("steering", "")]
    points = np.vstack(rim or [x for _, x in parts])
    if len(points) < 8 or not np.isfinite(points).all():
        return
    # Infer a wheel plane, then refit to the outer ring to exclude spokes and hub.
    center = (points.max(0) + points.min(0)) / 2
    for step in range(2):
        values, vec = np.linalg.eigh(np.cov(points.T))
        if (
            values[-1] <= 0
            or values[0] > (0.25 if step == 0 else 0.13) * values[-1]
            or values[1] < 0.55 * values[-1]
        ):
            return
        local = points @ vec
        if step == 0 and values[0] > 0.13 * values[-1]:
            # A baked steering column projects beyond the rim. Trim the axial
            # outliers for the plane fit only. The mesh remains intact.
            middle = np.median(local[:, 0])
            mask = np.abs(local[:, 0] - middle) < 0.15 * np.ptp(local[:, 1])
            if mask.mean() < 0.65:
                return
            points, local = points[mask], local[mask]
        low, high = local.min(0), local.max(0)
        center = vec @ ((low + high) / 2)
        radii = np.linalg.norm((points - center) @ vec[:, 1:], axis=1)
        points = points[radii >= 0.85 * radii.max()]
        if len(points) < 8:
            return
    axis = vec[:, 0]
    m = frames[-1]
    if abs((m[:3, :3] @ axis) @ forward) < 0.25:
        return
    if (m[:3, :3] @ axis) @ forward < 0:
        axis = -axis
    # Positive slider travel is a right turn (negative yaw in GLTF).

    links = []
    for i, f in zip(ids[:2], frames):
        links.append({"target": by_id[i], "axis": (-f[1, :3]).tolist(), "role": "front"})
    # Some builders emit spokes/hub as separate siblings in the same frame.
    for i, path in paths.items():
        n = g["nodes"][i]
        if i == driver or i in by_id or parent.get(i) != parent.get(driver) or path in protected:
            continue
        if n.get("name", "").lower() not in (
            "steering_spokes",
            "steering_spoke",
            "steering_hub",
            "steering_wheel_hub",
            "steering_wheel_spokes",
        ):
            continue
        if len(names[n["name"].lower()]) != 1 or "mesh" not in n or path in specs:
            continue
        relative = np.linalg.inv(world(i)) @ m
        pivot = relative[:3, :3] @ center + relative[:3, 3]
        chunks = list(geometry(g, binary, i))
        if (
            not chunks
            or np.linalg.norm(np.vstack([x for _, x in chunks]) - pivot, axis=1).max() > 1.35 * radii.max()
        ):
            continue
        specs[path] = {"tags": ["movable"]}
        targets[path] = [i]
        links.append(
            {
                "target": path,
                "role": "rim",
                "pivot": pivot.tolist(),
                "axis": (relative[:3, :3] @ axis).tolist(),
            }
        )
    from .clearance import wheel_clearance

    checks = wheel_clearance(g, binary, paths, ids, world, by_id, specs)
    limits = {side: min(c[side]["degrees"] for c in checks.values()) for side in ("left", "right")}
    for wheel, c in checks.items():
        rest_contact = c.get("rest_contact") or []
        rest_sweep = c.get("rest_sweep") or []
        if rest_contact:
            report["issues"].append(
                [wheel, "contact at rest with " + ", ".join(rest_contact)]
            )
        if rest_sweep:
            report["issues"].append(
                [wheel, "conservative sweep at rest near " + ", ".join(rest_sweep)]
            )
        if not c["rest"]:
            for side in limits:
                contact = c[side].get("contact") or []
                sweep = c[side].get("sweep") or c[side].get("blockers") or []
                if contact:
                    report["issues"].append(
                        [
                            wheel,
                            f"contact steering {side} beyond {c[side]['degrees']} degrees with "
                            + ", ".join(contact),
                        ]
                    )
                elif sweep:
                    report["issues"].append(
                        [
                            wheel,
                            f"conservative sweep steering {side} beyond {c[side]['degrees']} degrees near "
                            + ", ".join(sweep),
                        ]
                    )
    specs.setdefault(key, {"tags": ["movable"], "label": "Steering wheel"})
    targets[key] = [driver]
    specs[key]["motion"] = {
        "type": "hinge",
        "unit": "deg",
        "axis": axis.tolist(),
        "pivot": center.tolist(),
        "min": old.get("min", -180),
        "max": old.get("max", 180),
        "default": 0,
        "steering": {"links": links, "limit": 25},
    }
    report["steering"] = {
        "driver": key,
        "clear_sweep_degrees": limits,
        "clearance": checks,
        "links": links,
        "axis": axis.tolist(),
        "pivot": center.tolist(),
        "source": "measured rim and axle",
    }


def split_vehicle(g, binary, paths):
    """Some legacy cars have four separate sets of coaxial primitives and
    no groups. Require identical rigid frames inside each set and use two
    independent landmarks (headlights and tail lamps) to locate the front."""
    import re
    from collections import defaultdict

    slots = defaultdict(dict)
    landmarks = {}
    nodes = g["nodes"]
    for i, path in paths.items():
        match = re.fullmatch(r"(tire|rim|hub|disc|lug)_(\d+)", path)
        if match:
            role, num = match.groups()
            if role in slots[num]:
                return None
            slots[num][role] = i
        if path in ("headlights", "taillights", "steering_wheel"):
            if path in landmarks:
                return None
            landmarks[path] = i
    if len(slots) != 4 or len(landmarks) != 3:
        return None

    def points(i):
        chunks = list(geometry(g, binary, i))
        return np.vstack([v for _, v in chunks]) if chunks else None

    ends = []
    for k in ("headlights", "taillights"):
        i = landmarks[k]
        v = points(i)
        if v is None:
            return None
        ends.append(_transform(v, _node_matrix(nodes[i])).mean(0))
    front = ends[0] - ends[1]
    front[1] = 0
    length = np.linalg.norm(front)
    if length < 1e-5:
        return None
    front /= length
    lateral = np.cross(front, [0, 1, 0])
    wheels = []
    for parts in slots.values():
        if not {"tire", "rim", "hub"} <= parts.keys():
            return None
        i = parts["tire"]
        frame = _node_matrix(nodes[i])
        if any(
            "mesh" not in nodes[c]
            or nodes[c].get("children")
            or not np.allclose(frame, _node_matrix(nodes[c]), atol=1e-6)
            for c in parts.values()
        ):
            return None
        v = points(i)
        if v is None or len(v) < 8:
            return None
        sizes = np.ptp(v, axis=0)
        if sizes.max() <= 0 or np.linalg.norm(v.max(0) + v.min(0)) > 0.01 * sizes.max():
            return None
        axle = int(np.argmin(sizes))
        if sizes[axle] > 0.65 * sizes.max() or abs(frame[:3, axle] @ lateral) < 0.995:
            return None
        if np.ptp(np.delete(sizes, axle)) > 0.03 * sizes.max():
            return None
        pos = frame[:3, 3]
        wheels.append(
            (float(front @ pos), float(lateral @ pos), i, parts, axle, float(frame[:3, axle] @ lateral))
        )
    wheels.sort(key=lambda t: -t[0])
    if wheels[1][0] - wheels[2][0] < 0.35 * length:
        return None
    groups = {}
    order = []
    for pair in (wheels[:2], wheels[2:]):
        if abs(pair[0][0] - pair[1][0]) > 0.01 * length or abs(pair[0][1] - pair[1][1]) < 0.15 * length:
            return None
        for _, _, i, parts, axle, sign in sorted(pair, key=lambda t: t[1]):
            order.append(paths[i])
            groups[paths[i]] = {
                "motion": {"type": "spin", "axis": "xyz"[axle], "speed": 1 if sign > 0 else -1},
                "members": [paths[c] for c in parts.values() if c != i],
            }
    return order, groups
