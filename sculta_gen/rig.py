"""Game-ready rig metadata: extract the optional rig JSON block from an LLM response,
convert Sculta Z-up axes to glTF/Three.js Y-up, inject glTF extras and write rig.json.

Axis convention
---------------
The LLM writes rig axes in Sculta coordinates (Z-up, right-handed), the same system it uses in the
.sculta script. sculta 0.5.0 exports GLB with (x, y, z)_sculta -> (x, z, -y)_gltf (verified by
compiling marker boxes: +X stays +X, +Y becomes -Z, +Z becomes +Y). The map has determinant +1, so
rotation senses are preserved when the axis vector is mapped the same way.

rig.json and glTF extras are written in glTF / Three.js Y-up space.
"""

from __future__ import annotations

import json
import math
import os
import re
import struct
from collections.abc import Callable

RIG_VERSION = 1
GLB_MAGIC = 0x46546C67
CHUNK_JSON = 0x4E4F534A
FENCE = chr(96) * 3
_BLOCK_RE = re.compile(
    re.escape(FENCE) + r"[ \t]*([A-Za-z0-9_-]*)[ \t]*\n(.*?)" + re.escape(FENCE), re.DOTALL
)

AXES = ("x", "y", "z")
MOTION_TYPES = ("hinge", "slide", "spin")


# ------------------------------------------------------------------ extraction
def _loads_lenient(s: str):
    s = s.strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    t = re.sub(r"//[^\n]*", "", s)
    t = re.sub(r",(\s*[}\]])", r"\1", t)
    try:
        return json.loads(t)
    except Exception:
        return None


def extract_rig(text: str) -> dict | None:
    """Return the rig dict from a rig-labelled fence (or a json fence that has nodes/materials).

    Returns None when there is no rig block or the JSON is malformed. Never raises.
    """
    try:
        if not text:
            return None
        fallback = None
        for lang, body in _BLOCK_RE.findall(text):
            lang = lang.lower()
            if lang == "rig":
                d = _loads_lenient(body)
                if isinstance(d, dict):
                    return d
            elif lang == "json" and fallback is None:
                d = _loads_lenient(body)
                if isinstance(d, dict) and ("nodes" in d or "materials" in d):
                    fallback = d
        return fallback
    except Exception:
        return None


# ------------------------------------------------------------------ axis conversion
def sculta_to_gltf_vec(v) -> tuple[float, float, float]:
    """(x, y, z) Sculta Z-up -> (x, z, -y) glTF Y-up."""
    x, y, z = (float(c) for c in v)
    return (x, z, -y)


def _axis_vector(axis) -> tuple[float, float, float] | None:
    if isinstance(axis, str):
        a = axis.strip().lower()
        sign = 1.0
        if a[:1] in "+-":
            sign = -1.0 if a[0] == "-" else 1.0
            a = a[1:]
        if a in AXES:
            v = [0.0, 0.0, 0.0]
            v[AXES.index(a)] = sign
            return tuple(v)
        return None
    if isinstance(axis, (list, tuple)) and len(axis) == 3:
        try:
            v = tuple(float(c) for c in axis)
        except (TypeError, ValueError, OverflowError):
            return None
        if all(math.isfinite(c) for c in v) and any(abs(c) > 1e-12 for c in v):
            return v
    return None


def _canonical_axis(v: tuple[float, float, float]):
    """Return ("x"|"y"|"z", sign) if v is axis-aligned, else the normalized vector."""
    scale = max(map(abs, v))
    n = math.hypot(*(c / scale for c in v))
    u = tuple(c / scale / n for c in v)
    for i, name in enumerate(AXES):
        if all(abs(c) < 1e-10 for j, c in enumerate(u) if i != j):
            return name, (1.0 if u[i] > 0 else -1.0)
    return [round(c, 10) for c in u], 1.0


