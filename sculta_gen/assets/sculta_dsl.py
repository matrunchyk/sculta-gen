"""sculta_dsl - parametric helpers that write Sculta-Pipe scripts for sculta 0.5.1.

A build.py imports everything from here::

    from sculta_dsl import *

    define_mat("paint_primary", color=(0.85, 0.15, 0.10), roughness=0.35, metallic=0.2)
    box("body", (4.0, 1.8, 0.9), pos=(0, 0, 0.85), bevel=0.06, mat="paint_primary")
    ...
    emit()          # optional: the script is written to model.sculta automatically at exit

Coordinates are Sculta Z-up (X right, Y depth, Z up), rotations are degrees, like in .sculta.
Every helper that creates a visible part takes its scene name as the first argument; names that
start with "_" are temporary helpers and are not exported.

Materials: define_mat() stores the full definition, and every part that uses the material by name
gets the FULL mat(...) pipe step. (In sculta, mat("name") with only the name creates a grey default
material, so repeating just the name is a bug; the DSL makes that impossible.)
"""
from __future__ import annotations

import atexit
import math
import os
import re
import sys

__all__ = [
    "define_mat", "material", "mat_step", "part", "box", "cyl", "cylinder", "sphere", "cone", "torus",
    "pipe", "capsule", "extrude_poly", "prism", "tube", "revolve", "raw", "comment", "inst",
    "line_array", "ring_array", "rivets", "mirror_x", "track_loop", "emit", "build", "render",
    "circle_segments", "deg", "rad", "polar", "linspace", "sin", "cos", "tan", "sqrt", "pi", "atan2",
    "chain", "pipe_steps", "smooth_add", "smooth_cut", "smooth_intersect", "deform", "deform_step", "solidify",
    "solidify_step", "gear", "thread", "nurbs", "nurbs_tube", "facets", "loft", "ellipse2d", "rect2d", "circle2d",
    "slot2d", "offset2d", "union2d", "cut2d", "intersect2d", "fillet2d", "extrude_profile", "inset", "inset_step",
    "extrude_faces", "extrude_faces_step", "grid_on", "grid_on_step", "smooth", "smooth_step", "flat", "repair",
    "repair_step", "decimate", "decimate_step", "unwrap", "tangents", "vcolor", "features", "check", "swing_clear",
    "slide_clear", "clearance", "grounded", "use_macro", "cbore_hole", "heatset_boss", "snap_hook", "gusset",
    "pip_hinge_leaf", "d_shaft", "oring_groove", "macro_call", "STDLIB_MACROS",
    "map_surface_step", "map_surface", "extrude2d_expr", "fillet2d_corners",
]

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED = {"true", "false", "if", "else", "for", "in", "def", "and", "or", "not"}

_lines: list[str] = []
_mats: dict[str, str] = {}
_names: dict[str, int] = {}
_emitted = False
_counter = [0]


# ------------------------------------------------------------------ formatting
def _num(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    f = float(v)
    if not math.isfinite(f):
        raise ValueError(f"non-finite number in sculta output: {v!r}")
    if f == 0:
        return "0"
    s = f"{f:.6f}".rstrip("0").rstrip(".")
    return s


def _fmt(v) -> str:
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, bool) or isinstance(v, (int, float)):
        return _num(v)
    if isinstance(v, (list, tuple)):
        return "(" + ", ".join(_fmt(x) for x in v) + ")" if isinstance(v, tuple) else "[" + ", ".join(_fmt(x) for x in v) + "]"
    if v is None:
        raise ValueError("None is not a valid sculta value")
    # numpy scalars etc.
    if hasattr(v, "item"):
        return _fmt(v.item())
    raise TypeError(f"cannot format {type(v).__name__} as sculta")


def _pts(points) -> str:
    return "[" + ", ".join(_fmt(tuple(p)) for p in points) + "]"


def _axis(axis) -> str:
    a = str(axis).strip().strip('"').lower()
    if a not in ("x", "y", "z"):
        raise ValueError(f"axis must be x, y or z, got {axis!r}")
    return a


def _name(name) -> str:
    n = str(name)
    if not _IDENT.match(n) or n in _RESERVED:
        raise ValueError(f"invalid part name {name!r}: use letters, digits and underscores, not starting with a digit")
    return n


def _uniq(base: str) -> str:
    _counter[0] += 1
    return f"{base}_{_counter[0]}"


def _vec3(v, what="vector"):
    t = tuple(float(x) for x in v)
    if len(t) != 3:
        raise ValueError(f"{what} must have 3 components, got {v!r}")
    return t


# ------------------------------------------------------------------ materials
def define_mat(name, color=(0.8, 0.8, 0.8), roughness=0.5, metallic=0.0, emissive=None,
               emissive_strength=None, alpha=None, transmission=None, ior=None, double_sided=None, **extra) -> str:
    """Define a named PBR material once. Parts refer to it by name; the full mat(...) step is emitted each time."""
    n = str(name)
    args = [f"color={_fmt(tuple(color))}", f"metallic={_num(metallic)}", f"roughness={_num(roughness)}"]
    if emissive is not None:
        args.append(f"emissive={_fmt(tuple(emissive))}")
    if emissive_strength is not None:
        args.append(f"emissive_strength={_num(emissive_strength)}")
    if alpha is not None:
        args.append(f"alpha={_num(alpha)}")
    if transmission is not None:
        args.append(f"transmission={_num(transmission)}")
    if ior is not None:
        args.append(f"ior={_num(ior)}")
    if double_sided is not None:
        args.append(f"double_sided={_num(bool(double_sided))}")
    for k, v in extra.items():
        args.append(f"{k}={_fmt(v)}")
    _mats[n] = f"mat({_fmt(n)}, " + ", ".join(args) + ")"
    return n


material = define_mat


def mat_step(mat) -> str | None:
    """Return the full mat(...) pipe step for a material name, a raw 'mat(...)' string, or a dict of kwargs."""
    if mat is None:
        return None
    if isinstance(mat, dict):
        d = dict(mat)
        n = d.pop("name", None)
        if not n:
            raise ValueError("material dict needs a 'name'")
        define_mat(n, **d)
        return _mats[str(n)]
    s = str(mat).strip()
    if s.startswith("mat("):
        return s
    if s in _mats:
        return _mats[s]
    raise ValueError(f"material {s!r} is not defined; call define_mat({s!r}, color=...) first "
                     "(mat(\"name\") alone would create a grey default material)")


# ------------------------------------------------------------------ statements
def _assign(name: str, expr: str) -> None:
    if name in _names:
        _names[name] += 1
        raise ValueError(f"part name {name!r} is assigned more than once; every part needs a unique name")
    _names[name] = 1
    _lines.append(f"{name} = {expr}")


def raw(line: str) -> None:
    """Append raw Sculta-Pipe text (one statement or several lines), e.g. booleans, loft, sweep, macros."""
    for ln in str(line).rstrip().splitlines():
        _lines.append(ln)
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)", ln)
        if m:
            _names[m.group(1)] = _names.get(m.group(1), 0) + 1


