"""Evidence-based diagnostics and bounded completion of legacy rig declarations."""

import re
from collections import Counter, defaultdict

import numpy as np

from .connectivity import _node_matrix
from .steering import geometry


def caster_axes(g, binary, paths, targets, specs, report, protected):
    """Distinguish a vertical swivel pin from a trailing axle. Only derive roll
    for twin wheel assemblies whose geometry confirms the measured direction."""
    nodes = g["nodes"]
    keys = {v[0]: k for k, v in targets.items() if len(v) == 1}
    for i, k in list(keys.items()):
        swivel = specs[k].get("motion", {})
        if (
            not re.search(r"caster", k, re.IGNORECASE)
            or swivel.get("type") != "spin"
            or swivel.get("axis") != "y"
        ):
            continue
        for c in nodes[i].get("children", []):
            part = nodes[c]
            name = part.get("name", "").lower()
            if not re.fullmatch(r"roll_?\d*|wheels?|wheel_[a-z]{2}", name):
                continue
            key = keys.get(c, paths[c])
            if (
                key in protected
                or part.get("name") in protected
                or (c not in keys and (key in specs or paths[c] in targets))
            ):
                continue
            m = _node_matrix(part)
            trail = m[:3, 3].copy()
            trail[1] = 0
            if np.linalg.norm(trail) < 1e-6 or m[1, 3] >= 0:
                continue
            pieces = list(geometry(g, binary, c))
            if not pieces:
                continue
            v = np.vstack([x for _, x in pieces])
            if len(v) < 8:
                continue
            extent = np.linalg.norm(np.ptp(v, axis=0))
            if (
                extent < 1e-6
                or np.linalg.norm(v.max(0) + v.min(0)) > 0.02 * extent
                or np.linalg.norm(trail) > 0.6 * extent
            ):
                continue
            spin = specs.get(key, {}).get("motion", {})
            if spin and spin.get("type") != "spin":
                continue
            axle = np.cross([0, 1, 0], trail)
            axle = m[:3, :3].T @ axle
            if np.linalg.norm(axle) < 1e-8:
                continue
            axle /= np.linalg.norm(axle)
            eig, axes = np.linalg.eigh(np.cov(v.T))
            twin = (
                eig[1] < 0.85 * eig[2]
                and abs(axes[:, 2] @ axle) > 0.999
                and any("inner" in a.lower() for a, _ in pieces)
                and any("outer" in a.lower() for a, _ in pieces)
            )
            if twin:
                if not spin:
                    spin = {"type": "spin", "speed": 1, "unit": "rev/s"}
                    specs[key] = {"tags": ["movable"], "motion": spin}
                    targets[key] = [c]
                spin["axis"] = axle.tolist()
            elif not spin or abs(axes[:, 0] @ axle) < 0.999:
                continue
            report.setdefault("swivels", {})[k] = {
                "roll": key,
                "axis": axle.tolist(),
                "trail": float(np.linalg.norm(trail)),
            }


def clock_pair(g, root, name, axis, lo, hi):
    """Counterweights and hands do not rotate about the center of their bounds."""
    leaf = name.split("/")[-1].lower()
    if not ("hand" in leaf or "clock" in leaf):
        return False
    mate = leaf.replace("hour", "minute") if "hour" in leaf else leaf.replace("minute", "hour")
    if mate == leaf:
        return False
    siblings = next((n["children"] for n in g["nodes"] if root in n.get("children", [])), None)
    if siblings is None:
        siblings = g.get("scenes", [{}])[g.get("scene", 0)].get("nodes", [])
    matches = [i for i in siblings if g["nodes"][i].get("name", "").lower() == mate]
    if not matches:
        # Some authoring tools wrap each hand in its own identity group.
        nodes = g["nodes"]
        parent = next((i for i, n in enumerate(nodes) if root in n.get("children", [])), None)
        if parent is not None and np.allclose(_node_matrix(nodes[parent]), np.eye(4)):
            outer = next((n["children"] for n in nodes if parent in n.get("children", [])), [])
            matches = [
                i
                for k in outer
                if np.allclose(_node_matrix(nodes[k]), np.eye(4))
                for i in nodes[k].get("children", [])
                if nodes[i].get("name", "").lower() == mate
            ]
    if len(matches) != 1:
        return False
    m = _node_matrix(g["nodes"][root])
    other = _node_matrix(g["nodes"][matches[0]])
    delta = other[:3, 3] - m[:3, 3]
    scale = np.linalg.norm(hi - lo)
    radial = np.abs(axis) < 1e-5
    return (
        scale > 0
        and radial.sum() == 2
        and np.all(lo[radial] <= 0)
        and np.all(hi[radial] >= 0)
        and np.linalg.norm(np.cross(delta, m[:3, :3] @ axis)) < scale * 0.005
        and abs(axis) @ (hi - lo) < 0.25 * scale
    )