def convert_motion(motion: dict, space: str) -> dict | None:
    """Normalize a motion dict; convert its axis from Sculta Z-up to glTF Y-up when needed."""
    if not isinstance(motion, dict):
        return None
    mtype = str(motion.get("type", "")).strip().lower()
    if mtype not in MOTION_TYPES:
        return None
    vec = _axis_vector(motion.get("axis", "z"))
    if vec is None:
        return None
    if space == "sculta_z_up":
        vec = sculta_to_gltf_vec(vec)
    axis, sign = _canonical_axis(vec)
    out: dict = {"type": mtype, "axis": axis}

    def num(k):
        try:
            f = float(motion[k])
            return f if math.isfinite(f) else None
        except (KeyError, TypeError, ValueError):
            return None

    if any(k in motion and num(k) is None for k in ("min", "max", "default", "speed")):
        return None
    if mtype in ("hinge", "slide"):
        lo, hi, dflt = num("min"), num("max"), num("default")
        if lo is None and hi is None:
            lo, hi = (0.0, 90.0) if mtype == "hinge" else (0.0, 1.0)
        lo = 0.0 if lo is None else lo
        hi = 0.0 if hi is None else hi
        if sign < 0:
            lo, hi = -lo, -hi
            if dflt is not None:
                dflt = -dflt
        if lo > hi:
            lo, hi = hi, lo
        if lo == hi or (dflt is not None and not lo <= dflt <= hi):
            return None
        out.update(
            {
                "min": lo,
                "max": hi,
                "unit": "deg" if mtype == "hinge" else "m",
                "default": dflt if dflt is not None else min(max(0.0, lo), hi),
            }
        )
    else:  # spin
        speed = num("speed")
        speed = 1.0 if speed is None else speed
        out["speed"] = speed * sign
        out["unit"] = "rev/s"
    return out


# ------------------------------------------------------------------ GLB I/O
def read_glb(path: str) -> tuple[dict, list[tuple[int, bytes]]]:
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 20:
        raise ValueError("GLB too short")
    magic, version, length = struct.unpack_from("<III", data, 0)
    if magic != GLB_MAGIC or version != 2:
        raise ValueError("not a glTF 2.0 GLB")
    if length != len(data):
        raise ValueError("Invalid GLB length")
    chunks = []
    off = 12
    end = min(length, len(data))
    while off + 8 <= end:
        clen, ctype = struct.unpack_from("<II", data, off)
        if clen % 4 or off + 8 + clen > end:
            raise ValueError("Invalid GLB chunk")
        chunks.append((ctype, data[off + 8 : off + 8 + clen]))
        off += 8 + clen
    if off != end or not chunks or chunks[0][0] != CHUNK_JSON:
        raise ValueError("GLB has no JSON chunk")
    gltf = json.loads(chunks[0][1].decode("utf-8"))
    return gltf, chunks[1:]


