"""Inspect the actual GLB. Never rebuild a scene from flattened render objects."""

import hashlib
import json
import shutil
from collections import Counter
from pathlib import Path

import numpy as np

from .connectivity import _accessor, _node_matrix
from .rig import read_glb, write_glb

DEFAULTS = dict(
    cleanup=True,
    polish_materials=True,
    studio_render=True,
    bevel=False,
    smooth_by_angle=False,
    weighted_normals=False,
)


def options(values=None):
    out = {**DEFAULTS, **(values or {})}
    if set(out) != set(DEFAULTS) or any(type(v) is not bool for v in out.values()):
        raise ValueError("Invalid postprocessing options")
    return out


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def instances(g):
    nodes = g.get("nodes", [])
    children = {c for n in nodes for c in n.get("children", [])}
    roots = (
        g["scenes"][g.get("scene", 0)].get("nodes", [])
        if g.get("scenes")
        else [i for i in range(len(nodes)) if i not in children]
    )
    stack = [(i, np.eye(4)) for i in roots]
    seen = set()
    while stack:
        i, parent = stack.pop()
        if i in seen:
            raise ValueError("Repeated node in scene")
        seen.add(i)
        n = nodes[i]
        world = parent @ _node_matrix(n)
        if not np.isfinite(world).all():
            raise ValueError("Invalid transform")
        if "mesh" in n:
            yield n["mesh"], world
        stack.extend((j, world) for j in n.get("children", []))


def geometry(g, binary, p):
    if p.get("mode", 4) != 4 or p.get("extensions") or p.get("targets"):
        raise ValueError("Unsupported primitive")

    def get(i):
        if "sparse" in g["accessors"][i]:
            raise ValueError("Unsupported sparse accessor")
        return _accessor(g, binary, i)

    v = get(p["attributes"]["POSITION"])
    ix = get(p["indices"]) if "indices" in p else np.arange(len(v))
    if not len(ix) or ix.min() < 0 or ix.max() >= len(v) or not np.isfinite(v).all():
        raise ValueError("Invalid positions or indices")
    return v, ix.reshape(-1, 3)


def triangle_cost(path):
    """Count rendered triangles per mesh, including each active instance."""
    g, _ = read_glb(str(path))
    uses = Counter(i for i, _ in instances(g))
    costs = []
    labels = {}
    for node in g.get("nodes", []):
        if "mesh" in node and node.get("name"):
            labels.setdefault(node["mesh"], node["name"])
    for i, count in uses.items():
        mesh = g["meshes"][i]
        faces = 0
        for primitive in mesh["primitives"]:
            if primitive.get("mode", 4) != 4:
                return None
            accessor = primitive.get("indices", primitive["attributes"]["POSITION"])
            faces += g["accessors"][accessor]["count"] // 3
        name = mesh.get("name") or labels.get(i, str(i))
        costs.append(dict(mesh=name[:100], instances=count, triangles=faces * count))
    costs.sort(key=lambda c: -c["triangles"])
    return dict(triangles=sum(c["triangles"] for c in costs), largest=costs[:8])


def measure(path):
    g, chunks = read_glb(str(path))
    uses = Counter(i for i, _ in instances(g))
    faces, verts = [], []
    for m in g.get("meshes", []):
        f = v = 0
        for p in m["primitives"]:
            pos, tri = geometry(g, chunks[0][1], p)
            f += len(tri)
            v += len(pos)
        faces.append(f)
        verts.append(v)
    return dict(
        sha256=digest(path),
        bytes=Path(path).stat().st_size,
        binary_bytes=sum(len(b) for _, b in chunks),
        nodes=len(g.get("nodes", [])),
        meshes=len(faces),
        instances=sum(uses.values()),
        vertices=sum(verts),
        stored_triangles=sum(faces),
        triangles=sum(faces[i] * n for i, n in uses.items()),
        accessors=len(g.get("accessors", [])),
        buffers=len(g.get("bufferViews", [])),
        extras_bytes=sum(
            len(json.dumps(o["extras"]).encode())
            for k in ("nodes", "meshes", "materials")
            for o in g.get(k, [])
            if "extras" in o
        ),
    )


