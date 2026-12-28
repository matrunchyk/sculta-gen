"""Wheel sweep, sampled surface contact, and hinge travel against triangle surfaces."""

import math

import numpy as np

from .delivery import geometry


def _candidates(tri, axis, low, high, radius, pad, inner=0):
    """Test a closed axial slab and circumscribed cylinder support planes.

    Rejection by any separating plane proves separation. Remaining triangles
    are possible contacts, not necessarily actual mesh intersections.
    """
    if not len(tri):
        return np.empty(0, dtype=int)
    proj = tri @ axis
    ids = np.flatnonzero((proj.min(1) <= high + pad) & (proj.max(1) >= low - pad))
    if not len(ids):
        return ids
    # Trim edges to the slab before projecting onto the rolling plane.
    a = tri[ids]
    b = np.roll(a, 1, axis=1)
    z = proj[ids]
    diff = np.roll(z, 1, axis=1) - z
    start = np.where(diff >= 0, low - pad, high + pad) - z
    end = np.where(diff >= 0, high + pad, low - pad) - z
    t0 = np.divide(start, diff, out=np.zeros_like(z), where=diff != 0)
    t1 = np.divide(end, diff, out=np.ones_like(z), where=diff != 0)
    valid = (t0 <= 1) & (t1 >= 0) & ((diff != 0) | ((start <= 0) & (end >= 0)))
    # Project both endpoints of every clipped edge. A convex slab cut
    # cannot produce a vertex away from the original edges.
    points = (
        a[..., None, :]
        + (b - a)[..., None, :] * np.stack((np.maximum(t0, 0), np.minimum(t1, 1)), axis=2)[..., None]
    )
    u = np.cross(axis, [0.0, 1.0, 0.0])
    if np.linalg.norm(u) < 0.01:
        u = np.cross(axis, [1.0, 0.0, 0.0])
    u /= np.linalg.norm(u)
    v = np.cross(axis, u)
    x, y = points @ u, points @ v
    # Test support in 32 directions. Chunk to bound allocations.
    angles = np.arange(16) * math.pi / 16
    keep = np.ones(len(ids), dtype=bool)
    for begin in range(0, len(ids), 512):
        sl = slice(begin, begin + 512)
        projections = x[sl, ..., None] * np.cos(angles) + y[sl, ..., None] * np.sin(angles)
        mask = valid[sl, ..., None, None]
        lower = np.min(np.where(mask, projections, np.inf), axis=(1, 2))
        upper = np.max(np.where(mask, projections, -np.inf), axis=(1, 2))
        keep[sl] = ((lower <= radius + pad) & (upper >= -radius - pad)).all(1)
    if inner > pad:
        keep &= np.any(valid[..., None] & (x * x + y * y >= (inner - pad) ** 2), axis=(1, 2))
    return ids[keep]


def sweep(tri, owners, axis, low, high, radius, degrees=25, profiles=()):
    """Cover both directions continuously, including roll at any phase."""
    margin = max(0.001, 0.005 * radius)
    reach = math.hypot(radius, max(abs(low), abs(high)))
    # A one degree interval tested at its midpoint. Every point on the
    # rotating envelope travels at most this far from the midpoint pose.
    pad = margin + 2 * reach * math.sin(math.radians(0.25))

    def hit(deg, extra):
        radians = math.radians(-deg)
        c, s = math.cos(radians), math.sin(radians)
        x, y, z = axis
        direction = np.array([c * x + s * z, y, c * z - s * x])
        hits = _candidates(tri, direction, low, high, radius, extra)
        if len(hits) and profiles:
            possible = np.zeros(len(hits), dtype=bool)
            for lo, hi, r, inner in profiles:
                possible[_candidates(tri[hits], direction, lo, hi, r, extra, inner)] = True
            hits = hits[possible]
        return sorted(set(owners[hits]))[:8] if len(hits) else []

    rest = hit(0, margin)
    result = {"margin_m": margin, "radius_m": radius, "axial_m": [low, high], "rest": rest}
    for side, sign in (("left", -1), ("right", 1)):
        limit = 0
        blockers = rest
        if not rest:
            for i in range(degrees):
                blockers = hit(sign * (i + 0.5), pad)
                if blockers:
                    break
                limit = i + 1
        result[side] = {"degrees": limit, "blockers": blockers}
    return result


