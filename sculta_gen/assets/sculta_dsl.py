"""sculta_dsl - parametric helpers that write Sculta-Pipe scripts for sculta 0.5.0.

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
    "deg", "rad", "polar", "linspace", "sin", "cos", "tan", "sqrt", "pi", "atan2",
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
               emissive_strength=None, alpha=None, transmission=None, **extra) -> str:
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


def extrude_poly(name, points, z0=0.0, z1=1.0, holes=None, pos=None, rot=None, bevel=None, mat=None,
                 group=None, pivot=None, scale=None, extra_pipes=None) -> str:
    """Extrude a 2D polygon [(x, y), ...] along Z from z0 to z1 (use rot to orient it otherwise)."""
    hs = f", holes=[{', '.join(_pts(hh) for hh in holes)}]" if holes else ""
    return part(name, f"extrude2d({_pts(points)}, z0={_num(z0)}, z1={_num(z1)}{hs})", mat=mat, pos=pos, rot=rot,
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
    if group is not None:
        args.append(f"group={_fmt(str(group))}")
    _assign(n, "inst(" + ", ".join(args) + ")")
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
    return "\n".join(_lines) + "\n"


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