def emitters(g, paths, rig, report, protected, allow):
    """Classify emission by ownership and declared role, never brightness alone."""
    mats = g.get("materials", [])
    names = Counter(m.get("name") for m in mats)
    owners = defaultdict(list)
    for i in paths:
        n = g["nodes"][i]
        if "mesh" in n:
            for p in g["meshes"][n["mesh"]]["primitives"]:
                if "material" in p:
                    owners[p["material"]].append(i)
    specs = rig["materials"]
    classes = report.setdefault("emission", {})
    for i, ids in owners.items():
        m = mats[i]
        key = m.get("name", "")
        if not key or names[key] != 1 or not any(m.get("emissiveFactor", [])):
            continue
        label = key.lower()
        spec = specs.get(key, {})
        if "light" in spec or "emissive" in spec.get("tags", []):
            if "beacon" in spec.get("tags", []) and not spec.get("light"):
                spec["light"] = {"mode": "blink", "role": "beacon"}
            continue
        if key in protected:
            classes[key] = "declared static or excluded"
            continue
        if not allow or any(paths[j] in protected or g["nodes"][j].get("name") in protected for j in ids):
            continue
        parts = [g["nodes"][j].get("name", "").lower() for j in ids]

        def all_parts(pattern, parts=parts):
            return all(re.search(pattern, s) for s in parts)

        role = None
        link = None
        if label.startswith("light_marker_") and all_parts("marker"):
            role = "marker"
        elif label.startswith("light_flame") and all_parts("flame|brighttip"):
            role = "flame"
        elif label in ("light_lantern", "light_shop") and all_parts("lantern|lamp"):
            role = "lamp"
        elif label.startswith("light_window") and all_parts("win_"):
            role = "window"
        elif label.startswith("screen_") and all_parts("console_"):
            role = "screen"
        elif label.startswith("sign_") and all_parts("sign_|blade_"):
            role = "sign"
        elif label.startswith("lens_") and all_parts("lightbar_lens"):
            link = "beacon_" + label[5:]
        elif label.startswith("visor_tint_") and all_parts("signal_.*visor"):
            link = "light_" + label[11:]
        elif label == "tail_glass" and all_parts("taillight_"):
            link = "light_brake"
        elif (label == "red_lens" and all_parts("^signal_(left|right)_")) or (
            label == "lamp_red"
            and all_parts("^(rear_reflector|taillight)_")
            and any(k.startswith("taillight_") for k in parts)
        ):
            # A single shared lens material must not join two independent signals.
            pairs = [(j, "light_red_" + s.split("_")[1]) for j, s in zip(ids, parts)]
            if label == "lamp_red":
                pairs = [(j, "light_brake") for j, s in zip(ids, parts) if s.startswith("taillight_")]
            if all(
                specs.get(k, {}).get("light")
                and names[k] == 1
                and paths[j] not in rig["nodes"]
                and g["nodes"][j].get("name") not in rig["nodes"]
                and paths[j] not in protected
                and not g["nodes"][j].get("children")
                and len(g["meshes"][g["nodes"][j]["mesh"]]["primitives"]) == 1
                for j, k in pairs
            ):
                for j, k in pairs:
                    src = specs[k]["light"]
                    group = src.setdefault("group", k)
                    rig["nodes"][paths[j]] = {
                        "tags": ["emissive"],
                        "light": {
                            "mode": src["mode"],
                            "group": group,
                            "role": "signal",
                        },
                    }
                classes[key] = (
                    "scoped signal lenses"
                    if label == "red_lens"
                    else "scoped tail lamps and passive reflectors"
                )
                continue
        elif (
            label.startswith(
                (
                    "wood_",
                    "walnut",
                    "floor_",
                    "chair_",
                    "leaf_",
                    "wall_",
                    "binder_",
                    "bottle_",
                    "decal_",
                    "mannequin_",
                    "glass_",
                    "seat_",
                )
            )
            or label
            in (
                "grout",
                "ceiling_wood",
                "ceramic_pot",
                "copper_shade",
                "interior",
                "window_glass",
                "display_black",
            )
            or all_parts("reflector")
        ):
            classes[key] = "passive candidate"
            continue
        if link and specs.get(link, {}).get("light") and names[link] == 1:
            src = specs[link]["light"]
            spec["light"] = {
                "group": src.setdefault("group", link),
                "mode": src["mode"],
                "role": src.get("role", "lens"),
            }
        elif role:
            spec["light"] = {"role": role, "mode": "toggle"}
        else:
            continue
        spec.setdefault("tags", []).append("emissive")
        specs[key] = spec
        classes[key] = "linked" if link else "inferred " + role


