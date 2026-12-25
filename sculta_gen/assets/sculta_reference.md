# Sculta-Pipe language reference (sculta 0.5.1) — concise cheat sheet for generating .sculta models

Coordinates: **Z-up**, right-handed. Default unit = meters. Ground is usually z = 0.
Rotations `rot(rx, ry, rz)` are in **degrees** around X, Y, Z.

## Statements
- Assignment: `name = expr | op | op` — a pipeline; the `|` may continue on the next line.
- A long expression may continue on the next line with a leading `+` (or after a trailing `+`), e.g. `pts = [(0, 0), (10, 0)]` followed by a new line `  + [(10, 6), (0, 6)]`.
- `#` starts a comment (to end of line). `//` is floor division, NOT a comment. `/* */` is not supported.
- Names starting with `_` (e.g. `_cutter`) are temporary helpers: they are excluded from `--scene` exports/renders.
- Without `--scene`, only the LAST assigned part is exported/rendered. Multi-part models must be evaluated/rendered with `--scene`.
- Macros: `def f(p1, p2=default) = expr` (call as `f(x, ...)` or pipe `x | f(...)`).
- Comprehensions: `[expr for i in range(n)]`, `[expr for i in range(a, b)]`, `[expr for i in range(a, b, s)]`, optional `if cond`.
- Conditionals: `a if c else b`.
- Math: `+ - * / % sqrt sin cos tan asin acos atan atan2 abs pi floor ceil round min max clamp pow rand(i, seed=0)`. The arguments of `sin`, `cos`, `tan` are in **radians**; the results of inverse trig are radians; `rot(rx, ry, rz)` takes **degrees**.
- A list of meshes acts as their boolean union where a mesh is expected.

## Primitives
Common placement kwargs: `at=(x,y,z)` (center) or `at=[(x,y,z), ...]` (batch), `z0=Z` (rest bottom at Z), `rot=(rx,ry,rz)`.
- `box(sx, sy, sz)` — centered at origin unless `at=`/`z0=`.
- `cyl(r, h, segs=32, axis=z)` — `axis` may be `x`, `y`, `z` (quoted `"x"` also accepted). Cylinder is centered along its axis.
- `cone(r0, r1, h, segs=32, axis=z)`, `pipe(r_out, r_in, h, segs=32, axis=z)`
- `sphere(r, segs=32, rings=)`, `icosphere(r, subdiv=1)`, `torus(R, r, segs=32, rings=)`
- `extrude2d(profile_or_points, d0, d1, holes=[[(x,y),...], ...], plane="xy"|"xz"|"yz")` — extrudes a 2D polygon or profile from d0 to d1. `plane="xy"` (default) draws in XY and extrudes along **Z** (`z0=`/`z1=` also work); `plane="xz"` draws the profile as (x, z) and extrudes along **Y**; `plane="yz"` draws it as (y, z) and extrudes along **X**. Prefer `plane=` over a manual `| rot(...)`.
- `revolve([(r,z), ...], segs=32)` — profile revolved around Z.
- `loft([(z, [(x,y), ...]), ...], segs=24)`
- `tube([(x,y,z), ...], r=0.08, closed=false)` — round tube through 3D points (hoses, cables, rails).
- `arc_tube(center=(x,y,z), rx=, rz=, start=-90, end=90, r=0.08)` — elliptical arc tube in the XZ plane.
- `bezier([(x,y,z), ...], segs=24)` — returns a smooth 3D path (list of points) to feed into `tube()` or `sweep()`, e.g. `tube(bezier([(0,0,0),(1,0,2),(3,0,1)]), r=0.05)`.
- `sweep(profile2d, path3d, closed=false, up=)`
- 2D sketch helpers: `rect2d(w, h, at=(0,0), r=0)`, `circle2d(r)`, `slot2d(length, width)`, `regpoly2d(n, r)`, `fillet2d(r, segs=6)`, `chamfer2d(d)`; e.g. `rect2d(60, 40) | fillet2d(6) | extrude2d(0, 5)`.
- Per-corner rounding: `fillet2d([(x, y, r), ...], r=0, segs=4, closed=true)` gives each corner its own radius (the third coordinate; `r=` is the default for plain (x, y) points). `closed=false` rounds an open polyline and returns the rounded polyline (usable as a path).
- `text3d("TEXT", height=0.5, depth=0.1)`
- `sheet([[(x,y,z),...],...], t=0.02)`