def comment(text: str) -> None:
    for ln in str(text).splitlines() or [""]:
        _lines.append("# " + ln)


def _pipes(expr, *, scale=None, rot=None, pos=None, bevel=None, extra_pipes=None, mat=None,
           group=None, pivot=None) -> str:
    steps = [str(expr)]
    if scale is not None:
        s = (scale, scale, scale) if isinstance(scale, (int, float)) else tuple(scale)
        steps.append("scale(" + ", ".join(_num(c) for c in s) + ")")
    if rot is not None:
        steps.append("rot(" + ", ".join(_num(c) for c in _vec3(rot, "rot")) + ")")
    if pos is not None:
        steps.append(f"move({', '.join(_num(c) for c in _vec3(pos, 'pos'))})")
    if bevel is not None:
        if isinstance(bevel, str):
            steps.append(bevel if bevel.startswith("bevel(") else f"bevel({bevel})")
        elif isinstance(bevel, (tuple, list)):
            edges = bevel[0]
            w = bevel[1]
            seg = f", segs={int(bevel[2])}" if len(bevel) > 2 else ""
            steps.append(f"bevel({edges}, {_num(w)}{seg})")
        else:
            steps.append(f"bevel(all, {_num(bevel)})")
    if extra_pipes:
        if isinstance(extra_pipes, str):
            extra_pipes = [extra_pipes]
        for p in extra_pipes:
            p = str(p).strip()
            steps.append(p[1:].strip() if p.startswith("|") else p)
    ms = mat_step(mat)
    if ms:
        steps.append(ms)
    if group is not None:
        if isinstance(group, (tuple, list)):
            gname, gpiv = group
            steps.append(f"group({_fmt(str(gname))}, pivot={_fmt(_vec3(gpiv, 'group pivot'))})")
        else:
            steps.append(f"group({_fmt(str(group))})")
    if pivot is not None:
        if isinstance(pivot, str):
            steps.append(f"pivot({_fmt(pivot)})")
        else:
            steps.append(f"pivot({_fmt(_vec3(pivot, 'pivot'))})")
    return " | ".join(steps)


def part(name, expr, mat=None, pos=None, rot=None, scale=None, bevel=None, group=None, pivot=None,
         extra_pipes=None) -> str:
    """Assign any sculta expression (string) to a named part and apply placement / material / group / pivot."""
    n = _name(name)
    _assign(n, _pipes(expr, scale=scale, rot=rot, pos=pos, bevel=bevel, extra_pipes=extra_pipes, mat=mat,
                      group=group, pivot=pivot))
    return n


# ------------------------------------------------------------------ primitives
def box(name, size, pos=(0, 0, 0), rot=None, bevel=None, mat=None, group=None, pivot=None, scale=None,
        extra_pipes=None) -> str:
    """Box of the given (sx, sy, sz), centered at pos."""
    sx, sy, sz = _vec3(size, "size")
    return part(name, f"box({_num(sx)}, {_num(sy)}, {_num(sz)})", mat=mat, pos=pos, rot=rot, scale=scale,
                bevel=bevel, group=group, pivot=pivot, extra_pipes=extra_pipes)


def circle_segments(radius, tolerance):
    """Minimum full-circle sides (at least 8) for a radial chord error in scene units."""
    if not all(math.isfinite(x) and x > 0 for x in (radius, tolerance)):
        raise ValueError("radius and tolerance must be positive finite lengths")
    # r * (1 - cos(pi/n)) <= tolerance, stable for small tolerances.
    angle = 2 * math.asin(math.sqrt(min(1, tolerance / radius) / 2))
    if angle == 0:
        raise ValueError("tolerance is too small")
    return max(8, math.ceil(math.pi / angle))


def cyl(name, r, h, pos=(0, 0, 0), rot=None, axis="z", segs=None, bevel=None, mat=None, group=None,
        pivot=None, scale=None, extra_pipes=None) -> str:
    """Cylinder of radius r and height h, centered at pos, along axis x|y|z."""
    a = _axis(axis)
    kw = f", segs={int(segs)}" if segs else ""
    if a != "z":
        kw += f", axis={a}"
    return part(name, f"cyl({_num(r)}, {_num(h)}{kw})", mat=mat, pos=pos, rot=rot, scale=scale, bevel=bevel,
                group=group, pivot=pivot, extra_pipes=extra_pipes)


cylinder = cyl


def sphere(name, r, pos=(0, 0, 0), scale=None, mat=None, group=None, pivot=None, rot=None, segs=None,
           extra_pipes=None) -> str:
    kw = f", segs={int(segs)}" if segs else ""
    return part(name, f"sphere({_num(r)}{kw})", mat=mat, pos=pos, rot=rot, scale=scale, group=group,
                pivot=pivot, extra_pipes=extra_pipes)


def cone(name, r0, r1, h, pos=(0, 0, 0), rot=None, axis="z", segs=None, mat=None, group=None, pivot=None,
         scale=None, extra_pipes=None) -> str:
    """Cone / truncated cone: radius r0 at the bottom, r1 at the top, height h."""
    a = _axis(axis)
    kw = f", segs={int(segs)}" if segs else ""
    if a != "z":
        kw += f", axis={a}"
    return part(name, f"cone({_num(r0)}, {_num(r1)}, {_num(h)}{kw})", mat=mat, pos=pos, rot=rot, scale=scale,
                group=group, pivot=pivot, extra_pipes=extra_pipes)


def torus(name, R, r, pos=(0, 0, 0), rot=None, segs=None, mat=None, group=None, pivot=None, scale=None,
          extra_pipes=None) -> str:
    """Torus with major radius R and tube radius r, lying in the XY plane."""
    kw = f", segs={int(segs)}" if segs else ""
    return part(name, f"torus({_num(R)}, {_num(r)}{kw})", mat=mat, pos=pos, rot=rot, scale=scale, group=group,
                pivot=pivot, extra_pipes=extra_pipes)


def pipe(name, r_out, r_in, h, pos=(0, 0, 0), rot=None, axis="z", segs=None, mat=None, group=None, pivot=None,
         extra_pipes=None) -> str:
    """Hollow tube (outer radius r_out, inner radius r_in, height h)."""
    a = _axis(axis)
    kw = f", segs={int(segs)}" if segs else ""
    if a != "z":
        kw += f", axis={a}"
    return part(name, f"pipe({_num(r_out)}, {_num(r_in)}, {_num(h)}{kw})", mat=mat, pos=pos, rot=rot,
                group=group, pivot=pivot, extra_pipes=extra_pipes)


def capsule(name, r, h, pos=(0, 0, 0), rot=None, axis="z", mat=None, group=None, pivot=None, scale=None,
            extra_pipes=None) -> str:
    """Capsule of radius r and total height h (including the rounded ends)."""
    a = _axis(axis)
    kw = f", axis={a}" if a != "z" else ""
    return part(name, f"capsule({_num(r)}, {_num(h)}{kw})", mat=mat, pos=pos, rot=rot, scale=scale, group=group,
                pivot=pivot, extra_pipes=extra_pipes)


