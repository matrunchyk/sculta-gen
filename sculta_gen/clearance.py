"""Conservative front wheel sweep against the surrounding triangle surfaces."""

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
        checks[key] = sweep(tri, np.array(labels, dtype=object), axis, low, high, radius, profiles=profiles)
        checks[key]["mounts"] = sorted(set(mounts))
    return checks