def _profile(vertices, faces, axis):
    """Bound each rolling primitive with an annulus. Project each triangle
    onto its radial centroid direction for a lower bound on its inner radius.
    This also handles filled end caps whose vertices lie on the perimeter.
    """
    z = vertices @ axis
    radial = vertices - z[:, None] * axis
    t = radial[faces]
    d = t.mean(1)
    d /= np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-15)
    inner = max(0, float((t * d[:, None, :]).sum(2).min()))
    return z.min(), z.max(), np.linalg.norm(radial, axis=1).max(), inner


def wheel_clearance(g, binary, paths, ids, world, by_id, specs):
    """Use all rolling geometry including attached trim. Skip only the
    central hub interface where axle and wheel must connect."""
    from .rig import _axis_vector

    items = []
    for i, path in paths.items():
        n = g["nodes"][i]
        if "mesh" not in n:
            continue
        frame = world(i)
        for primitive in g["meshes"][n["mesh"]]["primitives"]:
            pts, ix = geometry(g, binary, primitive)
            v = pts @ frame[:3, :3].T + frame[:3, 3]
            items.append((path, v, ix, v.min(0), v.max(0)))
    checks = {}
    for i in ids[:2]:
        key = by_id[i]
        motion = specs[key]["motion"]
        frame = world(i)
        origin = frame[:3, 3]
        axis = frame[:3, :3] @ _axis_vector(motion["axis"])
        axis /= np.linalg.norm(axis)
        members = {paths[i], *motion.get("members", [])}

        def rolling(path, members=members, prefix=paths[i] + "/"):
            return path in members or path.startswith(prefix)

        profiles = [_profile(v - origin, ix, axis) for path, v, ix, *_ in items if rolling(path)]
        points = np.vstack([v for path, v, *_ in items if rolling(path)]) - origin
        z = points @ axis
        low, high = float(z.min()), float(z.max())
        radius = float(np.linalg.norm(np.cross(points, axis), axis=1).max())
        reach = math.hypot(radius, max(abs(low), abs(high))) * 1.02 + 0.002
        triangles = []
        labels = []
        mounts = []
        for path, v, ix, mn, mx in items:
            if rolling(path) or np.any(mn > origin + reach) or np.any(mx < origin - reach):
                continue
            t = v[ix] - origin
            t = t[((t.min(1) <= reach) & (t.max(1) >= -reach)).all(1)]
            if not len(t):
                continue
            # A narrow, coaxial fixed shaft may enter the center, but bulky
            # geometry or a misleading name cannot exempt the whole part.
            if any(k in path.lower() for k in ("axle", "shaft", "knuckle", "spindle")):
                core = np.linalg.norm(np.cross(t, axis), axis=2).max(1) < 0.25 * radius
                if core.any():
                    mounts.append(path)
                t = t[~core]
            if len(t):
                triangles.append(t)
                labels.extend([path] * len(t))
        tri = np.concatenate(triangles) if triangles else np.empty((0, 3, 3))
        labels = np.array(labels, dtype=object)
        checks[key] = sweep(tri, labels, axis, low, high, radius, profiles=profiles)
        checks[key]["mounts"] = sorted(set(mounts))
        classify_wheel_contacts(checks[key], points, tri, labels)
    return checks


def surface_gap(moving_pts, static_tris, moving_tris=None, cutoff=0.002):
    """Minimum sampled distance between moving samples and static surfaces.

    Vertex and centroid samples can miss some edge crossings, so a gap above
    the cutoff is not a continuous clearance proof.
    """
    from .connectivity import _points_triangles_min

    if moving_pts is None or static_tris is None or not len(moving_pts) or not len(static_tris):
        return math.inf
    pts = np.asarray(moving_pts, dtype=np.float64).reshape(-1, 3)
    tri = np.asarray(static_tris, dtype=np.float64).reshape(-1, 3, 3)
    if moving_tris is not None and len(moving_tris):
        mt = np.asarray(moving_tris, dtype=np.float64).reshape(-1, 3, 3)
        samples = np.vstack((pts, mt.mean(1), mt.reshape(-1, 3)))
        other = np.vstack((tri.mean(1), tri.reshape(-1, 3)))
        return float(
            min(
                _points_triangles_min(samples, tri, cutoff=cutoff),
                _points_triangles_min(other, mt, cutoff=cutoff),
            )
        )
    return float(_points_triangles_min(pts, tri, cutoff=cutoff))


def _named_triangles(tri, labels, names):
    if not len(tri) or not names:
        return np.empty((0, 3, 3))
    mask = np.isin(labels, list(names))
    return tri[mask]


