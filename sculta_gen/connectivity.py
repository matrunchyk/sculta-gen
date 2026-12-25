"""Disconnected / floating part detector for compiled sculta GLB scenes.

Pure Python + numpy. The GLB is parsed directly (JSON + BIN chunks), the scene graph is walked
with parent -> child transforms composed, and every mesh node (including inst() copies and parts
under group()/pivot() hierarchies) gets world-space surface samples: vertices, triangle centroids
and edge midpoints. Two parts are connected when their AABBs come within eps and the minimum
distance between their surfaces is <= eps (point-to-triangle distance, so a small part resting in
the middle of a large face is still detected as touching). Connected components come from
Union-Find; the main component is the one with the largest total AABB volume. Parts in every other
component are reported as floating, with the nearest main-component part, the approximate gap and
the part center in both glTF Y-up and Sculta Z-up coordinates.
"""
from __future__ import annotations

import json
import math
import struct

import numpy as np

GLB_MAGIC = 0x46546C67
CHUNK_JSON = 0x4E4F534A
CHUNK_BIN = 0x004E4942

_COMPONENT = {5120: ("i1", 1), 5121: ("u1", 1), 5122: ("i2", 2), 5123: ("u2", 2), 5125: ("u4", 4), 5126: ("f4", 4)}
_NCOMP = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}

MAX_POINTS = 2000
MAX_TRIANGLES = 3000
MAX_REPORT = 15


# ------------------------------------------------------------------ GLB reading
def _read_glb(path: str) -> tuple[dict, bytes]:
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 20:
        raise ValueError("GLB too short")
    magic, version, length = struct.unpack_from("<III", data, 0)
    if magic != GLB_MAGIC or version != 2:
        raise ValueError("not a glTF 2.0 GLB")
    gltf, binary = None, b""
    off = 12
    end = min(length, len(data))
    while off + 8 <= end:
        clen, ctype = struct.unpack_from("<II", data, off)
        payload = data[off + 8: off + 8 + clen]
        if ctype == CHUNK_JSON and gltf is None:
            gltf = json.loads(payload.decode("utf-8"))
        elif ctype == CHUNK_BIN and not binary:
            binary = payload
        off += 8 + clen
    if gltf is None:
        raise ValueError("GLB has no JSON chunk")
    return gltf, binary


def _accessor(gltf: dict, binary: bytes, index: int) -> np.ndarray:
    acc = gltf["accessors"][index]
    n = _NCOMP[acc["type"]]
    fmt, size = _COMPONENT[acc["componentType"]]
    count = acc["count"]
    if "bufferView" not in acc:
        return np.zeros((count, n), dtype=np.float64)
    bv = gltf["bufferViews"][acc["bufferView"]]
    start = bv.get("byteOffset", 0) + acc.get("byteOffset", 0)
    stride = bv.get("byteStride") or size * n
    dtype = np.dtype("<" + fmt)
    if stride == size * n:
        arr = np.frombuffer(binary, dtype=dtype, count=count * n, offset=start).reshape(count, n)
    else:
        raw = np.frombuffer(binary, dtype=np.uint8, count=stride * (count - 1) + size * n, offset=start)
        idx = (np.arange(count)[:, None] * stride) + (np.arange(n)[None, :] * size)
        arr = np.frombuffer(raw[idx].tobytes(), dtype=dtype).reshape(count, n)
    return arr.astype(np.float64) if fmt == "f4" else arr.astype(np.int64)


# ------------------------------------------------------------------ transforms
def _node_matrix(node: dict) -> np.ndarray:
    if "matrix" in node:
        return np.array(node["matrix"], dtype=np.float64).reshape(4, 4).T  # glTF stores column-major
    m = np.eye(4)
    if "rotation" in node:
        x, y, z, w = (float(v) for v in node["rotation"])
        nrm = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
        x, y, z, w = x / nrm, y / nrm, z / nrm, w / nrm
        m[:3, :3] = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ])
    if "scale" in node:
        m[:3, :3] = m[:3, :3] @ np.diag([float(s) for s in node["scale"]])
    if "translation" in node:
        m[:3, 3] = [float(v) for v in node["translation"]]
    return m


def _transform(points: np.ndarray, m: np.ndarray) -> np.ndarray:
    return points @ m[:3, :3].T + m[:3, 3]