def _plane(plane) -> str | None:
    if plane is None:
        return None
    p = str(plane).strip().strip('"').strip("'").lower()
    if p not in ("xy", "xz", "yz"):
        raise ValueError(f"plane must be xy, xz or yz, got {plane!r}")
    return p


def extrude2d_expr(profile, d0=0.0, d1=1.0, holes=None, plane=None) -> str:
    """extrude2d(...) expression (sculta 0.5.1 plane=).

    profile is a point list [(x, y), ...] or a 2D profile expression string (rect2d(...), ...).
    plane="xy" (default): profile in XY, extruded along Z from d0 to d1.
    plane="xz": profile points are (x, z); extruded along Y from d0 to d1.
    plane="yz": profile points are (y, z); extruded along X from d0 to d1.
    """
    prof = _pts(profile) if not isinstance(profile, str) else profile.strip()
    hs = f", holes=[{', '.join(_pts(hh) for hh in holes)}]" if holes else ""
    pl = _plane(plane)
    if pl is None or pl == "xy":
        extra = ', plane="xy"' if pl else ""
        return f"extrude2d({prof}, z0={_num(d0)}, z1={_num(d1)}{hs}{extra})"
    return f'extrude2d({prof}, {_num(d0)}, {_num(d1)}{hs}, plane="{pl}")'


def extrude_poly(name, points, z0=0.0, z1=1.0, holes=None, pos=None, rot=None, bevel=None, mat=None,
                 group=None, pivot=None, scale=None, extra_pipes=None, plane=None) -> str:
    """Extrude a 2D polygon [(x, y), ...] from z0 to z1.

    plane=None keeps the legacy call extrude2d(points, z0=, z1=) (extrusion along Z).
    plane="xz" treats the points as (x, z) and extrudes along Y; plane="yz" treats them as (y, z)
    and extrudes along X (z0/z1 are then the start/end along that axis). No rot() needed.
    """
    return part(name, extrude2d_expr(points, z0, z1, holes=holes, plane=plane), mat=mat, pos=pos, rot=rot,
                scale=scale, bevel=bevel, group=group, pivot=pivot, extra_pipes=extra_pipes)


prism = extrude_poly


def tube(name, points, r=0.08, closed=False, mat=None, pos=None, rot=None, group=None, pivot=None,
         extra_pipes=None) -> str:
    """Round tube of radius r through 3D points (hoses, cables, rails, handles)."""
    c = ", closed=true" if closed else ""
    return part(name, f"tube({_pts(points)}, r={_num(r)}{c})", mat=mat, pos=pos, rot=rot, group=group,
                pivot=pivot, extra_pipes=extra_pipes)


def revolve(name, profile, segs=None, mat=None, pos=None, rot=None, group=None, pivot=None, extra_pipes=None) -> str:
    """Revolve a profile [(r, z), ...] around Z."""
    kw = f", segs={int(segs)}" if segs else ""
    return part(name, f"revolve({_pts(profile)}{kw})", mat=mat, pos=pos, rot=rot, group=group, pivot=pivot,
                extra_pipes=extra_pipes)


# ------------------------------------------------------------------ instancing and patterns
def inst(name, proto, at, rot=None, scale=None, group=None) -> str:
    """Lightweight copies of a prototype part (often a temporary "_proto"). at = list of (x, y, z)."""
    n = _name(name)
    args = [str(proto), f"at={_pts(at)}"]
    if rot is not None:
        args.append(f"rot={_pts(rot)}" if isinstance(rot, (list, tuple)) and rot and isinstance(rot[0], (list, tuple))
                    else f"rot={_fmt(tuple(rot))}")
    if scale is not None:
        args.append(f"scale={_fmt(scale if isinstance(scale, (list, tuple)) else scale)}")
    anchor = None
    if isinstance(group, (tuple, list)):
        group, anchor = group
        anchor = _vec3(anchor, "instance group pivot")
    if group is not None:
        args.append(f"group={_fmt(str(group))}")
    _assign(n, "inst(" + ", ".join(args) + ")")
    if anchor is not None:
        _lines.append(f"group({_fmt(str(group))}, [], pivot={_fmt(anchor)})")
    return n


def _proto(proto, mat, prefix="_proto") -> str:
    """proto: a part name (str) or a sculta expression. Returns the prototype name."""
    if isinstance(proto, str) and _IDENT.match(proto) and (proto in _names or proto.startswith("_")):
        if mat is not None:
            raise ValueError("mat= cannot be applied to an existing prototype part; put the material on the prototype")
        return proto
    p = _uniq(prefix)
    ms = mat_step(mat)
    _lines.append(f"{p} = {proto}" + (f" | {ms}" if ms else ""))
    _names[p] = 1
    return p


def line_array(name, proto, count, start=(0, 0, 0), step=(1, 0, 0), rot=None, mat=None, group=None) -> str:
    """count copies of proto placed at start + i * step."""
    p = _proto(proto, mat)
    s0, st = _vec3(start, "start"), _vec3(step, "step")
    pts = [tuple(s0[k] + i * st[k] for k in range(3)) for i in range(int(count))]
    rots = [tuple(rot)] * len(pts) if rot is not None else None
    return inst(name, p, pts, rot=rots, group=group)


def _plane_axes(axis):
    a = _axis(axis)
    return {"x": (1, 2), "y": (0, 2), "z": (0, 1)}[a]


def ring_array(name, proto, count, radius, center=(0, 0, 0), axis="z", start_deg=0.0, rot=None,
               face_outward=False, mat=None, group=None) -> str:
    """count copies of proto on a circle of the given radius around center, in the plane perpendicular to axis."""
    p = _proto(proto, mat)
    c = _vec3(center, "center")
    u, v = _plane_axes(axis)
    pts, rots = [], []
    ai = {"x": 0, "y": 1, "z": 2}[_axis(axis)]
    for i in range(int(count)):
        ang = math.radians(start_deg + 360.0 * i / int(count))
        q = list(c)
        q[u] += radius * math.cos(ang)
        q[v] += radius * math.sin(ang)
        pts.append(tuple(q))
        r = [0.0, 0.0, 0.0]
        if rot is not None:
            r = list(_vec3(rot, "rot"))
        if face_outward:
            r[ai] += math.degrees(ang)
        rots.append(tuple(r))
    return inst(name, p, pts, rot=rots if (rot is not None or face_outward) else None, group=group)