def write_glb(path: str, gltf: dict, other_chunks: list[tuple[int, bytes]]) -> None:
    js = json.dumps(gltf, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    js += b" " * ((4 - len(js) % 4) % 4)
    body = struct.pack("<II", len(js), CHUNK_JSON) + js
    for ctype, payload in other_chunks:
        pad = b"\x00" * ((4 - len(payload) % 4) % 4)
        body += struct.pack("<II", len(payload) + len(pad), ctype) + payload + pad
    total = 12 + len(body)
    tmp = path + ".rig.tmp"
    with open(tmp, "wb") as f:
        f.write(struct.pack("<III", GLB_MAGIC, 2, total) + body)
    os.replace(tmp, path)


# ------------------------------------------------------------------ normalization
def _str_list(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out = []
    for x in v:
        if isinstance(x, str) and x.strip() and x.strip() not in out:
            out.append(x.strip()[:40])
    return out[:16]


def _hex_color(v) -> str | None:
    if isinstance(v, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", v.strip()):
        c = v.strip()
        return c if c.startswith("#") else "#" + c
    if isinstance(v, (list, tuple)) and len(v) >= 3:
        try:
            rgb = [max(0, min(255, round(float(c) * (255 if float(c) <= 1.0 else 1)))) for c in v[:3]]
            return "#%02x%02x%02x" % tuple(rgb)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _norm_light(v) -> dict | None:
    if not isinstance(v, dict):
        return None
    out: dict = {}
    if isinstance(v.get("group"), str):
        out["group"] = v["group"][:80]
    if isinstance(v.get("role"), str):
        out["role"] = v["role"][:40]
    c = _hex_color(v.get("color"))
    if c:
        out["color"] = c
    try:
        if v.get("intensity") is not None:
            intensity = float(v["intensity"])
            if math.isfinite(intensity) and intensity > 0:
                out["intensity"] = intensity
    except (TypeError, ValueError, OverflowError):
        pass
    mode = str(v.get("mode", "toggle")).lower()
    out["mode"] = mode if mode in ("toggle", "blink") else "toggle"
    return out


def _entries(d) -> dict:
    """Accept a dict keyed by name, or a list of objects with a name/node/material/id field."""
    if isinstance(d, dict):
        return {str(k): (v if isinstance(v, dict) else {}) for k, v in d.items()}
    if isinstance(d, list):
        out = {}
        for item in d:
            if isinstance(item, dict):
                name = item.get("name") or item.get("node") or item.get("material") or item.get("id")
                if isinstance(name, str):
                    out[name] = item
        return out
    return {}


def normalize_rig(raw: dict) -> dict:
    space = str(raw.get("space", "sculta_z_up")).strip().lower().replace("-", "_")
    if space in ("gltf", "gltf_y_up", "y_up", "yup", "threejs", "three_y_up"):
        space = "gltf_y_up"
    else:
        space = "sculta_z_up"
    nodes = {}
    for name, spec in _entries(raw.get("nodes")).items():
        item: dict = {}
        if isinstance(spec.get("label"), str):
            item["label"] = spec["label"][:80]
        tags = _str_list(spec.get("tags"))
        motion = convert_motion(spec.get("motion"), space) if spec.get("motion") is not None else None
        if motion:
            item["motion"] = motion
            if "movable" not in tags:
                tags.append("movable")
        light = _norm_light(spec.get("light"))
        if light:
            item["light"] = light
        item["tags"] = tags
        nodes[name] = item
    mats = {}
    for name, spec in _entries(raw.get("materials")).items():
        item = {}
        if isinstance(spec.get("label"), str):
            item["label"] = spec["label"][:80]
        tags = _str_list(spec.get("tags"))
        light = _norm_light(spec.get("light"))
        if light:
            item["light"] = light
            if "emissive" not in tags:
                tags.append("emissive")
        item["tags"] = tags
        mats[name] = item
    return {
        "version": RIG_VERSION,
        "space": "gltf_y_up",
        "source_space": space,
        "nodes": nodes,
        "materials": mats,
    }


def scene_index(g):
    nodes = g.get("nodes", [])
    children = {c for n in nodes for c in n.get("children", [])}
    roots = (
        g["scenes"][g.get("scene", 0)].get("nodes", [])
        if g.get("scenes")
        else [i for i in range(len(nodes)) if i not in children]
    )
    paths, index = {}, {}
    stack = [(i, "") for i in roots]
    while stack:
        i, parent = stack.pop()
        if i in paths:
            raise ValueError("Non-tree scene")
        node = nodes[i]
        leaf = node.get("name", "")
        path = (parent + "/" + leaf).lstrip("/")
        paths[i] = path
        for key in {path, leaf} - {""}:
            index.setdefault(key, []).append(i)
        stack.extend((j, path) for j in node.get("children", []))
    return paths, index


def _pick_node_indices(gltf: dict, name: str, index=None) -> list[int]:
    if index is None:
        _, index = scene_index(gltf)
    ids = index.get(name, [])
    if len(ids) <= 1:
        return ids
    # A wrapper and its own identically named primitive are one logical target.
    groups = [i for i in ids if gltf["nodes"][i].get("children")]
    if len(groups) == 1 and set(ids) - set(groups) <= set(gltf["nodes"][groups[0]]["children"]):
        return groups
    return []


def _merge_extras(obj: dict, game: dict, tags: list[str]) -> None:
    extras = obj.get("extras")
    if not isinstance(extras, dict):
        extras = {}
    extras["game"] = {
        **(extras.get("game") if isinstance(extras.get("game"), dict) else {}),
        **game,
    }
    if tags:
        prev = extras.get("tags") if isinstance(extras.get("tags"), list) else []
        extras["tags"] = prev + [t for t in tags if t not in prev]
    obj["extras"] = extras


def apply_rig_to_glb(
    glb_path: str,
    raw_rig: dict | None,
    rig_json_path: str | None = None,
    log: Callable[[str], None] | None = None,
    report=None,
    dry_run=False,
) -> dict | None:
    """Validate raw_rig against the GLB, convert axes, inject extras, write rig.json.

    Returns the written rig (glTF Y-up) or None when nothing matched / no rig given.
    Never raises for rig problems; GLB read errors are reported through log and return None.
    """
    log = log or (lambda s: None)
    if not isinstance(raw_rig, dict) or not raw_rig:
        return None
    try:
        gltf, rest = read_glb(glb_path)
    except Exception as e:  # noqa: BLE001
        log(f"rig: cannot read GLB ({type(e).__name__}: {e})")
        return None
    rig = normalize_rig(raw_rig)
    report = {} if report is None else report
    paths, index = scene_index(gltf)
    used = {
        p["material"]
        for i in paths
        if "mesh" in gltf["nodes"][i]
        for p in gltf["meshes"][gltf["nodes"][i]["mesh"]]["primitives"]
        if "material" in p
    }
    issues = report.setdefault("issues", [])
    from .rig_checks import (
        caster_axes,
        classify_ambiguous,
        classify_missing_declaration,
        emitters,
        fused_leaves,
        reconcile_light_groups,
        rim_paint,
    )
    from .steering import split_vehicle, steering

    inventory = raw_rig.get("inventory", [])
    if "inventory" not in report and isinstance(inventory, list):
        report["inventory"] = inventory
    protected = (
        {k for k in (raw_rig.get("removed") or []) if isinstance(k, str)}
        if isinstance(raw_rig.get("removed"), list)
        else set()
    )
    for item in inventory if isinstance(inventory, list) else []:
        if (
            isinstance(item, dict)
            and item.get("action") == "static"
            and isinstance(item.get("targets"), list)
        ):
            protected.update(k for k in item["targets"] if isinstance(k, str))
    report["exclusions"] = sorted(protected)
    requested = _entries(raw_rig.get("nodes"))

    def totals(nodes, materials):
        all_specs = list(nodes.values()) + list(materials.values())
        return dict(
            nodes=len(nodes),
            materials=len(materials),
            motions=sum("motion" in x for x in nodes.values()),
            lights=sum("light" in x or "emissive" in x.get("tags", []) for x in all_specs),
            paints=sum("paintable" in x.get("tags", []) for x in all_specs),
        )

    report["declared"] = totals(rig["nodes"], rig["materials"])
    report["declared"]["motions"] = sum("motion" in v for v in requested.values())
    augment = not raw_rig.get("complete") and bool(
        requested or raw_rig.get("materials") or raw_rig.get("source_space")
    )
    if (
        rest
        and raw_rig.get("infer_vehicle") is True
        and not requested
        and not protected
        and not raw_rig.get("complete")
    ):
        layout = split_vehicle(gltf, rest[0][1], paths)
        if layout:
            from .rig_checks import vehicle_materials

            order, groups = layout
            report["split_axles"] = order
            for key, group in groups.items():
                group["motion"]["members"] = group.pop("members")
                rig["nodes"][key] = {**group, "tags": ["movable", "wheel"]}
                for child in group["motion"]["members"]:
                    rig["nodes"][child] = {"tags": ["movable"]}
            vehicle_materials(gltf, paths, rig["materials"])
    emitters(gltf, paths, rig, report, protected, augment)
    if augment:
        rim_paint(gltf, paths, rig, report, protected)
    if not requested and not raw_rig.get("materials") and report.get("declaration") is None:
        classify_missing_declaration(paths, raw_rig, report)
    if rest:
        fused_leaves(gltf, rest[0][1], paths, raw_rig, report)
    reconcile_light_groups(raw_rig, rig, report)

    targets = {name: _pick_node_indices(gltf, name, index) for name in rig["nodes"]}
    if rest:
        if augment:
            caster_axes(gltf, rest[0][1], paths, targets, rig["nodes"], report, protected)
        if raw_rig.get("steering", not raw_rig.get("complete")) is True:
            steering(gltf, rest[0][1], paths, targets, rig["nodes"], report, protected)
    from collections import Counter

    counts = Counter(i for ids in targets.values() for i in ids)
    matched_nodes: dict = {}
    dropped_nodes: list[str] = []
    for name, spec in rig["nodes"].items():
        ids = targets[name]
        if "motion" in requested.get(name, {}) and "motion" not in spec:
            issues.append([name, "invalid motion"])
        if (
            not spec.get("tags")
            and not spec.get("motion")
            and not spec.get("light")
            and not spec.get("label")
        ):
            dropped_nodes.append(name)
            continue
        if not ids or counts[ids[0]] > 1:
            issues.append(
                [
                    name,
                    classify_ambiguous(name, index, paths, report) if name in index else "missing node",
                ]
            )
            dropped_nodes.append(name)
            continue
        game = {k: v for k, v in spec.items() if k != "tags"}
        spec["target"] = name
        spec["binding"] = {"index": ids[0], "path": paths[ids[0]]}
        game.update(space="gltf_y_up", target=name)
        if "motion" in spec and rest:
            check_pose(gltf, rest[0][1], ids[0], name, spec["motion"], report)
        for i in ids:
            _merge_extras(gltf["nodes"][i], game, spec.get("tags") or [])
        matched_nodes[name] = spec
    matched_mats: dict = {}
    dropped_mats: list[str] = []
    mats = gltf.get("materials") or []
    for name, spec in rig["materials"].items():
        ids = [i for i, m in enumerate(mats) if m.get("name") == name]
        if len(ids) != 1 or (gltf.get("meshes") and ids[0] not in used):
            issues.append(
                [
                    name,
                    "missing material" if not ids else "ambiguous or unused material",
                ]
            )
            dropped_mats.append(name)
            continue
        game = {k: v for k, v in spec.items() if k != "tags"}
        spec["binding"] = {"index": ids[0]}
        game["target"] = name
        for i in ids:
            _merge_extras(mats[i], game, spec.get("tags") or [])
        matched_mats[name] = spec
    log(
        f"rig: nodes matched={len(matched_nodes)} dropped={len(dropped_nodes)}"
        + (f" ({', '.join(dropped_nodes[:8])})" if dropped_nodes else "")
        + f"; materials matched={len(matched_mats)} dropped={len(dropped_mats)}"
        + (f" ({', '.join(dropped_mats[:8])})" if dropped_mats else "")
        + f"; source space={rig['source_space']}"
    )

    report["bound"] = totals(matched_nodes, matched_mats)
    emitters = {i for i in used if any(mats[i].get("emissiveFactor", []))}
    assigned = set()
    for name, item in matched_mats.items():
        i = item["binding"]["index"]
        if item.get("light") or "emissive" in item["tags"]:
            assigned.add(i)
            if i not in emitters and not item.get("light", {}).get("color"):
                issues.append([name, "no emitter or explicit light color"])
    for item in matched_nodes.values():
        if item.get("light"):
            stack = [item["binding"]["index"]]
            while stack:
                node = gltf["nodes"][stack.pop()]
                stack.extend(node.get("children", []))
                if "mesh" in node:
                    assigned.update(
                        p["material"] for p in gltf["meshes"][node["mesh"]]["primitives"] if "material" in p
                    )
    report["unclassified_emitters"] = [mats[i].get("name") for i in sorted(emitters - assigned)]
    report["excluded_emitters"] = [
        k
        for k in report["unclassified_emitters"]
        if report["emission"].get(k) == "declared static or excluded"
    ]
    report["passive_emitters"] = [
        k for k in report["unclassified_emitters"] if report["emission"].get(k) == "passive candidate"
    ]
    report["unclassified_emitters"] = [
        k
        for k in report["unclassified_emitters"]
        if k not in report["passive_emitters"] and k not in report["excluded_emitters"]
    ]
    report["emitter_materials"] = len(emitters)
    report["dropped"] = {"nodes": dropped_nodes, "materials": dropped_mats}
    for item in report.get("inventory", []):
        if not isinstance(item, dict):
            continue
        keys = item.get("targets", [])
        if not isinstance(keys, list):
            continue
        bound = matched_nodes if item.get("kind") != "material" else matched_mats
        action = item.get("action")
        hits = 0
        for key in set(k for k in keys if isinstance(k, str)):
            v = bound.get(key, {})
            if action == "static":
                if v.get("motion") or v.get("light") or "paintable" in v.get("tags", []):
                    issues.append([key, "control on expected static part"])
                hits += 1
                continue
            if (
                item.get("parent")
                and v
                and "path" in v["binding"]
                and v["binding"]["path"].rpartition("/")[0] != item["parent"]
                and not (item["parent"] == "root" and "/" not in v["binding"]["path"])
            ):
                issues.append([key, "unexpected attachment parent"])
            if (
                item.get("group")
                and v.get("light")
                and v["light"].get("group") != item["group"]
                and not any(
                    n.get("target") == key and n.get("status") == "inventory mismatch"
                    for n in report.get("light_groups", [])
                )
            ):
                issues.append([key, "unexpected light group"])
            if (
                action
                and action == v.get("motion", {}).get("type")
                or action == "paint"
                and "paintable" in v.get("tags", [])
                or action in ("light", "blink", "toggle")
                and "light" in v
                and (action == "light" or action == v["light"]["mode"])
            ):
                hits += 1
        if hits != item.get("count", len(keys)) or not hits or item.get("uncertain"):
            issues.append([str(item.get("role", "unknown")), f"review inventory ({hits} targets)"])
    if raw_rig.get("steering") is True and not report.get("steering"):
        issues.append(["steering", "no verified wheel plane and paired front axle"])
    if rest and matched_nodes:
        from .clearance import hinge_travel

        hinge_travel(gltf, rest[0][1], paths, matched_nodes, report)
    if not matched_nodes and not matched_mats:
        return None
    asset = gltf.setdefault("asset", {"version": "2.0"})
    aex = asset.get("extras")
    if not isinstance(aex, dict):
        aex = {}
    aex["sculta_rig_version"] = RIG_VERSION
    asset["extras"] = aex
    if dry_run:
        return {"nodes": matched_nodes, "materials": matched_mats}
    try:
        write_glb(glb_path, gltf, rest)
        if read_glb(glb_path) != (gltf, rest):
            raise ValueError("Rig write failed round trip")
    except Exception as e:  # noqa: BLE001
        log(f"rig: cannot write GLB ({type(e).__name__}: {e})")
        return None
    out = {
        "version": RIG_VERSION,
        "space": "gltf_y_up",
        "nodes": matched_nodes,
        "materials": matched_mats,
    }
    if rig_json_path:
        tmp = rig_json_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f, indent=2)
        os.replace(tmp, rig_json_path)
    return out


def check_pose(g, binary, root, name, motion, report):
    """Measure in target-local space. Bounds are a diagnostic, never an inferred pivot."""
    import numpy as np

    from .connectivity import _accessor, _node_matrix, _transform

    axis = np.array(_axis_vector(motion["axis"]))
    stack = [(root, np.eye(4))]
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    while stack:
        i, transform = stack.pop()
        node = g["nodes"][i]
        for c in node.get("children", []):
            stack.append((c, transform @ _node_matrix(g["nodes"][c])))
        if "mesh" not in node:
            continue
        for p in g["meshes"][node["mesh"]]["primitives"]:
            pts = _transform(_accessor(g, binary, p["attributes"]["POSITION"]), transform)
            lo, hi = np.minimum(lo, pts.min(0)), np.maximum(hi, pts.max(0))
    if not np.isfinite(lo).all():
        report["issues"].append([name, "no moving geometry"])
        return
    center = (hi + lo) / 2 - np.asarray(motion.get("pivot", [0, 0, 0]))
    distance = float(np.linalg.norm(np.cross(axis, center)))
    report.setdefault("poses", {})[name] = dict(
        axis=axis.tolist(), center_offset=distance, extent=(hi - lo).tolist()
    )
    if motion["type"] == "spin" and distance > 0.05 * np.linalg.norm(hi - lo):
        from .rig_checks import clock_pair

        extent = float(np.linalg.norm(hi - lo))
        pivot = np.asarray(motion.get("pivot", [0, 0, 0]), dtype=float)
        near_mount = False
        if extent > 0:
            pad = 0.02 * extent
            local_lo = lo - pivot
            local_hi = hi - pivot
            inside = np.all(local_lo <= pad) and np.all(local_hi >= -pad)
            radial = np.abs(axis) < 1e-5
            axis_crosses = (not radial.any()) or (
                np.all(local_lo[radial] <= pad) and np.all(local_hi[radial] >= -pad)
            )
            near_mount = bool(inside and axis_crosses)
        if name in report.get("swivels", {}):
            report["poses"][name]["offset_reason"] = "caster trail"
        elif clock_pair(g, root, name, axis, lo, hi):
            report["poses"][name]["offset_reason"] = "coaxial clock hands"
        elif near_mount:
            report["poses"][name]["offset_reason"] = "intentional pivot offset"
        else:
            report["issues"].append(
                [name, f"check off-axis spin center ({distance:.4f} from bounds center)"]
            )
    if motion["type"] == "hinge" and distance > 0.55 * np.linalg.norm(hi - lo):
        report["issues"].append([name, "check remote hinge origin"])