# ------------------------------------------------------------------ scene parts
class _Part:
    __slots__ = ("name", "points", "tris", "bmin", "bmax", "nverts")

    def __init__(self, name, points, tris, nverts):
        self.name = name
        self.points = points
        self.tris = tris
        self.nverts = nverts
        self.bmin = points.min(axis=0)
        self.bmax = points.max(axis=0)

    @property
    def volume(self) -> float:
        d = np.maximum(self.bmax - self.bmin, 1e-6)
        return float(d[0] * d[1] * d[2])

    @property
    def center(self) -> np.ndarray:
        return (self.bmin + self.bmax) / 2.0


def _subsample(n: int, limit: int) -> np.ndarray:
    if n <= limit:
        return np.arange(n)
    return np.unique(np.linspace(0, n - 1, limit).astype(np.int64))


def _collect_parts(gltf: dict, binary: bytes) -> list[_Part]:
    nodes = gltf.get("nodes") or []
    meshes = gltf.get("meshes") or []
    scenes = gltf.get("scenes") or []
    roots: list[int] = []
    if scenes:
        si = gltf.get("scene", 0) or 0
        for sc in ([scenes[si]] if 0 <= si < len(scenes) else scenes):
            roots.extend(sc.get("nodes") or [])
    if not roots:
        child = {c for n in nodes for c in (n.get("children") or [])}
        roots = [i for i in range(len(nodes)) if i not in child]

    parts: list[_Part] = []
    seen: set[int] = set()

    def walk(i: int, parent: np.ndarray, depth: int) -> None:
        if i in seen or depth > 256 or not (0 <= i < len(nodes)):
            return
        seen.add(i)
        node = nodes[i]
        world = parent @ _node_matrix(node)
        if "mesh" in node and 0 <= node["mesh"] < len(meshes):
            verts_all, tris_all = [], []
            base = 0
            for prim in meshes[node["mesh"]].get("primitives") or []:
                pos_idx = (prim.get("attributes") or {}).get("POSITION")
                if pos_idx is None:
                    continue
                v = _accessor(gltf, binary, pos_idx)[:, :3]
                if "indices" in prim:
                    ind = _accessor(gltf, binary, prim["indices"]).reshape(-1)
                else:
                    ind = np.arange(len(v))
                mode = prim.get("mode", 4)
                if mode == 4 and len(ind) >= 3:
                    t = ind[: len(ind) - len(ind) % 3].reshape(-1, 3)
                elif mode == 5 and len(ind) >= 3:  # triangle strip
                    t = np.array([[ind[k], ind[k + 1], ind[k + 2]] for k in range(len(ind) - 2)], dtype=np.int64)
                elif mode == 6 and len(ind) >= 3:  # triangle fan
                    t = np.array([[ind[0], ind[k], ind[k + 1]] for k in range(1, len(ind) - 1)], dtype=np.int64)
                else:
                    t = np.zeros((0, 3), dtype=np.int64)
                verts_all.append(v)
                tris_all.append(t.astype(np.int64) + base)
                base += len(v)
            if verts_all:
                v = _transform(np.vstack(verts_all), world)
                t = np.vstack(tris_all) if tris_all else np.zeros((0, 3), dtype=np.int64)
                if len(v):
                    parts.append(_make_part(node.get("name") or meshes[node["mesh"]].get("name") or f"node_{i}", v, t))
        for c in node.get("children") or []:
            walk(c, world, depth + 1)

    for r in roots:
        walk(r, np.eye(4), 0)
    return parts


def _make_part(name: str, v: np.ndarray, t: np.ndarray) -> _Part:
    samples = [v[_subsample(len(v), MAX_POINTS)]]
    tris = np.zeros((0, 3, 3))
    if len(t):
        t = t[_subsample(len(t), MAX_TRIANGLES)]
        t = t[(t < len(v)).all(axis=1)]
        tris = v[t]
        if len(tris):
            samples.append(tris.mean(axis=1))
            mids = np.vstack([(tris[:, 0] + tris[:, 1]) / 2, (tris[:, 1] + tris[:, 2]) / 2, (tris[:, 2] + tris[:, 0]) / 2])
            samples.append(mids[_subsample(len(mids), MAX_POINTS)])
    pts = np.vstack(samples)
    return _Part(name, pts, tris, len(v))