def rivets(name, positions=None, *, r=0.02, h=0.012, axis="z", center=None, radius=None, count=None,
           start=None, end=None, start_deg=0.0, mat=None, group=None, proto=None) -> str:
    """Bolts / rivets as instances of one small cylinder.

    Give explicit positions=[(x,y,z), ...], or a ring (center, radius, count, axis), or a line (start, end, count).
    """
    a = _axis(axis)
    if positions is None:
        if center is not None and radius is not None and count:
            c = _vec3(center, "center")
            u, v = _plane_axes(a)
            positions = []
            for i in range(int(count)):
                ang = math.radians(start_deg + 360.0 * i / int(count))
                q = list(c)
                q[u] += radius * math.cos(ang)
                q[v] += radius * math.sin(ang)
                positions.append(tuple(q))
        elif start is not None and end is not None and count:
            s0, s1 = _vec3(start, "start"), _vec3(end, "end")
            n = int(count)
            positions = [tuple(s0[k] + (s1[k] - s0[k]) * (i / (n - 1) if n > 1 else 0) for k in range(3))
                         for i in range(n)]
        else:
            raise ValueError("rivets() needs positions=, or center=/radius=/count=, or start=/end=/count=")
    if proto is None:
        kw = f", axis={a}" if a != "z" else ""
        proto = f"cyl({_num(r)}, {_num(h)}, segs=12{kw})"
    p = _proto(proto, mat, prefix="_rivet")
    return inst(name, p, list(positions), group=group)


def mirror_x(name, source, mat=None, group=None, pivot=None) -> str:
    """Create a copy of an existing part mirrored across the YZ plane (x -> -x)."""
    # sculta's mirror(x) keeps the original AND adds the mirrored copy; scale(-1, 1, 1) mirrors only.
    return part(name, f"{source} | scale(-1, 1, 1)", mat=mat, group=group, pivot=pivot)


def track_loop(name, length, height, width, x=0.0, y=0.0, z=None, thickness=None, mat=None, group=None,
               pads=0, pad_thickness=None, pad_name=None) -> str:
    """A closed caterpillar track belt in the XZ plane (stadium loop: two straight runs + two rounded ends).

    length = distance between the end-wheel centers, height = outer belt height, width = belt width along Y.
    z = height of the loop center (default height/2). Optional pads: pads > 0 adds that many track shoes
    around the loop as instances named pad_name (default "<name>_pads").
    """
    t = thickness if thickness is not None else max(0.02, height * 0.08)
    zc = height / 2.0 if z is None else z
    r_out = height / 2.0
    r_in = r_out - t
    half = length / 2.0
    belt_expr = (f"box({_num(length)}, {_num(width)}, {_num(height)})"
                 f" | add(cyl({_num(r_out)}, {_num(width)}, axis=y), at=[({_num(-half)}, 0, 0), ({_num(half)}, 0, 0)])"
                 f" | cut(box({_num(length)}, {_num(width + 2 * t)}, {_num(2 * r_in)}))"
                 f" | cut(cyl({_num(r_in)}, {_num(width + 2 * t)}, axis=y), at=[({_num(-half)}, 0, 0), ({_num(half)}, 0, 0)])"
                 )
    n = part(name, belt_expr, mat=mat, pos=(x, y, zc), group=group)
    if pads and pads > 0:
        pt = pad_thickness if pad_thickness is not None else t * 0.8
        per = 2 * length + 2 * math.pi * r_out
        pts, rots = [], []
        for i in range(int(pads)):
            s = per * (i + 0.5) / int(pads)
            rr = r_out + pt / 2.0
            if s < length:  # bottom run, left -> right
                px, pz, ang = -half + s, -rr, 0.0
            elif s < length + math.pi * r_out:  # right arc, from bottom to top
                a = -math.pi / 2 + (s - length) / r_out
                px, pz, ang = half + rr * math.cos(a), rr * math.sin(a), math.degrees(a) + 90
            elif s < 2 * length + math.pi * r_out:  # top run, right -> left
                px, pz, ang = half - (s - length - math.pi * r_out), rr, 0.0
            else:  # left arc, top to bottom
                a = math.pi / 2 + (s - 2 * length - math.pi * r_out) / r_out
                px, pz, ang = -half + rr * math.cos(a), rr * math.sin(a), math.degrees(a) + 90
            pts.append((x + px, y, zc + pz))
            rots.append((0.0, ang, 0.0))
        proto = _proto(f"box({_num(per / int(pads) * 0.85)}, {_num(width * 1.05)}, {_num(pt)})", mat, prefix="_pad")
        inst(pad_name or f"{name}_pads", proto, pts, rot=rots, group=group)
    return n


# ------------------------------------------------------------------ v0.7.0: expressions and extra pipes
def _ex(v) -> str:
    """A sculta expression: strings pass through verbatim, numbers/tuples/lists are formatted."""
    if isinstance(v, str):
        return v.strip()
    return _fmt(v)


def _kw(pairs) -> str:
    return "".join(f", {k}={v}" for k, v in pairs if v is not None)


def _dir(v) -> str:
    if isinstance(v, str):
        d = v.strip()
        if d.lstrip("-").lower() in ("x", "y", "z"):
            return d.lower()
        return _fmt(d)
    return _fmt(_vec3(v, "direction"))


def _axis_or_vec(v) -> str:
    if isinstance(v, str):
        return _axis(v)
    return _fmt(_vec3(v, "axis"))


def _sel(sel) -> str:
    """Selector for bevel/extrude/inset/grid_on/mat faces: bare identifiers pass through."""
    return str(sel).strip()


def pipe_steps(*steps) -> list[str]:
    """Normalize pipe steps ('| bevel(all, 0.1)' or 'bevel(all, 0.1)') into a list."""
    out = []
    for s in steps:
        if s is None:
            continue
        if isinstance(s, (list, tuple)):
            out.extend(pipe_steps(*s))
            continue
        t = str(s).strip()
        if t.startswith("|"):
            t = t[1:].strip()
        if t:
            out.append(t)
    return out


def chain(expr, *steps) -> str:
    """expr | step | step ... as a sculta expression string."""
    return " | ".join([_ex(expr)] + pipe_steps(*steps))


def _finish(name, expr, pipes=None, mat=None, pos=None, rot=None, scale=None, bevel=None, group=None,
            pivot=None, extra_pipes=None) -> str:
    extra = pipe_steps(pipes, extra_pipes)
    return part(name, expr, mat=mat, pos=pos, rot=rot, scale=scale, bevel=bevel, group=group, pivot=pivot,
                extra_pipes=extra or None)


# ------------------------------------------------------------------ v0.7.0: smooth booleans
def smooth_add(name, base, other, r, voxel_size=None, pipes=None, **kw) -> str:
    """C1 smooth-filleted union of `base` and `other` (fillet radius r), watertight."""
    return _finish(name, f"{_ex(base)} | smooth_add({_ex(other)}, {_num(r)}{_kw([('voxel_size', None if voxel_size is None else _num(voxel_size))])})",
                   pipes, **kw)


def smooth_cut(name, base, other, r, voxel_size=None, pipes=None, **kw) -> str:
    """C1 smooth-filleted subtraction of `other` from `base` (fillet radius r)."""
    return _finish(name, f"{_ex(base)} | smooth_cut({_ex(other)}, {_num(r)}{_kw([('voxel_size', None if voxel_size is None else _num(voxel_size))])})",
                   pipes, **kw)


