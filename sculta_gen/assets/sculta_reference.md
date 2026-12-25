# Sculta-Pipe language reference (sculta 0.5.0) — concise cheat sheet for generating .sculta models

Coordinates: **Z-up**, right-handed. Default unit = meters. Ground is usually z = 0.
Rotations `rot(rx, ry, rz)` are in **degrees** around X, Y, Z.

## Statements
- Assignment: `name = expr | op | op` — a pipeline; the `|` may continue on the next line.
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
- `extrude2d([(x,y), ...], z0=0, z1=1, holes=[[(x,y),...], ...])` — extrudes a 2D polygon along **Z** from z0 to z1. Use `| rot(...)` to orient it otherwise.
- `revolve([(r,z), ...], segs=32)` — profile revolved around Z.
- `loft([(z, [(x,y), ...]), ...], segs=24)`
- `tube([(x,y,z), ...], r=0.08, closed=false)` — round tube through 3D points (hoses, cables, rails).
- `arc_tube(center=(x,y,z), rx=, rz=, start=-90, end=90, r=0.08)` — elliptical arc tube in the XZ plane.
- `bezier([(x,y,z), ...], segs=24)` — returns a smooth 3D path (list of points) to feed into `tube()` or `sweep()`, e.g. `tube(bezier([(0,0,0),(1,0,2),(3,0,1)]), r=0.05)`.
- `sweep(profile2d, path3d, closed=false, up=)`
- 2D sketch helpers: `rect2d(w, h, at=(0,0), r=0)`, `circle2d(r)`, `slot2d(length, width)`, `regpoly2d(n, r)`, `fillet2d(r)`, `chamfer2d(d)`; e.g. `rect2d(60, 40) | fillet2d(6) | extrude2d(0, 5)`.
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
- For a side-view profile drawn in the XZ plane (points `(x, z)`) with thickness along Y: write it as `extrude2d([(x, z), ...], 0, thickness)` and then `| rot(90, 0, 0)`. After that rotation the profile's second coordinate becomes Z and the extrusion runs along -Y (bbox y from -thickness to 0); `move()` it afterwards to center it.