def annotate_inspect(stats, path):
    """Fill GLB-derived counts. Missing inspection stays missing; never coerce it to zero."""
    out = dict(stats or {})
    try:
        measured = measure(path)
    except Exception as exc:  # noqa: BLE001
        out["measure_error"] = str(exc)[:300]
        return out
    out["scene_triangles"] = measured["triangles"]
    out["stored_triangles"] = measured["stored_triangles"]
    out["meshes"] = measured["meshes"]
    if not isinstance(out.get("instances"), int):
        out["instances"] = measured["instances"]
    if not isinstance(out.get("vertices"), int):
        out["vertices"] = measured["vertices"]
    if not isinstance(out.get("glb_bytes"), int):
        out["glb_bytes"] = measured["bytes"]
    if not isinstance(out.get("glb_nodes"), int):
        out["glb_nodes"] = measured["nodes"]
    return out


def repair_changes(src, dst):
    """Conservative repair contract. Permit index-only edits on unannotated geometry."""
    a, ab = read_glb(src)
    b, bb = read_glb(dst)
    errors = [
        k
        for k in sorted(a.keys() | b.keys())
        if k not in ("meshes", "buffers", "bufferViews", "accessors") and a.get(k) != b.get(k)
    ]
    if a.get("meshes") != b.get("meshes"):
        errors.append("mesh sharing, attributes, surfaces or materials")
    if a.get("buffers") != b.get("buffers") or a.get("bufferViews") != b.get("bufferViews"):
        errors.append("buffer sharing or ownership")
    if len(ab) != 1 or len(bb) != 1 or len(a["accessors"]) != len(b["accessors"]):
        return errors + ["buffer layout"]
    mutable = {
        p["indices"]
        for m in a["meshes"]
        for p in m["primitives"]
        if "indices" in p and not m.get("extras") and not p.get("extras")
    }
    mutable -= {i for m in a["meshes"] for p in m["primitives"] for i in p["attributes"].values()}
    mutable -= {
        p.get("indices") for m in a["meshes"] for p in m["primitives"] if m.get("extras") or p.get("extras")
    }
    remaining = bytearray(ab[0][1])
    for i, (x, y) in enumerate(zip(a["accessors"], b["accessors"])):
        if i in mutable and x == y:
            view = a["bufferViews"][x["bufferView"]]
            start = view.get("byteOffset", 0) + x.get("byteOffset", 0)
            end = start + x["count"] * {5121: 1, 5123: 2, 5125: 4}[x["componentType"]]
            if end > len(remaining) or "byteStride" in view or x["type"] != "SCALAR":
                return errors + ["unsupported index storage"]
            remaining[start:end] = bb[0][1][start:end]
        if any(x.get(k) != y.get(k) for k in x.keys() | y.keys()):
            return errors + ["accessor layout"]
        if i not in mutable and not np.array_equal(_accessor(a, ab[0][1], i), _accessor(b, bb[0][1], i)):
            return errors + ["geometry or annotated faces"]
    if remaining != bb[0][1]:
        return errors + ["non-index buffer changes"]
    for m in b["meshes"]:
        for p in m["primitives"]:
            _, tri = geometry(b, bb[0][1], p)
            if "indices" in p and p["indices"] in mutable:
                old = geometry(a, ab[0][1], p)[1]
                if not np.array_equal(np.sort(old, axis=1), np.sort(tri, axis=1)):
                    return errors + ["face coverage"]
    return errors