## Operations (`mesh | op(...)` or `op(mesh, ...)`)
- Booleans: `add(b, at=)` (union), `cut(b, at=)` (subtract), `intersect(b)`. Cutters should be slightly longer than the target so cuts go cleanly through; overlapping `add()` joins should overlap slightly (e.g. 0.02).
- Modeling: `bevel(edges, w, segs=1)` (edges: `vertical|top_rim|bottom_rim|outer_rim|sharp|all`), `shell(t, open_top=true)`, `mirror(x|y|z)`, `subsurf(levels=1)`.
- Placement: `move(x,y,z)`, `rot(rx,ry,rz)` (degrees), `scale(sx,sy,sz)`, `align(x|y|z, min|center|max, val)`, `on(base)`, `align_z0(z)`.
- Materials (PBR): `mat(name, color=(r,g,b), metallic=0, roughness=0.5)` with sRGB 0..1 colors; `color(r,g,b)`. Optional `alpha=`, `transmission=` (glass).
- Emissive materials: `part | mat("light_headlight", color=(1,1,0.9), emissive=(1,0.95,0.8), emissive_strength=3)`. `emissive=(r,g,b)` is 0..1 per channel; `emissive_strength=` (>= 0, default 1) makes the glow brighter (exported as `KHR_materials_emissive_strength`). `mat()` is a pipe operation on a mesh, not a standalone statement. `mat("name")` with only a name creates a DEFAULT material: to reuse a named material on another part, repeat its full arguments.

## Scenes and instancing
- `part | group("name/sub")` — nested group in the GLB.
- Groups with a pivot: `part | group("turret", pivot=(x,y,z))`, or `group("turret", ["a","b"], pivot=(x,y,z))`. `pivot=` also accepts `"origin"` (default), `"base"`, `"center"`. Nested paths such as `group("turret/barrel", pivot=(x,y,z))` build parent -> child hierarchies. The group becomes a parent glTF node whose origin is the pivot, so rotating the group rotates all descendants around that point.
- Part pivots: `part | pivot((x,y,z))` puts the part's glTF node origin at that world point (hinge/axle), or `part | pivot("base"|"center"|"origin")`; set it last. Apply `pivot(...)` ONLY to movable parts/groups: a scene that uses part pivots keeps one mesh per part (no mesh deduplication), while static repeated parts keep automatic deduplication.
- Coordinates are Sculta Z-up. The GLB is glTF Y-up: sculta `(x, y, z)` -> glTF `(x, z, -y)` (sculta +X -> glTF +X, sculta +Y -> glTF -Z, sculta +Z -> glTF +Y).
- `inst(proto, at=[(x,y,z),...], rot=[(rx,ry,rz),...], group="...")` — many lightweight copies of one prototype (use for repeated parts like bolts, track pads, teeth). `proto` can be a temporary `_name`.
- `del("name")` removes a named part.

## Limits
4096 statements per evaluation; 200k faces per part; lists / `range()` / `at=[...]` up to 512 items; `array()` max 256 copies — prefer `inst()` for large counts.

## Tiny examples (from sculta's own documentation)

Beveled hollow enclosure:
```sculta
enclosure = box(3.0, 2.0, 1.0, z0=0)
  | bevel(vertical, 0.2, segs=3)
  | shell(0.15, open_top=true)
  | mat("anodized_teal", color=(0.18, 0.56, 0.60), metallic=0.7, roughness=0.35)
```

Ceramic mug (shell + arc handle):
```sculta
_body = cyl(0.5, 1.0, segs=32, z0=0) | shell(0.08, open_top=true)
_handle = arc_tube(center=(0.48, 0, 0.5), rx=0.26, rz=0.28, start=-85, end=85, r=0.065)
mug = _body | add(_handle)
  | mat("terracotta", color=(0.72, 0.36, 0.24), metallic=0.0, roughness=0.72)
```

Flange with holes:
```sculta
flange = box(4, 2, 0.4)
  | mat("brushed_steel", color=(0.55, 0.68, 0.85), metallic=0.9, roughness=0.25)
  | cut(cyl(0.5, 1.0))
  | cut(cyl(0.25, 1.0), at=[(-1.4,-0.5,0), (-1.4,0.5,0), (1.4,-0.5,0), (1.4,0.5,0)])
```

Repeated copies:
```sculta
_post = cyl(0.05, 1.0, z0=0) | mat("steel", color=(0.6,0.6,0.62), metallic=0.8, roughness=0.3)
posts = inst(_post, at=[(i * 0.5, 0, 0) for i in range(8)])
```