# ------------------------------------------------------------------ distances
def _points_triangles_min(p: np.ndarray, tri: np.ndarray, chunk: int = 256) -> float:
    """Minimum distance between any point in p and any triangle in tri (vectorized, chunked)."""
    if len(p) == 0 or len(tri) == 0:
        return math.inf
    a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
    ab, ac = b - a, c - a
    best = math.inf
    for s in range(0, len(p), chunk):
        pp = p[s:s + chunk][:, None, :]  # (P,1,3)
        ap = pp - a[None, :, :]
        d1 = (ab[None] * ap).sum(-1)
        d2 = (ac[None] * ap).sum(-1)
        bp = pp - b[None]
        d3 = (ab[None] * bp).sum(-1)
        d4 = (ac[None] * bp).sum(-1)
        cp = pp - c[None]
        d5 = (ab[None] * cp).sum(-1)
        d6 = (ac[None] * cp).sum(-1)
        va = d3 * d6 - d5 * d4
        vb = d5 * d2 - d1 * d6
        vc = d1 * d4 - d3 * d2
        denom = va + vb + vc
        safe = np.where(np.abs(denom) < 1e-20, 1.0, denom)
        v = vb / safe
        w = vc / safe
        closest = a[None] + ab[None] * v[..., None] + ac[None] * w[..., None]

        def seg(p0, p1):
            d = p1 - p0
            t = ((pp - p0[None]) * d[None]).sum(-1) / np.maximum((d * d).sum(-1), 1e-20)[None]
            t = np.clip(t, 0.0, 1.0)
            return p0[None] + t[..., None] * d[None]

        # vertex / edge regions override the interior projection
        m = (d1 <= 0) & (d2 <= 0)
        closest = np.where(m[..., None], a[None], closest)
        m2 = (d3 >= 0) & (d4 <= d3)
        closest = np.where(m2[..., None], b[None], closest)
        vc_ = d1 * d4 - d3 * d2
        me = (vc_ <= 0) & (d1 >= 0) & (d3 <= 0)
        closest = np.where(me[..., None], seg(a, b), closest)
        m3 = (d6 >= 0) & (d5 <= d6)
        closest = np.where(m3[..., None], c[None], closest)
        vb_ = d5 * d2 - d1 * d6
        mf = (vb_ <= 0) & (d2 >= 0) & (d6 <= 0)
        closest = np.where(mf[..., None], seg(a, c), closest)
        va_ = d3 * d6 - d5 * d4
        mg = (va_ <= 0) & ((d4 - d3) >= 0) & ((d5 - d6) >= 0)
        closest = np.where(mg[..., None], seg(b, c), closest)
        dist = np.sqrt(((pp - closest) ** 2).sum(-1))
        best = min(best, float(dist.min()))
        if best <= 0.0:
            break
    return best


def _points_points_min(p: np.ndarray, q: np.ndarray) -> float:
    best = math.inf
    for s in range(0, len(p), 512):
        d = ((p[s:s + 512][:, None, :] - q[None, :, :]) ** 2).sum(-1)
        best = min(best, float(math.sqrt(d.min())))
    return best


def surface_distance(a: _Part, b: _Part) -> float:
    if len(a.tris) == 0 and len(b.tris) == 0:
        return _points_points_min(a.points, b.points)
    d1 = _points_triangles_min(a.points, b.tris) if len(b.tris) else _points_points_min(a.points, b.points)
    d2 = _points_triangles_min(b.points, a.tris) if len(a.tris) else _points_points_min(b.points, a.points)
    return min(d1, d2)


def _aabb_gap(a: _Part, b: _Part) -> float:
    sep = np.maximum(np.maximum(a.bmin - b.bmax, b.bmin - a.bmax), 0.0)
    return float(np.sqrt((sep ** 2).sum()))


# ------------------------------------------------------------------ union-find
class _UF:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def _r(v, n=4):
    return round(float(v), n)


def gltf_to_sculta(p) -> list[float]:
    """glTF Y-up (x, y, z) -> Sculta Z-up (x, -z, y)."""
    x, y, z = (float(c) for c in p)
    return [_r(x), _r(-z), _r(y)]