def smooth_intersect(name, base, other, r, voxel_size=None, pipes=None, **kw) -> str:
    """C1 smooth-filleted intersection of `base` and `other`."""
    return _finish(name, f"{_ex(base)} | smooth_intersect({_ex(other)}, {_num(r)}{_kw([('voxel_size', None if voxel_size is None else _num(voxel_size))])})",
                   pipes, **kw)


# ------------------------------------------------------------------ v0.7.0: deformations and solidify
DEFORM_KINDS = ("bend", "twist", "taper", "shear", "curve", "lattice", "noise")


def deform_step(kind, axis=None, angle=None, factor=None, dir=None, subdivs=None, path=None, corners=None,
                amount=None, scale=None, octaves=None, seed=None) -> str:
    """Return a `deform("kind", ...)` pipe step."""
    k = str(kind).strip().strip('"').lower()
    if k not in DEFORM_KINDS:
        raise ValueError(f"deform kind must be one of {DEFORM_KINDS}, got {kind!r}")
    args = [_fmt(k)]
    if axis is not None:
        args.append(f"axis={_axis(axis)}")
    if angle is not None:
        args.append(f"angle={_num(angle)}")
    if factor is not None:
        args.append(f"factor={_num(factor)}")
    if dir is not None:
        args.append(f"dir={_dir(dir)}")
    if subdivs is not None:
        args.append(f"subdivs={int(subdivs)}")
    if path is not None:
        args.append("path=" + (path.strip() if isinstance(path, str) else _pts(path)))
    if corners is not None:
        c = list(corners)
        if len(c) != 8:
            raise ValueError("lattice corners must be 8 points in bit order 000,100,010,110,001,101,011,111")
        args.append("corners=" + _pts(c))
    if amount is not None:
        args.append(f"amount={_num(amount)}")
    if scale is not None:
        args.append(f"scale={_num(scale)}")
    if octaves is not None:
        args.append(f"octaves={int(octaves)}")
    if seed is not None:
        args.append(f"seed={int(seed)}")
    return "deform(" + ", ".join(args) + ")"


def deform(name, source, kind, pipes=None, axis=None, angle=None, factor=None, dir=None, subdivs=None, path=None,
           corners=None, amount=None, deform_scale=None, octaves=None, seed=None, **kw) -> str:
    """Deform an existing part/expression: bend, twist, taper, shear, curve, lattice or noise."""
    step = deform_step(kind, axis=axis, angle=angle, factor=factor, dir=dir, subdivs=subdivs, path=path,
                       corners=corners, amount=amount, scale=deform_scale, octaves=octaves, seed=seed)
    return _finish(name, chain(source, step), pipes, **kw)


def solidify_step(t, offset=None, open_top=None) -> str:
    return "solidify(" + _num(t) + _kw([("offset", None if offset is None else _num(offset)),
                                      ("open_top", None if open_top is None else _num(bool(open_top)))]) + ")"


def solidify(name, source, t, offset=None, open_top=None, pipes=None, **kw) -> str:
    """Vertex-normal offset shell of thickness t (safe on concave/curved shapes)."""
    return _finish(name, chain(source, solidify_step(t, offset, open_top)), pipes, **kw)


# ------------------------------------------------------------------ v0.7.0: primitives, curves, 2D sketches
def gear(name, teeth, module=1.0, h=1.0, pressure_angle=None, bore=None, pipes=None, **kw) -> str:
    """Involute spur gear (tooth 0 on +X)."""
    e = (f"gear({int(teeth)}, module={_num(module)}, h={_num(h)}"
         + _kw([("pressure_angle", None if pressure_angle is None else _num(pressure_angle)),
                ("bore", None if bore is None else _num(bore))]) + ")")
    return _finish(name, e, pipes, **kw)


def thread(name, r0, r1, pitch, turns, pipes=None, **kw) -> str:
    """Helical screw thread solid (r0 minor radius, r1 major radius)."""
    return _finish(name, f"thread({_num(r0)}, {_num(r1)}, {_num(pitch)}, {_num(turns)})", pipes, **kw)


def nurbs(points, degree=None, segs=None, weights=None) -> str:
    """NURBS 3D path expression (feed into tube(), sweep() or deform curve path=)."""
    return ("nurbs(" + _pts(points) + _kw([("degree", None if degree is None else int(degree)),
                                         ("segs", None if segs is None else int(segs)),
                                         ("weights", None if weights is None else "[" + ", ".join(_num(w) for w in weights) + "]")])
            + ")")


def nurbs_tube(name, points, r=0.08, degree=None, segs=None, weights=None, pipes=None, **kw) -> str:
    """Round tube of radius r along a NURBS curve through `points`."""
    return _finish(name, f"tube({nurbs(points, degree, segs, weights)}, r={_num(r)})", pipes, **kw)


def facets(name, points, faces, t=None, offset=None, tags=None, pipes=None, **kw) -> str:
    """Faceted polyhedron from 3D corners and face index lists (faces must be lists, e.g. [[0, 2, 1], ...])."""
    fs = "[" + ", ".join("[" + ", ".join(str(int(i)) for i in f) + "]" for f in faces) + "]"
    e = ("facets(" + _pts(points) + ", " + fs
         + _kw([("t", None if t is None else _num(t)), ("offset", None if offset is None else _num(offset)),
                ("tags", None if tags is None else "[" + ", ".join(_fmt(str(x)) for x in tags) + "]")]) + ")")
    return _finish(name, e, pipes, **kw)


def loft(name, sections, segs=None, t=None, pipes=None, **kw) -> str:
    """Loft through sections [(z, [(x, y), ...]), ...]; t= wall thickness for a hollow loft."""
    secs = "[" + ", ".join(f"({_num(z)}, {_pts(pts)})" for z, pts in sections) + "]"
    e = "loft(" + secs + _kw([("segs", None if segs is None else int(segs)), ("t", None if t is None else _num(t))]) + ")"
    return _finish(name, e, pipes, **kw)


def _at2(at):
    return None if at is None else _fmt((float(at[0]), float(at[1])))


def ellipse2d(rx, ry, at=None, segs=None) -> str:
    return "ellipse2d(" + _num(rx) + ", " + _num(ry) + _kw([("at", _at2(at)), ("segs", None if segs is None else int(segs))]) + ")"


def rect2d(w, h, at=None, r=None) -> str:
    return "rect2d(" + _num(w) + ", " + _num(h) + _kw([("at", _at2(at)), ("r", None if r is None else _num(r))]) + ")"


def circle2d(r, at=None, segs=None) -> str:
    return "circle2d(" + _num(r) + _kw([("at", _at2(at)), ("segs", None if segs is None else int(segs))]) + ")"


def slot2d(length, width, at=None) -> str:
    return "slot2d(" + _num(length) + ", " + _num(width) + _kw([("at", _at2(at))]) + ")"


def offset2d(profile, d, join=None, segs=None) -> str:
    return chain(profile, "offset2d(" + _num(d) + _kw([("join", None if join is None else _fmt(str(join))),
                                                     ("segs", None if segs is None else int(segs))]) + ")")