def _rotate_about(points, origin, axis, degrees):
    radians = math.radians(degrees)
    c, s = math.cos(radians), math.sin(radians)
    axis = np.asarray(axis, dtype=np.float64)
    axis = axis / np.linalg.norm(axis)
    rel = np.asarray(points, dtype=np.float64) - origin
    cross = np.cross(axis, rel)
    dot = rel @ axis
    return origin + rel * c + cross * s + np.outer(dot, axis) * (1 - c)


def _parts_by_gap(names, moving_pts, tri, labels, margin, moving_tris=None):
    contact, sweep, gaps = [], [], {}
    for name in names:
        part = _named_triangles(tri, labels, [name])
        gap = surface_gap(moving_pts, part, moving_tris=moving_tris, cutoff=margin)
        gaps[name] = None if not math.isfinite(gap) else gap
        if gap <= margin:
            contact.append(name)
        else:
            sweep.append(name)
    return contact, sweep, gaps


def classify_wheel_contacts(check, rolling_pts, tri, labels):
    """Separate sampled surface contact from a conservative rolling envelope."""
    margin = check.get("margin_m", 0.002)
    rest_names = list(check.get("rest") or [])
    rest_contact, rest_sweep, rest_gaps = _parts_by_gap(rest_names, rolling_pts, tri, labels, margin)
    check["rest_contact"] = rest_contact
    check["rest_sweep"] = rest_sweep
    check["rest_gaps_m"] = rest_gaps
    for side, sign in (("left", -1), ("right", 1)):
        blockers = list(check[side].get("blockers") or [])
        limit = int(check[side].get("degrees") or 0)
        sample = 0 if rest_names else sign * (limit + (1 if blockers else 0))
        posed = _rotate_about(rolling_pts, np.zeros(3), np.array([0.0, 1.0, 0.0]), sample)
        contact, sweep, gaps = _parts_by_gap(blockers, posed, tri, labels, margin)
        check[side]["contact"] = contact
        check[side]["sweep"] = sweep
        check[side]["gaps_m"] = gaps
        check[side]["sample_degrees"] = sample


def scene_triangles(g, binary, paths):
    """World-space triangles keyed by node path."""
    from .connectivity import _node_matrix

    parent = {c: i for i in paths for c in g["nodes"][i].get("children", [])}

    def world(i):
        m = _node_matrix(g["nodes"][i])
        while i in parent:
            i = parent[i]
            m = _node_matrix(g["nodes"][i]) @ m
        return m

    items = {}
    frames = {}
    for i, path in paths.items():
        frames[i] = world(i)
        n = g["nodes"][i]
        if "mesh" not in n:
            continue
        tris = []
        frame = frames[i]
        for primitive in g["meshes"][n["mesh"]]["primitives"]:
            pts, ix = geometry(g, binary, primitive)
            v = pts @ frame[:3, :3].T + frame[:3, 3]
            tris.append(v[ix])
        if tris:
            items[path] = np.concatenate(tris)
    return items, parent, frames


def _descendants(g, root):
    out = {root}
    stack = [root]
    while stack:
        i = stack.pop()
        for c in g["nodes"][i].get("children", []):
            if c not in out:
                out.add(c)
                stack.append(c)
    return out