## Practical tips
- Place parts by computing coordinates explicitly; parts that should touch must share coordinates at the joint.
- To lay a cylinder along X or Y, use `axis=x` / `axis=y` (or `rot`).
- For a side-view profile drawn in the XZ plane (points `(x, z)`) with thickness along Y: use `plane="xz"`, e.g. `extrude2d([(x, z), ...], -thickness/2, thickness/2, plane="xz")` (profile x -> X, profile second coordinate -> Z, extrusion along Y). For an end profile drawn as (y, z), use `plane="yz"` (extrusion along X). Symmetric bounds `-t/2, t/2` center the part.

## More primitives, curves and 2D sketches
- `capsule(r, h)` — capsule of radius r and total height h (rounded ends), centered; accepts `axis=`, `at=`, `z0=`.
- `gear(teeth, module=1.0, h=1.0, pressure_angle=20, bore=0)` — involute spur gear, tooth 0 on +X. Meshing pair: center distance `module*(z1+z2)/2`; rotate the second gear by `180/z2` degrees when z2 is even.
- `thread(r0, r1, pitch, turns)` — helical screw thread solid (r0 minor radius, r1 major radius).
- `nurbs([(x,y,z), ...], degree=3, segs=32, weights=)` — NURBS 3D path for `tube()`, `sweep()` or `deform("curve", path=...)`.
- `facets(points, faces, t=, offset=0, tags=)` — polyhedron from 3D corners and face index LISTS, e.g. `facets([(0,0,0),(1,0,0),(0,1,0),(0,0,1)], [[0,2,1],[0,1,3],[1,2,3],[2,0,3]])`. Faces must be lists (`[...]`), not tuples; keep winding consistent.
- `loft([(z, [(x,y), ...]), ...], segs=24, t=0)` — `t=` > 0 makes a hollow loft with wall thickness t.
- 2D: `ellipse2d(rx, ry, at=, segs=)`, `offset2d(d, join="miter"|"round", segs=)`, `union2d(b)`, `cut2d(b)`, `intersect2d(b)`; e.g. `rect2d(2, 1) | union2d(circle2d(0.8, at=(1, 0))) | cut2d(slot2d(0.5, 0.2)) | extrude2d(0, 0.3)`.

## Surface mapping (map_surface, sculta 0.5.1)
`detail | map_surface(target, mode="project"|"wrap"|"radial", dir="top"|"front"|"back"|"left"|"right"|(x,y,z), axis=z, offset=0.0, anchor="base"|"center"|"top", angle=0, span=0, subdivs=0)` — conforms a flat 3D detail mesh (knurling, checkering, ribs, bezels, `text3d`, vents) to a curved target surface.
- `mode="project"` (default): orthographic projection onto the target from the outward side `dir` (default `top` = +Z).
- `mode="wrap"`: cylindrical wrap around `axis` (detail X -> angle, Y -> axial, Z -> height); `span=` (degrees) stretches the wrap, `span=0` keeps 1:1 arc length; `angle=` rotates it.
- `mode="radial"`: spherical projection toward the target's bounding-box center.
- `offset` shifts along the surface normal; a small negative offset (e.g. -0.1) embeds the detail so a following `add`/`cut` joins cleanly. `anchor` chooses which detail height sits at the surface + offset. `subdivs` refines the detail before mapping.
- `map_surface` is a pipe step on the detail mesh; `target` is a mesh (a temporary `_name` is convenient).
```sculta
_dome = sphere(10, segs=32, rings=16)
proj_bar = box(4, 1.5, 1.0) | map_surface(_dome, mode="project", dir="top", offset=-0.1, subdivs=4)
_cyl = cyl(8, 20, segs=48)
wrap_rib = box(10, 1.2, 1.2) | map_surface(_cyl, mode="wrap", axis=z, offset=-0.1, subdivs=4)
```

## Smooth booleans, deformations, face ops
- Smooth (C1 filleted, watertight) booleans: `a | smooth_add(b, r)`, `a | smooth_cut(b, r)`, `a | smooth_intersect(b, r)` — r is the fillet radius at the junction. Use them for organic blends (limbs into a torso, handles into a body). They are slower and denser than `add`/`cut`.
- `solidify(t, offset=-1.0, open_top=false)` — vertex-normal offset shell, safe on curved/concave shapes.
- `deform("bend"|"twist"|"taper", axis=x|y|z, angle=, factor=, subdivs=)`, `deform("shear", axis=z, factor=|angle=, dir=x|-x|y|-y|z|-z)`, `deform("curve", path=[(x,y,z),...]|bezier(...)|nurbs(...), axis=)`, `deform("lattice", corners=[8 points in bit order 000,100,010,110,001,101,011,111])`, `deform("noise", amount=, scale=, octaves=, seed=)`.
- Face ops: `inset(faces, amt, depth=0)`, `extrude(faces, d)`, `grid_on(faces, du=, dv=, w=0.05, d=0.1)`; faces: `top|bottom|front|back|left|right|sides|all`.
- Bevel edge selectors: `vertical`, `horizontal`, `top_rim`, `bottom_rim`, `outer_rim`, `sharp`, `sharp:<deg>` (quoted, e.g. `bevel("sharp:30", 0.02)`), `seam` (boolean seam edges), `between(a, b)` (e.g. `between(top, sides)`), `boundary` (open boundary edges), `all`. A selector that matches no edge is an error.