def union2d(a, b) -> str:
    return chain(a, f"union2d({_ex(b)})")


def cut2d(a, b) -> str:
    return chain(a, f"cut2d({_ex(b)})")


def intersect2d(a, b) -> str:
    return chain(a, f"intersect2d({_ex(b)})")


def _is_point_list(v) -> bool:
    return (isinstance(v, (list, tuple)) and len(v) > 0
            and all(isinstance(p, (list, tuple)) for p in v))


def _corner_pts(points) -> str:
    out = []
    for p in points:
        p = tuple(p)
        if len(p) not in (2, 3):
            raise ValueError(f"fillet2d points must be (x, y) or (x, y, r), got {p!r}")
        out.append("(" + ", ".join(_num(c) for c in p) + ")")
    return "[" + ", ".join(out) + "]"


def fillet2d_corners(points, radii=None, r=None, segs=None, closed=None) -> str:
    """Per-corner fillet of a point list (sculta 0.5.1): fillet2d([(x, y, r), ...], r=, segs=, closed=).

    points: [(x, y), ...] or [(x, y, r), ...]; radii: optional per-corner radius list (one per point),
    zipped into the points. r= is the default radius for (x, y) points. closed=False fillets an open
    polyline (its two end points are kept sharp) and returns the rounded polyline.
    """
    pts = [tuple(p) for p in points]
    if radii is not None:
        radii = list(radii)
        if len(radii) != len(pts):
            raise ValueError(f"radii must have one value per point ({len(pts)}), got {len(radii)}")
        pts = [(p[0], p[1], radii[i]) for i, p in enumerate(pts)]
    return ("fillet2d(" + _corner_pts(pts)
            + _kw([("r", None if r is None else _num(r)),
                   ("segs", None if segs is None else int(segs)),
                   ("closed", None if closed is None else _num(bool(closed)))]) + ")")


def fillet2d(profile, r=None, segs=None, closed=None, radii=None) -> str:
    """Round the corners of a 2D profile.

    Backward compatible: fillet2d(profile, r, segs=) -> profile | fillet2d(r, segs=).
    sculta 0.5.1 additions:
    - per-corner radii: pass a point list with radii, fillet2d([(x, y, r), ...], segs=), or a
      separate radii=[...] list, or r=[...]; returns fillet2d([(x, y, r), ...], ...).
    - open polylines: fillet2d(points, r=..., closed=False) returns the rounded open polyline.
    - a bare point list without r uses the per-corner form with default radius 0 for (x, y) points.
    """
    if isinstance(r, (list, tuple)):
        if radii is not None:
            raise ValueError("pass per-corner radii either as r=[...] or radii=[...], not both")
        radii, r = list(r), None
    if _is_point_list(profile):
        has_corner_r = any(len(tuple(p)) == 3 for p in profile)
        if has_corner_r or radii is not None or closed is not None or r is None:
            return fillet2d_corners(profile, radii=radii, r=r, segs=segs, closed=closed)
        return chain(_pts(profile), f"fillet2d({_num(r)}" + _kw([("segs", None if segs is None else int(segs))]) + ")")
    if radii is not None or closed is not None:
        raise ValueError("per-corner radii / closed= need a list of (x, y) points as the profile")
    if r is None:
        raise ValueError("fillet2d needs a radius r")
    return chain(profile, f"fillet2d({_num(r)}" + _kw([("segs", None if segs is None else int(segs))]) + ")")


def extrude_profile(name, profile, z0=0.0, z1=1.0, pipes=None, plane=None, **kw) -> str:
    """Extrude a 2D profile expression (from ellipse2d/union2d/fillet2d/...) from z0 to z1.

    plane=None or "xy": along Z (legacy). plane="xz": the profile is drawn in XZ and extruded along Y;
    plane="yz": drawn in YZ and extruded along X (sculta 0.5.1), so no rot() is needed.
    """
    pl = _plane(plane)
    if pl is None or pl == "xy":
        e = f"{_ex(profile)} | extrude2d({_num(z0)}, {_num(z1)})"
    else:
        e = f'{_ex(profile)} | extrude2d({_num(z0)}, {_num(z1)}, plane="{pl}")'
    return _finish(name, e, pipes, **kw)


# ------------------------------------------------------------------ v0.8.0: map_surface (sculta 0.5.1)
MAP_SURFACE_MODES = ("project", "wrap", "radial")
MAP_SURFACE_ANCHORS = ("base", "center", "top")
_MAP_DIRS = ("x", "+x", "-x", "y", "+y", "-y", "z", "+z", "-z", "top", "bottom", "front", "back", "left", "right")


def _map_dir(d) -> str:
    if isinstance(d, str):
        s = d.strip().strip('"').strip("'").lower()
        if s not in _MAP_DIRS:
            raise ValueError(f"map_surface dir must be one of {_MAP_DIRS} or a vector (x, y, z), got {d!r}")
        return _fmt(s)
    return _fmt(_vec3(d, "dir"))


def map_surface_step(target, mode=None, dir=None, axis=None, offset=None, anchor=None, angle=None,
                     span=None, subdivs=None) -> str:
    """Return a map_surface(target, ...) pipe step (sculta 0.5.1).

    Maps the piped flat detail mesh (knurling, ribs, text3d, vents, ...) onto the curved target mesh:
    mode="project" (orthographic from dir, default), "wrap" (cylindrical around axis) or "radial"
    (spherical toward the target center). offset shifts along the surface normal (negative embeds the
    detail for a clean add/cut); anchor="base"|"center"|"top" picks which detail height sits at the
    surface; angle/span (degrees) place and stretch a wrap; subdivs refines the detail first.
    """
    args = [_ex(target)]
    if mode is not None:
        m = str(mode).strip().strip('"').lower()
        if m not in MAP_SURFACE_MODES:
            raise ValueError(f"map_surface mode must be one of {MAP_SURFACE_MODES}, got {mode!r}")
        args.append(f"mode={_fmt(m)}")
    if dir is not None:
        args.append("dir=" + _map_dir(dir))
    if axis is not None:
        args.append(f"axis={_axis(axis)}")
    if offset is not None:
        args.append(f"offset={_num(offset)}")
    if anchor is not None:
        a = str(anchor).strip().strip('"').lower()
        if a not in MAP_SURFACE_ANCHORS:
            raise ValueError(f"map_surface anchor must be one of {MAP_SURFACE_ANCHORS}, got {anchor!r}")
        args.append(f"anchor={_fmt(a)}")
    if angle is not None:
        args.append(f"angle={_num(angle)}")
    if span is not None:
        args.append(f"span={_num(span)}")
    if subdivs is not None:
        args.append(f"subdivs={int(subdivs)}")
    return "map_surface(" + ", ".join(args) + ")"