def hinge_travel(g, binary, paths, matched_nodes, report):
    """Sample hinge travel, dual-leaf pairs and reset. Report contact separately
    from conservative bounds overlap. Never rewrite pivots."""
    from .rig import _axis_vector

    if not binary or not matched_nodes:
        return
    items, parent, frames = scene_triangles(g, binary, paths)
    hinges = []
    for name, spec in matched_nodes.items():
        motion = spec.get("motion") or {}
        if motion.get("type") != "hinge" or "binding" not in spec or motion.get("steering"):
            continue
        hinges.append((name, spec, motion))
    if not hinges:
        return
    travel = report.setdefault("travel", {})
    issues = report.setdefault("issues", [])
    eps = 0.002
    def moving_paths(root):
        ids = _descendants(g, root)
        return {paths[i] for i in ids if i in paths}

    def posed(tris, origin, axis, degrees):
        return _rotate_about(tris.reshape(-1, 3), origin, axis, degrees).reshape(-1, 3, 3)

    for name, spec, motion in hinges:
        root = spec["binding"]["index"]
        frame = frames[root]
        origin = frame[:3, 3]
        axis = frame[:3, :3] @ np.array(_axis_vector(motion["axis"]), dtype=np.float64)
        if np.linalg.norm(axis) < 1e-12:
            continue
        axis /= np.linalg.norm(axis)
        moving = moving_paths(root)
        moving_tris = [items[p] for p in moving if p in items]
        if not moving_tris:
            continue
        rest = np.concatenate(moving_tris)
        others = {p: t for p, t in items.items() if p not in moving}
        rest_hits = []
        for path, tri in others.items():
            if surface_gap(rest.reshape(-1, 3), tri, moving_tris=rest, cutoff=eps) <= eps:
                rest_hits.append(path)
        lo = float(motion.get("min", 0))
        hi = float(motion.get("max", 0))
        samples = sorted({lo, hi, 0.0, (lo + hi) / 2, float(motion.get("default", 0))})
        contacts = []
        sweeps = []
        for angle in samples:
            posed_tris = posed(rest, origin, axis, angle - float(motion.get("default", 0)))
            posed_pts = posed_tris.reshape(-1, 3)
            mn, mx = posed_pts.min(0), posed_pts.max(0)
            for path, tri in others.items():
                if path in rest_hits:
                    continue
                gap = surface_gap(posed_pts, tri, moving_tris=posed_tris, cutoff=eps)
                overlap = np.all(mn <= tri.reshape(-1, 3).max(0) + eps) and np.all(
                    mx >= tri.reshape(-1, 3).min(0) - eps
                )
                if gap <= eps:
                    contacts.append({"degrees": angle, "part": path})
                elif overlap:
                    sweeps.append({"degrees": angle, "part": path})
        reset_tris = posed(rest, origin, axis, 0)
        reset_ok = bool(np.allclose(reset_tris, rest, atol=1e-6))
        record = {
            "samples": samples,
            "rest_contacts": sorted(set(rest_hits)),
            "contacts": contacts,
            "sweeps": sweeps,
            "reset": reset_ok,
        }
        travel[name] = record
        contact_parts = sorted({c["part"] for c in contacts})
        sweep_parts = sorted({c["part"] for c in sweeps})
        if contact_parts:
            issues.append([name, "contact during travel with " + ", ".join(contact_parts)])
        elif sweep_parts:
            issues.append([name, "conservative sweep during travel near " + ", ".join(sweep_parts)])
        if not reset_ok:
            issues.append([name, "reset does not restore rest pose"])

    pairs = []
    for i, (a, sa, ma) in enumerate(hinges):
        pa = paths[sa["binding"]["index"]].rpartition("/")[0]
        for b, sb, mb in hinges[i + 1 :]:
            pb = paths[sb["binding"]["index"]].rpartition("/")[0]
            if pa != pb:
                continue
            if (ma.get("min", 0) + ma.get("max", 0)) * (mb.get("min", 0) + mb.get("max", 0)) >= 0:
                continue
            pairs.append((a, b, sa, sb, ma, mb))
    for a, b, sa, sb, ma, mb in pairs:
        ra, rb = sa["binding"]["index"], sb["binding"]["index"]
        ta = np.concatenate([items[p] for p in moving_paths(ra) if p in items])
        tb = np.concatenate([items[p] for p in moving_paths(rb) if p in items])
        fa, fb = frames[ra], frames[rb]
        aa = fa[:3, :3] @ np.array(_axis_vector(ma["axis"]), dtype=np.float64)
        ab = fb[:3, :3] @ np.array(_axis_vector(mb["axis"]), dtype=np.float64)
        aa /= np.linalg.norm(aa)
        ab /= np.linalg.norm(ab)
        open_a = ma["max"] if abs(ma["max"]) >= abs(ma["min"]) else ma["min"]
        open_b = mb["max"] if abs(mb["max"]) >= abs(mb["min"]) else mb["min"]
        posed_a = posed(ta, fa[:3, 3], aa, open_a - float(ma.get("default", 0)))
        posed_b = posed(tb, fb[:3, 3], ab, open_b - float(mb.get("default", 0)))
        gap = surface_gap(posed_a.reshape(-1, 3), posed_b, moving_tris=posed_a, cutoff=eps)
        pair = {"leaves": [a, b], "open_gap_m": None if not math.isfinite(gap) else gap, "reset": True}
        if gap <= eps:
            pair["contact"] = True
            issues.append([a, f"dual-leaf contact with {b} at full travel"])
        else:
            pair["contact"] = False
        travel.setdefault("pairs", []).append(pair)
        # Independent reset: each leaf returns without moving the other.
        rest_a = posed(ta, fa[:3, 3], aa, 0)
        rest_b = posed(tb, fb[:3, 3], ab, 0)
        if not (np.allclose(rest_a, ta, atol=1e-6) and np.allclose(rest_b, tb, atol=1e-6)):
            issues.append([a, f"dual-leaf reset failed with {b}"])
            pair["reset"] = False
    return travel
