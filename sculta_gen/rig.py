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
from typing import Callable

RIG_VERSION = 1
GLB_MAGIC = 0x46546C67
CHUNK_JSON = 0x4E4F534A
FENCE = chr(96) * 3
_BLOCK_RE = re.compile(re.escape(FENCE) + r"[ \t]*([A-Za-z0-9_-]*)[ \t]*\n(.*?)" + re.escape(FENCE), re.S)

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
        except (TypeError, ValueError):
            return None
        if all(math.isfinite(c) for c in v) and any(abs(c) > 1e-12 for c in v):
            return v
    return None


def _canonical_axis(v: tuple[float, float, float]):
    """Return ("x"|"y"|"z", sign) if v is axis-aligned, else the normalized vector."""
    n = math.sqrt(sum(c * c for c in v))
    u = tuple(c / n for c in v)
    for i, name in enumerate(AXES):
        if abs(abs(u[i]) - 1.0) < 1e-6:
            return name, (1.0 if u[i] > 0 else -1.0)
    return [round(c, 6) for c in u], 1.0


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
        out.update({"min": lo, "max": hi, "unit": "deg" if mtype == "hinge" else "m",
                    "default": dflt if dflt is not None else min(max(0.0, lo), hi)})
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
    chunks = []
    off = 12
    end = min(length, len(data))
    while off + 8 <= end:
        clen, ctype = struct.unpack_from("<II", data, off)
        chunks.append((ctype, data[off + 8: off + 8 + clen]))
        off += 8 + clen
    if not chunks or chunks[0][0] != CHUNK_JSON:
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
        except (TypeError, ValueError):
            return None
    return None


def _norm_light(v) -> dict | None:
    if not isinstance(v, dict):
        return None
    out: dict = {}
    if isinstance(v.get("role"), str):
        out["role"] = v["role"][:40]
    c = _hex_color(v.get("color"))
    if c:
        out["color"] = c
    try:
        if v.get("intensity") is not None:
            out["intensity"] = max(0.0, float(v["intensity"]))
    except (TypeError, ValueError):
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
    return {"version": RIG_VERSION, "space": "gltf_y_up", "source_space": space, "nodes": nodes, "materials": mats}


def _pick_node_indices(gltf: dict, name: str) -> list[int]:
    """Nodes called name. A group and its mesh child can share a name: prefer the group(s)."""
    nodes = gltf.get("nodes") or []
    idx = [i for i, n in enumerate(nodes) if n.get("name") == name]
    groups = [i for i in idx if nodes[i].get("children")]
    return groups or idx


def _merge_extras(obj: dict, game: dict, tags: list[str]) -> None:
    extras = obj.get("extras")
    if not isinstance(extras, dict):
        extras = {}
    extras["game"] = game
    if tags:
        prev = extras.get("tags") if isinstance(extras.get("tags"), list) else []
        extras["tags"] = prev + [t for t in tags if t not in prev]
    obj["extras"] = extras


def apply_rig_to_glb(glb_path: str, raw_rig: dict | None, rig_json_path: str | None = None,
                     log: Callable[[str], None] | None = None) -> dict | None:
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
    matched_nodes: dict = {}
    dropped_nodes: list[str] = []
    for name, spec in rig["nodes"].items():
        ids = _pick_node_indices(gltf, name)
        if not ids:
            dropped_nodes.append(name)
            continue
        game = {k: v for k, v in spec.items() if k != "tags"}
        game["space"] = "gltf_y_up"
        for i in ids:
            _merge_extras(gltf["nodes"][i], game, spec.get("tags") or [])
        matched_nodes[name] = spec
    matched_mats: dict = {}
    dropped_mats: list[str] = []
    mats = gltf.get("materials") or []
    for name, spec in rig["materials"].items():
        ids = [i for i, m in enumerate(mats) if m.get("name") == name]
        if not ids:
            dropped_mats.append(name)
            continue
        game = {k: v for k, v in spec.items() if k != "tags"}
        for i in ids:
            _merge_extras(mats[i], game, spec.get("tags") or [])
        matched_mats[name] = spec
    log(f"rig: nodes matched={len(matched_nodes)} dropped={len(dropped_nodes)}"
        + (f" ({', '.join(dropped_nodes[:8])})" if dropped_nodes else "")
        + f"; materials matched={len(matched_mats)} dropped={len(dropped_mats)}"
        + (f" ({', '.join(dropped_mats[:8])})" if dropped_mats else "")
        + f"; source space={rig['source_space']}")
    if not matched_nodes and not matched_mats:
        return None
    asset = gltf.setdefault("asset", {"version": "2.0"})
    aex = asset.get("extras")
    if not isinstance(aex, dict):
        aex = {}
    aex["sculta_rig_version"] = RIG_VERSION
    asset["extras"] = aex
    try:
        write_glb(glb_path, gltf, rest)
    except Exception as e:  # noqa: BLE001
        log(f"rig: cannot write GLB ({type(e).__name__}: {e})")
        return None
    out = {"version": RIG_VERSION, "space": "gltf_y_up", "nodes": matched_nodes, "materials": matched_mats}
    if rig_json_path:
        tmp = rig_json_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f, indent=2)
        os.replace(tmp, rig_json_path)
    return out