def map_surface(name, detail, target, mode=None, dir=None, axis=None, offset=None, anchor=None, angle=None,
                span=None, subdivs=None, pipes=None, **kw) -> str:
    """Create part name = detail | map_surface(target, ...) (see map_surface_step)."""
    step = map_surface_step(target, mode=mode, dir=dir, axis=axis, offset=offset, anchor=anchor, angle=angle,
                            span=span, subdivs=subdivs)
    return _finish(name, chain(detail, step), pipes, **kw)


def inset_step(faces, amt, depth=None) -> str:
    return f"inset({_sel(faces)}, {_num(amt)}" + _kw([("depth", None if depth is None else _num(depth))]) + ")"


def inset(name, source, faces, amt, depth=None, pipes=None, **kw) -> str:
    """Inset faces (top|bottom|sides|all) by amt, optionally pushed in/out by depth."""
    return _finish(name, chain(source, inset_step(faces, amt, depth)), pipes, **kw)


def extrude_faces_step(faces, d) -> str:
    return f"extrude({_sel(faces)}, {_num(d)})"


def extrude_faces(name, source, faces, d, pipes=None, **kw) -> str:
    """Extrude selected faces by distance d."""
    return _finish(name, chain(source, extrude_faces_step(faces, d)), pipes, **kw)


def grid_on_step(faces, du, dv, w=None, d=None, origin=None, offset=None) -> str:
    return (f"grid_on({_sel(faces)}, du={_num(du)}, dv={_num(dv)}"
            + _kw([("w", None if w is None else _num(w)), ("d", None if d is None else _num(d)),
                   ("origin", None if origin is None else _fmt(_vec3(origin, "origin"))),
                   ("offset", None if offset is None else _num(offset))]) + ")")


def grid_on(name, source, faces, du, dv, w=None, d=None, origin=None, offset=None, pipes=None, **kw) -> str:
    """Raised grid/rib pattern on selected faces."""
    return _finish(name, chain(source, grid_on_step(faces, du, dv, w, d, origin, offset)), pipes, **kw)


# ------------------------------------------------------------------ v0.7.0: shading and mesh ops
def smooth_step(angle=None, weighted=None) -> str:
    return "smooth(" + ", ".join(x for x in [None if angle is None else _num(angle),
                                             None if weighted is None else "weighted=" + _num(bool(weighted))] if x) + ")"


def smooth(name, source, angle=None, weighted=None, pipes=None, **kw) -> str:
    """Auto-smooth normals (angle in degrees, default 35)."""
    return _finish(name, chain(source, smooth_step(angle, weighted)), pipes, **kw)


def flat(name, source, pipes=None, **kw) -> str:
    """Flat shading."""
    return _finish(name, chain(source, "flat()"), pipes, **kw)


def repair_step(weld_tol=None, fill_holes=None, fix_winding=None) -> str:
    return "repair(" + ", ".join(x for x in [
        None if weld_tol is None else "weld_tol=" + _num(weld_tol),
        None if fill_holes is None else "fill_holes=" + _num(bool(fill_holes)),
        None if fix_winding is None else "fix_winding=" + _num(bool(fix_winding))] if x) + ")"


def repair(name, source, weld_tol=None, fill_holes=None, fix_winding=None, pipes=None, **kw) -> str:
    """Topology-preserving mesh healing (weld, fill holes, fix winding)."""
    return _finish(name, chain(source, repair_step(weld_tol, fill_holes, fix_winding)), pipes, **kw)


def decimate_step(ratio=None, faces=None) -> str:
    if ratio is None and faces is None:
        return "decimate()"
    return "decimate(" + ", ".join(x for x in [None if ratio is None else "ratio=" + _num(ratio),
                                               None if faces is None else "faces=" + str(int(faces))] if x) + ")"


def decimate(name, source, ratio=None, faces=None, pipes=None, **kw) -> str:
    """QEM decimation keeping the mesh watertight (ratio=0.5 or target faces=)."""
    return _finish(name, chain(source, decimate_step(ratio, faces)), pipes, **kw)


def unwrap(name, source, angle=None, margin=None, pipes=None, **kw) -> str:
    """LSCM UV unwrap into [0,1]^2 (also emits TANGENT)."""
    step = "unwrap(" + ", ".join(x for x in [None if angle is None else "angle=" + _num(angle),
                                             None if margin is None else "margin=" + _num(margin)] if x) + ")"
    return _finish(name, chain(source, step), pipes, **kw)


def tangents(name, source, mode=None, origin=None, axis=None, pipes=None, **kw) -> str:
    step = "tangents(" + ", ".join(x for x in [None if mode is None else "mode=" + _fmt(str(mode)),
                                               None if origin is None else "origin=" + _fmt(_vec3(origin)),
                                               None if axis is None else "axis=" + _axis(axis)] if x) + ")"
    return _finish(name, chain(source, step), pipes, **kw)


def vcolor(name, source, color=None, low=None, high=None, ramp=None, axis=None, **opts) -> str:
    """Bake vertex colors (COLOR_0): flat color=, height ramp low=/high=, or ramp=[(pos, color), ...]."""
    kw = {k: opts.pop(k) for k in list(opts) if k in ("sun", "shadow", "ambient", "steps", "ao", "faces", "multiply")}
    pipes = opts.pop("pipes", None)
    args = []
    if color is not None:
        args.append("color=" + _fmt(tuple(color)))
    if low is not None:
        args.append("low=" + _fmt(tuple(low)))
    if high is not None:
        args.append("high=" + _fmt(tuple(high)))
    if ramp is not None:
        args.append("ramp=[" + ", ".join(f"({_num(p)}, {_fmt(tuple(c))})" for p, c in ramp) + "]")
    if axis is not None:
        args.append("axis=" + _axis(axis))
    for k, v in kw.items():
        args.append(f"{k}={_sel(v) if k == 'faces' else _fmt(v)}")
    return _finish(name, chain(source, "vcolor(" + ", ".join(args) + ")"), pipes, **opts)


def features(part_name) -> str:
    """Expression `features(part)` returning compact CAD facts (use inside assert or raw())."""
    return f"features({_name(part_name)})"


# ------------------------------------------------------------------ v0.7.0: spatial / rig motion contracts
def _assert(expr, message=None) -> None:
    _lines.append("assert " + expr + ("" if message is None else ", " + _fmt(str(message))))


def check(expr, message=None) -> None:
    """Emit `assert <expr>[, "msg"]`. A failing assert is an invariant violation (compile error -> repair)."""
    _assert(str(expr).strip(), message)


def swing_clear(moving, obstacle, origin=None, axis="z", deg=90, steps=None, tol=None, min_clearance=0.0,
                message=None) -> str:
    """Assert that rotating `moving` about the hinge (origin, axis) by deg stays clear of `obstacle`.

    swing_clear returns the minimum clearance along the sweep (negative on collision)."""
    e = (f"swing_clear({_ex(moving)}, {_ex(obstacle)}"
         + _kw([("origin", None if origin is None else _fmt(_vec3(origin, "origin"))),
                ("axis", _axis_or_vec(axis)), ("deg", _num(deg)),
                ("steps", None if steps is None else int(steps)), ("tol", None if tol is None else _num(tol))]) + ")")
    _assert(f"{e} >= {_num(min_clearance)}", message)
    return e