## Materials, shading and mesh ops
- `mat(name, color=, metallic=, roughness=, alpha=, transmission=, ior=1.5, double_sided=false, emissive=, emissive_strength=)` — `ior=` for glass refraction, `double_sided=` for thin sheets.
- `smooth(angle=35)` auto-smooth normals; `flat()` flat shading.
- `repair(weld_tol=0.0, fill_holes=true, fix_winding=true)` heals a mesh; `decimate(ratio=0.5)` or `decimate(faces=N)` reduces faces and keeps it watertight.
- `unwrap(angle=45, margin=0.01)` UV unwrap; `tangents(mode="mikk"|"radial")`; `vcolor(color=|low=/high=|ramp=, axis=z, ...)` bakes vertex colors. `features(part)` returns CAD facts (use in `assert`/expressions, not as a pipe op).

## Spatial and motion checks (contracts)
`assert <expr> [, "message"]` fails compilation (invariant violation) when false, so a bad placement is reported back for repair.
- `assert grounded(part, z=0, tol=1e-4)` — part rests on z.
- `assert clearance(a, b) >= 0.01` — surface distance between two parts.
- `assert swing_clear(moving, obstacle, origin=(x,y,z), axis=z, deg=70, steps=24, tol=0) >= 0, "door hits body"` — rotates `moving` around the hinge and returns the minimum clearance (negative = collision).
- `assert slide_clear(moving, obstacle, dir=(1,0,0), dist=0.3, steps=24, tol=0) >= 0` — same for a sliding part (drawer, telescopic boom). `dir` may be `x`, `y`, `z` or a vector.
Use these for rigged doors, lids, drawers, booms and buckets that must move without hitting the body.

## Standard-library macros (define once at the top, then call)
```sculta
def cbore_hole(r_thru, r_head, depth_head, h_total, eps=0.5) = cyl(r_thru, h_total + 2*eps, z0=-eps) | add(cyl(r_head, depth_head + 2*eps, z0=h_total - depth_head))
def heatset_boss(r_od, r_insert, h, depth_insert) = cyl(r_od, h, z0=0) | cut(cyl(r_insert, depth_insert + 1, z0=h - depth_insert))
def snap_hook(len, w, t, barb, lip=1.5) = extrude2d([(0, 0), (len + lip, 0), (len + lip, t), (len, t + barb), (len, t), (0, t)], -w/2, w/2) | rot(90, 0, 0)
def gusset(len, h, t) = extrude2d([(0, 0), (len, 0), (0, h)], -t/2, t/2) | rot(90, 0, 0)
def pip_hinge_leaf(r_pin, gap, wall, w_knuckle, l_leaf, t_leaf) = circle2d(r_pin + gap + wall) | union2d(rect2d(l_leaf, t_leaf, at=(r_pin + gap + wall*0.5 + l_leaf/2, 0))) | cut2d(circle2d(r_pin + gap)) | extrude2d(-w_knuckle/2, w_knuckle/2) | rot(0, 90, 0)
def d_shaft(r, flat_depth, h) = circle2d(r) | cut2d(rect2d(2*r, 2*r, at=(2*r - flat_depth, 0))) | extrude2d(0, h)
def oring_groove(r_id, width, depth, z0=0) = pipe(r_id + width, r_id, depth, z0=z0)
```
`cbore_hole(...)` and `oring_groove(...)` are cutters: `plate | cut(cbore_hole(0.15, 0.3, 0.15, 0.5))`.

## Checking and rendering
- `sculta lint --scene --json --profile visual` (aliases `prop`, `asset`) is the hero-prop / visual-asset lint preset: it keeps the contact graph but does not flag small seated hardware overlaps (pins, screws, sights, inlays). Other presets: `general` (default of the CLI), `mechanical`, `print`. sculta-gen lints with the `visual` profile by default.
- The built-in software renderer uses studio PBR shading (GGX, softbox reflections, ACES tone mapping) and a soft ground contact shadow in ISO views, so `--no-postprocess` previews are closer to the final look.