def rim_paint(g, paths, rig, report, protected):
    """Recover a missing paint slot using only dedicated rim meshes.
    The shared chrome material remains unchanged everywhere else."""
    spec = rig["materials"].get("rim_paint")
    if not spec or "paintable" not in spec["tags"] or "light" in spec or "rim_paint" in protected:
        return
    if any(m.get("name") == "rim_paint" for m in g.get("materials", [])):
        return
    rings = {}
    for i, path in paths.items():
        match = re.fullmatch(r"(?:.*/)?wheel_(fl|fr|rl|rr)/rim_(inner|beauty)_ring_\1", path)
        if not match:
            continue
        n = g["nodes"][i]
        if "mesh" not in n or n.get("children") or path in protected or n.get("name") in protected:
            return
        if path in rig["nodes"] or n.get("name") in rig["nodes"] or path in rings:
            return
        for prim in g["meshes"][n["mesh"]]["primitives"]:
            if "material" not in prim:
                return
            mat = g["materials"][prim["material"]]
            if mat.get("name") in rig["materials"] or any(mat.get("emissiveFactor", [])):
                return
        rings[path] = {
            "tags": ["paintable"],
            "paintGroup": "rim_paint",
            "label": spec.get("label", "Rim trim"),
        }
    if len(rings) == 8:
        del rig["materials"]["rim_paint"]
        rig["nodes"].update(rings)
        report["scoped_paint"] = {"rim_paint": sorted(rings)}


def vehicle_materials(g, paths, specs):
    """Only add color to named lenses on a geometry-verified legacy vehicle."""
    roles = [
        ("headlight_lens", "headlight", "Headlights", "#fff4d6"),
        ("projector_glass", "headlight", "Headlights", "#fff4d6"),
        ("tail_red", "taillight|brake_light", "Tail lights", "#ff2010"),
        ("reverse_lens", "reverse_light", "Reverse", "#ffffff"),
        ("amber_lens", "amber", "Indicators", "#ff9900"),
        ("fog_lens", "fog_light", "Fog lights", "#fff4d6"),
        ("spot_lens", "spotlight", "Spotlights", "#ffffff"),
        ("led_blue", "led_b", "Blue beacon", "#3355ff"),
        ("led_red", "led_r", "Red beacon", "#ff1020"),
        ("lens_blue", "mod_blue", "Blue beacon", "#3355ff"),
        ("lens_red", "mod_red", "Red beacon", "#ff1020"),
    ]
    owners = defaultdict(set)
    for i, path in paths.items():
        n = g["nodes"][i]
        if "mesh" not in n:
            continue
        for prim in g["meshes"][n["mesh"]]["primitives"]:
            if "material" in prim:
                owners[g["materials"][prim["material"]].get("name", "")].add(path.lower())
    for k, pattern, group, color in roles:
        if owners[k] and all(re.search(pattern, n) for n in owners[k]):
            beacon = "beacon" in group
            specs[k] = {
                "light": {
                    "color": color,
                    "group": group,
                    "role": "beacon" if beacon else group,
                    "mode": "blink" if beacon else "toggle",
                },
                "tags": ["emissive"],
            }
    for k, names in owners.items():
        if names and (
            k.endswith("_paint") or (k.endswith("_rim") and all(n.startswith("rim_") for n in names))
        ):
            specs[k] = {"tags": ["paintable"]}