def polish(mat, stats):
    name = mat.get("name", "")
    n = name.lower()
    p = mat.get("pbrMetallicRoughness", {})
    rough = p.get("roughnessFactor", 1)
    if any(mat.get("emissiveFactor", [])):
        stats["emissive"].append(name)
        return
    if "KHR_materials_unlit" in mat.get("extensions", {}):
        return
    if any(s in n for s in ("glass", "glazing", "windscreen", "windshield")):
        ext = mat.setdefault("extensions", {})
        ext.setdefault("KHR_materials_ior", {"ior": 1.48})
        ext.setdefault("KHR_materials_transmission", {"transmissionFactor": 0.65})
        p["roughnessFactor"] = min(0.08, rough)
        mat.setdefault("doubleSided", True)
        kind = "glass"
    elif n.startswith("paint") or n.endswith("_paint"):
        mat.setdefault("extensions", {}).setdefault(
            "KHR_materials_clearcoat", {"clearcoatFactor": 0.45, "clearcoatRoughnessFactor": 0.12}
        )
        kind = "paint"
    elif any(s in n for s in ("tire", "tyre", "rubber")):
        p.update(metallicFactor=0, roughnessFactor=max(0.72, rough))
        kind = "rubber"
    elif p.get("metallicFactor", 1) >= 0.7 and rough >= 0.05:
        p["roughnessFactor"] = max(0.12, min(0.55, rough))
        kind = "metal"
    else:
        return
    mat["pbrMetallicRoughness"] = p
    stats[kind].append(name)


def prepare(src, dst, opts):
    g, chunks = read_glb(src)
    stats = {k: [] for k in ("glass", "paint", "rubber", "metal", "emissive")}
    before = measure(src)
    stats.update(
        before=before,
        meshes=before["meshes"],
        triangles_before=before["triangles"],
        stored_triangles_before=before["stored_triangles"],
        merged_verts=0,
        beveled=0,
        skipped=Counter(),
        normals=0,
    )
    if opts["polish_materials"]:
        for m in g.get("materials", []):
            polish(m, stats)
            for k in m.get("extensions", {}):
                if k not in g.setdefault("extensionsUsed", []):
                    g["extensionsUsed"].append(k)
    if chunks and any(opts[k] for k in ("cleanup", "bevel", "smooth_by_angle", "weighted_normals")):
        edit_meshes(g, chunks, opts, stats)
    if g == read_glb(src)[0]:
        shutil.copyfile(src, dst)
    else:
        write_glb(dst, g, chunks)
    after = measure(dst)
    stats.update(
        after=after,
        triangles_after=after["triangles"],
        stored_triangles_after=after["stored_triangles"],
        bevel_skipped=sum(stats["skipped"].values()),
    )
    if after["triangles"] > before["triangles"] + stats.get("added", 0):
        raise ValueError("Unexpected triangle growth")
    extras_growth = max(0, after["extras_bytes"] - before["extras_bytes"])
    if after["bytes"] > before["bytes"] + 1024 + extras_growth + 512 * len(g.get("materials", [])) + stats.get(
        "extra_bytes", 0
    ):
        raise ValueError("Unexpected byte growth")
    return stats


def chamfer_box(v, tri, transforms):
    """Only proven closed, flat cuboids. One cut per edge, twelve edges and eight corners."""
    from itertools import product

    lo, hi = v.min(0), v.max(0)
    size = hi - lo
    if len(tri) != 12 or size.min() <= 0 or len(np.unique(v[tri.ravel()], axis=0)) != 8:
        return None
    if not ((v == lo) | (v == hi)).all():
        return None
    for t in transforms:
        s = np.linalg.svd(t[:3, :3], compute_uv=False)
        if s.min() * size.min() < 0.05 or size.min() * s.min() < 0.06 * size.max() * s.max():
            return None
    center = (hi + lo) / 2
    a, b, c = v[tri].transpose(1, 0, 2)
    normals = np.cross(b - a, c - a)
    if np.any((normals != 0).sum(1) != 1) or np.any(((a - center) * normals).sum(1) <= 0):
        return None
    # Each edge must be paired and oppositely wound. A count of two triangles
    # per plane alone would allow an open box with overlapping half faces.
    edges = Counter((tuple(v[i]), tuple(v[j])) for face in tri for i, j in zip(face, np.roll(face, -1)))
    if any(count != 1 or edges[(j, i)] != 1 for (i, j), count in edges.items()):
        return None
    faces = []
    width = min(0.015, 0.025 * float(size.min()))
    half = size / 2 - width
    for signs in product((-1, 0, 1), repeat=3):
        normal = np.array(signs, float)
        axes = np.flatnonzero(normal)
        if not len(axes):
            continue
        if len(axes) == 1 and sum(np.all(np.sign(normals) == normal, axis=1)) != 2:
            return None
        pts = []
        for corner in product(*[(s,) if s else (-1, 1) for s in signs]):
            for axis in axes:
                pts.append(center + half * corner + np.eye(3)[axis] * width * normal[axis])
        offset = pts - np.mean(pts, axis=0)
        order = np.argsort(np.arctan2(offset @ np.cross(normal, offset[0]), offset @ offset[0]))
        for j in range(1, len(order) - 1):
            faces.extend(pts[order[k]] for k in (0, j, j + 1))
    return np.asarray(faces, dtype="<f4")