def analyze_glb_connectivity(glb_path: str, eps: float | None = None, max_report: int = MAX_REPORT) -> dict:
    """Return a connectivity report dict for a compiled scene GLB. Raises on unreadable files."""
    gltf, binary = _read_glb(glb_path)
    parts = _collect_parts(gltf, binary)
    n = len(parts)
    if n == 0:
        return {"total_parts": 0, "connected_components": 0, "main_component_parts": 0, "floating_parts": [],
                "floating_count": 0, "status": "ok", "eps": eps}
    allmin = np.min([p.bmin for p in parts], axis=0)
    allmax = np.max([p.bmax for p in parts], axis=0)
    diag = float(np.linalg.norm(allmax - allmin))
    if eps is None:
        eps = max(0.008 * diag, 0.012)
    uf = _UF(n)
    # cache pairwise distances lazily for nearest-part queries
    dist_cache: dict[tuple[int, int], float] = {}

    def dist(i, j):
        key = (min(i, j), max(i, j))
        if key not in dist_cache:
            dist_cache[key] = surface_distance(parts[i], parts[j])
        return dist_cache[key]

    for i in range(n):
        for j in range(i + 1, n):
            if uf.find(i) == uf.find(j) and n > 40:
                # still compute nothing; connectivity already established transitively.
                pass
            if _aabb_gap(parts[i], parts[j]) > eps:
                continue
            if dist(i, j) <= eps:
                uf.union(i, j)

    comps: dict[int, list[int]] = {}
    for i in range(n):
        comps.setdefault(uf.find(i), []).append(i)
    ordered = sorted(comps.values(), key=lambda c: (sum(parts[k].volume for k in c), sum(parts[k].nverts for k in c)),
                     reverse=True)
    main = set(ordered[0])
    floating = []
    for comp in ordered[1:]:
        for k in comp:
            best_d, best_j = math.inf, None
            for j in main:
                if _aabb_gap(parts[k], parts[j]) >= best_d:
                    continue
                d = dist(k, j)
                if d < best_d:
                    best_d, best_j = d, j
            c = parts[k].center
            floating.append({
                "name": parts[k].name,
                "nearest_part": parts[best_j].name if best_j is not None else None,
                "gap": _r(best_d) if math.isfinite(best_d) else None,
                "center": [_r(x) for x in c],
                "center_sculta": gltf_to_sculta(c),
                "component_size": len(comp),
            })
    floating.sort(key=lambda f: -(f["gap"] or 0))
    return {
        "total_parts": n,
        "connected_components": len(ordered),
        "main_component_parts": len(main),
        "floating_parts": floating[:max_report],
        "floating_count": len(floating),
        "status": "floating_detected" if floating else "ok",
        "eps": _r(eps, 5),
        "space": {"center": "gltf_y_up", "center_sculta": "sculta_z_up"},
    }


def summarize(report: dict | None) -> str:
    """One-line human summary for job.log."""
    if not report:
        return "Connectivity: unavailable"
    if report.get("status") == "error":
        return f"Connectivity: skipped ({report.get('error')})"
    total = report.get("total_parts", 0)
    comps = report.get("connected_components", 0)
    fl = report.get("floating_parts") or []
    cnt = report.get("floating_count", len(fl))
    if not cnt:
        return f"Connectivity: {total} parts, {comps} component{'s' if comps != 1 else ''} (0 floating)"
    items = ", ".join(f"{f['name']} (gap {f['gap']} to {f['nearest_part']})" for f in fl[:8])
    more = f", +{cnt - 8} more" if cnt > 8 else ""
    return (f"Connectivity: {total} parts, {comps} components — {cnt} floating: {items}{more}")


def prompt_section(report: dict | None) -> str:
    """Diagnostics text injected into refinement prompts."""
    if not report or report.get("status") == "error":
        return ""
    fl = report.get("floating_parts") or []
    if not fl:
        return ("\nConnectivity check: all " + str(report.get("total_parts", 0)) +
                " exported parts/instances are connected to the main assembly (0 floating parts). Keep it that way.\n")
    lines = []
    for f in fl:
        c = f.get("center_sculta")
        lines.append(f"- {f['name']}: gap {f['gap']} to nearest attached part {f['nearest_part']}; "
                     f"part center in Sculta Z-up (x, y, z) = {c}")
    cnt = report.get("floating_count", len(fl))
    extra = f"\n(+{cnt - len(fl)} more floating parts not listed)" if cnt > len(fl) else ""
    return ("\nConnectivity check (automatic, from the compiled GLB): these parts are DISCONNECTED / FLOATING, "
            "i.e. not touching the main assembly. Move, extend or resize them (or add a connecting piece) so every "
            "one of them touches the part it belongs to. Coordinates below are Sculta Z-up, the same as in your "
            "script:\n" + "\n".join(lines) + extra + "\n")