def slide_clear(moving, obstacle, dir=(1, 0, 0), dist=1.0, steps=None, tol=None, min_clearance=0.0,
                message=None) -> str:
    """Assert that sliding `moving` along dir by dist stays clear of `obstacle`."""
    e = (f"slide_clear({_ex(moving)}, {_ex(obstacle)}, dir={_dir(dir)}, dist={_num(dist)}"
         + _kw([("steps", None if steps is None else int(steps)), ("tol", None if tol is None else _num(tol))]) + ")")
    _assert(f"{e} >= {_num(min_clearance)}", message)
    return e


def clearance(a, b, minimum=0.0, message=None) -> str:
    """Assert clearance(a, b) >= minimum (surface distance between two parts)."""
    e = f"clearance({_ex(a)}, {_ex(b)})"
    _assert(f"{e} >= {_num(minimum)}", message)
    return e


def grounded(part_name, z=None, tol=None, message=None) -> str:
    """Assert that a part rests on z (default 0)."""
    e = (f"grounded({_ex(part_name)}" + _kw([("z", None if z is None else _num(z)),
                                            ("tol", None if tol is None else _num(tol))]) + ")")
    _assert(e, message)
    return e


# ------------------------------------------------------------------ v0.7.0: stdlib macros (sculta spec --topic stdlib)
STDLIB_MACROS = {
    "cbore_hole": "def cbore_hole(r_thru, r_head, depth_head, h_total, eps=0.5) = cyl(r_thru, h_total + 2*eps, z0=-eps) | add(cyl(r_head, depth_head + 2*eps, z0=h_total - depth_head))",
    "heatset_boss": "def heatset_boss(r_od, r_insert, h, depth_insert) = cyl(r_od, h, z0=0) | cut(cyl(r_insert, depth_insert + 1, z0=h - depth_insert))",
    "snap_hook": "def snap_hook(len, w, t, barb, lip=1.5) = extrude2d([(0, 0), (len + lip, 0), (len + lip, t), (len, t + barb), (len, t), (0, t)], -w/2, w/2) | rot(90, 0, 0)",
    "gusset": "def gusset(len, h, t) = extrude2d([(0, 0), (len, 0), (0, h)], -t/2, t/2) | rot(90, 0, 0)",
    "pip_hinge_leaf": "def pip_hinge_leaf(r_pin, gap, wall, w_knuckle, l_leaf, t_leaf) = circle2d(r_pin + gap + wall) | union2d(rect2d(l_leaf, t_leaf, at=(r_pin + gap + wall*0.5 + l_leaf/2, 0))) | cut2d(circle2d(r_pin + gap)) | extrude2d(-w_knuckle/2, w_knuckle/2) | rot(0, 90, 0)",
    "d_shaft": "def d_shaft(r, flat_depth, h) = circle2d(r) | cut2d(rect2d(2*r, 2*r, at=(2*r - flat_depth, 0))) | extrude2d(0, h)",
    "oring_groove": "def oring_groove(r_id, width, depth, z0=0) = pipe(r_id + width, r_id, depth, z0=z0)",
}
_macros_used: list[str] = []


def use_macro(macro: str) -> None:
    """Remember a stdlib macro; its `def` line is written before the first statement at render time."""
    if macro not in STDLIB_MACROS:
        raise ValueError(f"unknown stdlib macro {macro!r}")
    if macro not in _macros_used:
        _macros_used.append(macro)


def _call(macro, args, kwargs=None) -> str:
    use_macro(macro)
    a = [_ex(x) for x in args]
    for k, v in (kwargs or {}).items():
        if v is not None:
            a.append(f"{k}={_ex(v)}")
    return f"{macro}(" + ", ".join(a) + ")"


def cbore_hole(r_thru, r_head, depth_head, h_total, eps=None) -> str:
    """Counterbored fastener cutter expression (use as cutter: part | cut(<expr>))."""
    return _call("cbore_hole", [r_thru, r_head, depth_head, h_total], {"eps": eps})


def heatset_boss(name, r_od, r_insert, h, depth_insert, pipes=None, **kw) -> str:
    return _finish(name, _call("heatset_boss", [r_od, r_insert, h, depth_insert]), pipes, **kw)


def snap_hook(name, length, w, t, barb, lip=None, pipes=None, **kw) -> str:
    return _finish(name, _call("snap_hook", [length, w, t, barb], {"lip": lip}), pipes, **kw)


def gusset(name, length, h, t, pipes=None, **kw) -> str:
    return _finish(name, _call("gusset", [length, h, t]), pipes, **kw)


def pip_hinge_leaf(name, r_pin, gap, wall, w_knuckle, l_leaf, t_leaf, pipes=None, **kw) -> str:
    return _finish(name, _call("pip_hinge_leaf", [r_pin, gap, wall, w_knuckle, l_leaf, t_leaf]), pipes, **kw)


def d_shaft(name, r, flat_depth, h, pipes=None, **kw) -> str:
    return _finish(name, _call("d_shaft", [r, flat_depth, h]), pipes, **kw)


def oring_groove(r_id, width, depth, z0=None) -> str:
    """O-ring gland groove cutter expression (use as cutter)."""
    return _call("oring_groove", [r_id, width, depth], {"z0": z0})


def macro_call(macro, *args, **kwargs) -> str:
    """Generic stdlib macro call expression; emits the macro definition once."""
    return _call(macro, list(args), kwargs)


# ------------------------------------------------------------------ math helpers (plain Python floats)
deg = math.degrees
rad = math.radians
sin = math.sin
cos = math.cos
tan = math.tan
sqrt = math.sqrt
atan2 = math.atan2
pi = math.pi


def polar(radius, angle_deg, center=(0.0, 0.0)):
    a = math.radians(angle_deg)
    return (center[0] + radius * math.cos(a), center[1] + radius * math.sin(a))


def linspace(a, b, n):
    n = int(n)
    if n <= 1:
        return [a]
    return [a + (b - a) * i / (n - 1) for i in range(n)]


# ------------------------------------------------------------------ output
def render() -> str:
    head = [STDLIB_MACROS[m] for m in _macros_used]
    return "\n".join(head + _lines) + "\n"


def emit(path: str | None = None) -> str:
    """Write the generated Sculta-Pipe script to model.sculta (or path). Called automatically at exit."""
    global _emitted
    text = render()
    target = path or os.environ.get("SCULTA_DSL_OUT") or "model.sculta"
    with open(target, "w", encoding="utf-8") as f:
        f.write(text)
    _emitted = True
    return text


build = emit


def _auto_emit():
    if not _emitted and _lines:
        try:
            emit()
        except Exception as e:  # noqa: BLE001
            print(f"sculta_dsl: could not write model.sculta: {e}", file=sys.stderr)


atexit.register(_auto_emit)