def annotation_kind(mesh, prim):
    extras = mesh.get("extras") or {}
    pextras = prim.get("extras") or {}
    if not extras and not pextras:
        return "none"
    if set(extras) - {"sculta_surfaces"} or set(pextras) - {"sculta_tri_surfaces", "quad_tris"}:
        return "unsupported"
    surfaces = extras.get("sculta_surfaces")
    if not isinstance(surfaces, list) or not surfaces:
        return "unsupported"
    if any(not isinstance(s, dict) or s.get("k") != "plane" or "n" not in s or "o" not in s for s in surfaces):
        return "unsupported"
    return "planes"


def rebuild_plane_surfaces(verts):
    """Regenerate plane records for an unindexed chamfered box."""
    verts = np.asarray(verts, dtype=float)
    if len(verts) % 3:
        return None
    surfaces, codes = [], []
    for i in range(0, len(verts), 3):
        pts = verts[i : i + 3]
        normal = np.cross(pts[1] - pts[0], pts[2] - pts[0])
        length = float(np.linalg.norm(normal))
        if length < 1e-14:
            return None
        normal = normal / length
        found, sense = None, 1
        for idx, surf in enumerate(surfaces):
            sn = np.asarray(surf["n"], dtype=float)
            so = np.asarray(surf["o"], dtype=float)
            if abs(abs(float(np.dot(sn, normal))) - 1) < 1e-4 and abs(float(np.dot(sn, pts[0] - so))) < 1e-4:
                found = idx
                sense = 1 if float(np.dot(sn, normal)) > 0 else -1
                break
        if found is None:
            axis = np.eye(3)[int(np.argmin(np.abs(normal)))]
            tangent = np.cross(normal, axis)
            tangent /= np.linalg.norm(tangent)
            surfaces.append(dict(k="plane", n=normal.tolist(), o=pts[0].tolist(), x=tangent.tolist()))
            found, sense = len(surfaces) - 1, 1
        codes.append(sense * (found + 1))
    rle = []
    for code in codes:
        if rle and rle[-1][1] == code:
            rle[-1][0] += 1
        else:
            rle.append([1, code])
    return surfaces, rle


def edit_meshes(g, chunks, opts, stats):
    binary = bytearray(chunks[0][1])
    uses = {}
    for i, t in instances(g):
        uses.setdefault(i, []).append(t)
    budget = min(50000, max(32, stats["triangles_before"] // 4))

    def append(data, position=False):
        data = np.asarray(data, dtype="<f4")
        view = dict(buffer=0, byteOffset=len(binary), byteLength=data.nbytes, target=34962)
        acc = dict(bufferView=len(g["bufferViews"]), componentType=5126, count=len(data), type="VEC3")
        if position:
            acc.update(min=data.min(0).tolist(), max=data.max(0).tolist())
        g["bufferViews"].append(view)
        g["accessors"].append(acc)
        binary.extend(data.tobytes())
        stats["extra_bytes"] = stats.get("extra_bytes", 0) + data.nbytes + 512
        return len(g["accessors"]) - 1

    for i, mesh in enumerate(g.get("meshes", [])):
        for p in mesh["primitives"]:
            attrs = p["attributes"]
            smooth = opts["smooth_by_angle"] or opts["weighted_normals"]
            if not (smooth or opts["bevel"] or (opts["cleanup"] and "NORMAL" not in attrs)):
                continue
            if set(attrs) - {"POSITION", "NORMAL"} or i not in uses or p.get("extensions") or p.get("targets"):
                stats["skipped"]["complex attributes or unused"] += 1
                continue
            v, tri = geometry(g, chunks[0][1], p)
            beveled = False
            if opts["bevel"]:
                mat = g["materials"][p["material"]] if "material" in p else {}
                growth = 32 * len(uses[i])
                reason = None
                kind = annotation_kind(mesh, p)
                if kind == "unsupported" or len(mesh["primitives"]) != 1:
                    reason = "surface or material boundaries"
                elif (
                    mat.get("alphaMode", "OPAQUE") != "OPAQUE"
                    or "glass" in mat.get("name", "").lower()
                    or "KHR_materials_transmission" in mat.get("extensions", {})
                ):
                    reason = "transparent"
                elif growth > budget:
                    reason = "scene budget"
                elif "NORMAL" in attrs and np.any(
                    (np.abs(_accessor(g, chunks[0][1], attrs["NORMAL"])) > 0.001).sum(1) != 1
                ):
                    reason = "authored smooth"
                else:
                    new = chamfer_box(v, tri, uses[i])
                    rebuilt = rebuild_plane_surfaces(new) if new is not None and kind == "planes" else None
                    if new is None:
                        reason = "not a large flat box"
                    elif kind == "planes" and rebuilt is None:
                        reason = "surface remap failed"
                    else:
                        v = new
                        tri = np.arange(len(v)).reshape(-1, 3)
                        attrs["POSITION"] = append(v, True)
                        p.pop("indices", None)
                        if rebuilt is not None:
                            mesh["extras"] = {"sculta_surfaces": rebuilt[0]}
                            p["extras"] = {"sculta_tri_surfaces": rebuilt[1]}
                            stats["surfaces_remapped"] = stats.get("surfaces_remapped", 0) + 1
                        stats["beveled"] += 1
                        stats["added"] = stats.get("added", 0) + growth
                        budget -= growth
                        beveled = True
                if reason:
                    stats["skipped"][reason] += 1
            if not beveled and not smooth and "NORMAL" in attrs:
                continue
            a, b, c = v[tri].transpose(1, 0, 2)
            normals = np.cross(b - a, c - a)
            length = np.linalg.norm(normals, axis=1, keepdims=True)
            if np.any(length < 1e-14):
                stats["skipped"]["degenerate"] += 1
                continue
            unit = normals / length
            sums = np.zeros_like(v)
            np.add.at(sums, tri.ravel(), np.repeat(normals if opts["weighted_normals"] else unit, 3, axis=0))
            if opts["smooth_by_angle"]:
                _, ids = np.unique(v, axis=0, return_inverse=True)
                ids = ids.ravel()
                total = np.zeros_like(sums)
                np.add.at(total, ids, sums)
                sums = total[ids]
            mag = np.linalg.norm(sums, axis=1, keepdims=True)
            result = sums / np.maximum(mag, 1e-20)
            if (mag == 0).any() or np.any((result[tri] * unit[:, None]).sum(2) < np.cos(np.radians(37))):
                if not beveled:
                    stats["skipped"]["hard edge or unused vertex"] += 1
                    continue
                result = np.repeat(unit, 3, axis=0)
            old_normals = None if beveled or "NORMAL" not in attrs else _accessor(g, chunks[0][1], attrs["NORMAL"])
            if old_normals is None or old_normals.shape != result.shape or not np.allclose(result, old_normals):
                attrs["NORMAL"] = append(result)
                stats["normals"] += 1
    if len(binary) != len(chunks[0][1]):
        chunks[0] = (chunks[0][0], bytes(binary))
        g["buffers"][0]["byteLength"] = len(binary)
