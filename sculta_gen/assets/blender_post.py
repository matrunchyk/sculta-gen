"""Headless Blender post-process for sculta-gen (runs inside Blender's Python, not the host).

Usage:
  blender --background --factory-startup --python blender_post.py -- \
      <input_raw.glb> <output_post.glb> [output_render.png] [--tiles-dir DIR] [--samples N] [--json-stats stats.json] [--threads N]

Keeps every object, name, parent/child link and pivot: meshes are never joined.
Per mesh: merge by distance, outward normals, adaptive angle-limited bevel, smooth by angle (37 deg),
weighted normals. Per material: glTF/Three.js friendly PBR polish (glass transmission, paint clearcoat,
metal / rubber ranges, emissive preserved). Optional Cycles CPU 2x2 studio render (4 tiles written to
--tiles-dir, stitched by the host wrapper).
"""
import json
import math
import os
import sys
import time

import bmesh
import bpy
from mathutils import Vector

SMOOTH_ANGLE = math.radians(37.0)
BEVEL_ANGLE = math.radians(30.0)
GLASS_WORDS = ("glass", "window", "windshield", "windscreen", "lens", "visor")
RUBBER_WORDS = ("rubber", "tire", "tyre", "track", "matte")
HIGH_POLY_FACES = 20000
TILE = 512
# Same views as sculta's 2x2 contact sheet (azimuth, elevation in sculta Z-up degrees).
VIEWS = [("Front-left 3/4 (hero)", 40.0, 14.0), ("Right side", -90.0, 5.0),
         ("Rear-right 3/4", -140.0, 15.0), ("Top 3/4", 50.0, 45.0)]


def parse_args(argv):
    args = argv[argv.index("--") + 1:] if "--" in argv else []
    pos, opts = [], {}
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--tiles-dir", "--samples", "--json-stats", "--threads"):
            opts[a[2:]] = args[i + 1]
            i += 2
            continue
        pos.append(a)
        i += 1
    if len(pos) < 2:
        raise SystemExit("usage: blender_post.py -- <in.glb> <out.glb> [render.png] [--tiles-dir D] [--samples N] [--json-stats S]")
    return pos[0], pos[1], (pos[2] if len(pos) > 2 else None), opts


def principled(mat):
    if not mat or not mat.use_nodes or not mat.node_tree:
        return None
    for n in mat.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED":
            return n
    return None


def sock(bsdf, name, default=None):
    s = bsdf.inputs.get(name)
    return s.default_value if s is not None else default


def set_sock(bsdf, name, value):
    s = bsdf.inputs.get(name)
    if s is not None:
        s.default_value = value


def is_glass_material(mat):
    b = principled(mat)
    if b is None:
        return False
    name = (mat.name or "").lower()
    if any(w in name for w in GLASS_WORDS):
        return True
    if float(sock(b, "Alpha", 1.0)) < 0.98:
        return True
    if float(sock(b, "Transmission Weight", 0.0)) > 0.05:
        return True
    return False


def local_dims(obj):
    vs = [Vector(c) for c in obj.bound_box]
    mn = Vector((min(v.x for v in vs), min(v.y for v in vs), min(v.z for v in vs)))
    mx = Vector((max(v.x for v in vs), max(v.y for v in vs), max(v.z for v in vs)))
    sc = obj.scale
    return sorted(abs((mx[i] - mn[i]) * sc[i]) for i in range(3))


def cleanup_mesh(obj, stats):
    me = obj.data
    dims = local_dims(obj)
    nonzero = [d for d in dims if d > 1e-6]
    min_dim = nonzero[0] if nonzero else 0.0
    bm = bmesh.new()
    bm.from_mesh(me)
    before = len(bm.verts)
    bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=max(1e-5, min_dim * 1e-4))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    stats["merged_verts"] += before - len(bm.verts)
    bm.to_mesh(me)
    bm.free()
    me.update()
    return dims, min_dim


def sharp_by_angle(me, angle):
    for p in me.polygons:
        p.use_smooth = True
    bm = bmesh.new()
    bm.from_mesh(me)
    for e in bm.edges:
        if len(e.link_faces) == 2:
            try:
                e.smooth = e.calc_face_angle(0.0) < angle
            except ValueError:
                e.smooth = False
        else:
            e.smooth = False
    bm.to_mesh(me)
    bm.free()
    me.update()


def apply_modifiers(obj):
    """Bake modifiers into the mesh datablock without touching origin, parent or transform."""
    dg = bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(dg)
    new_me = bpy.data.meshes.new_from_object(ev, preserve_all_data_layers=True, depsgraph=dg)
    old = obj.data
    mats = [s.material for s in obj.material_slots]
    obj.modifiers.clear()
    new_me.name = old.name
    obj.data = new_me
    if not new_me.materials:
        for m in mats:
            new_me.materials.append(m)
    if old.users == 0:
        bpy.data.meshes.remove(old)


def process_meshes(stats):
    for obj in list(bpy.data.objects):
        if obj.type != "MESH" or obj.data is None or len(obj.data.polygons) == 0:
            continue
        if obj.data.users > 1:
            obj.data = obj.data.copy()  # instanced meshes: edit each object independently
        stats["meshes"] += 1
        mats = [s.material for s in obj.material_slots if s.material]
        glass = any(is_glass_material(m) for m in mats)
        faces_before = len(obj.data.polygons)
        dims, min_dim = cleanup_mesh(obj, stats)
        nonzero = [d for d in dims if d > 1e-6]
        thin = len(nonzero) >= 2 and nonzero[0] < 0.08 * nonzero[-1]
        bevel = not (glass and thin) and faces_before <= HIGH_POLY_FACES and min_dim > 0.003
        if bevel:
            width = max(0.001, min(0.015, min_dim * 0.025))
            mod = obj.modifiers.new("sg_bevel", "BEVEL")
            mod.limit_method = "ANGLE"
            mod.angle_limit = BEVEL_ANGLE
            mod.use_clamp_overlap = True
            mod.segments = 2
            mod.harden_normals = False
            mod.width = width
            mod.miter_outer = "MITER_ARC"
            stats["beveled"] += 1
        else:
            stats["bevel_skipped"] += 1
        sharp_by_angle(obj.data, SMOOTH_ANGLE)
        wn = obj.modifiers.new("sg_weighted_normal", "WEIGHTED_NORMAL")
        wn.mode = "FACE_AREA"
        wn.keep_sharp = True
        wn.weight = 50
        apply_modifiers(obj)
        sharp_by_angle(obj.data, SMOOTH_ANGLE)
        stats["faces_before"] += faces_before
        stats["faces_after"] += len(obj.data.polygons)


def polish_materials(stats):
    for mat in bpy.data.materials:
        b = principled(mat)
        if b is None:
            continue
        name = (mat.name or "").lower()
        rough = float(sock(b, "Roughness", 0.5))
        metal = float(sock(b, "Metallic", 0.0))
        emis = float(sock(b, "Emission Strength", 0.0))
        ecol = sock(b, "Emission Color", (0, 0, 0, 1))
        emissive = emis > 0 and max(ecol[0], ecol[1], ecol[2]) > 0
        if is_glass_material(mat):
            set_sock(b, "IOR", 1.48)
            set_sock(b, "Roughness", min(rough, 0.08))
            set_sock(b, "Transmission Weight", max(float(sock(b, "Transmission Weight", 0.0)), 0.65))
            try:
                mat.blend_method = "BLEND"
            except Exception:
                pass
            try:
                mat.use_backface_culling = False
            except Exception:
                pass
            stats["glass"].append(mat.name)
        elif name.startswith("paint_") or name.startswith("paint"):
            set_sock(b, "Coat Weight", 0.45)
            set_sock(b, "Coat Roughness", 0.12)
            stats["paint"].append(mat.name)
        elif any(w in name for w in RUBBER_WORDS):
            set_sock(b, "Metallic", 0.0)
            set_sock(b, "Roughness", max(rough, 0.72))
            set_sock(b, "Coat Weight", 0.0)
            stats["rubber"].append(mat.name)
        elif metal >= 0.7:
            if rough < 0.05:  # intentional mirror chrome
                pass
            else:
                set_sock(b, "Roughness", max(0.12, min(0.55, rough)))
            stats["metal"].append(mat.name)
        if emissive:
            stats["emissive"].append(mat.name)  # left untouched


def scene_bounds():
    mn = Vector((1e18, 1e18, 1e18))
    mx = Vector((-1e18, -1e18, -1e18))
    for obj in bpy.data.objects:
        if obj.type != "MESH" or len(obj.data.polygons) == 0:
            continue
        for c in obj.bound_box:
            w = obj.matrix_world @ Vector(c)
            for i in range(3):
                mn[i] = min(mn[i], w[i])
                mx[i] = max(mx[i], w[i])
    if mn.x > mx.x:
        return None
    return mn, mx


def add_area(name, loc, target, size, power, color=(1, 1, 1)):
    ld = bpy.data.lights.new(name, "AREA")
    ld.energy = power
    ld.size = size
    ld.color = color
    ob = bpy.data.objects.new(name, ld)
    bpy.context.scene.collection.objects.link(ob)
    ob.location = loc
    d = Vector(target) - Vector(loc)
    ob.rotation_euler = d.to_track_quat("-Z", "Y").to_euler()
    return ob


def render_tiles(tiles_dir, samples, stats, threads=0):
    scene = bpy.context.scene
    bb = scene_bounds()
    if bb is None:
        raise RuntimeError("empty scene, nothing to render")
    mn, mx = bb
    center = (mn + mx) / 2
    size = mx - mn
    radius = max(size.length / 2, 1e-4)
    diag = max(size.length, 1e-3)

    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = samples
    denoiser_prop = scene.cycles.bl_rna.properties.get("denoiser")
    denoiser_ids = {item.identifier for item in denoiser_prop.enum_items} if denoiser_prop else set()
    if "OPENIMAGEDENOISE" in denoiser_ids:
        try:
            scene.cycles.denoiser = "OPENIMAGEDENOISE"
            scene.cycles.use_denoising = True
            stats["denoiser"] = "OPENIMAGEDENOISE"
        except Exception as exc:
            scene.cycles.use_denoising = False
            stats["denoiser"] = None
            stats["denoiser_warning"] = str(exc)
    else:
        scene.cycles.use_denoising = False
        stats["denoiser"] = None
    scene.cycles.max_bounces = 4
    scene.cycles.glossy_bounces = 2
    scene.cycles.transmission_bounces = 4
    scene.cycles.transparent_max_bounces = 4
    scene.cycles.use_adaptive_sampling = True
    scene.render.resolution_x = TILE
    scene.render.resolution_y = TILE
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.film_transparent = False
    threads = int(threads or 0)
    if threads > 0:
        scene.render.threads_mode = "FIXED"
        scene.render.threads = threads
    else:
        scene.render.threads_mode = "AUTO"
    stats["threads_mode"] = scene.render.threads_mode
    stats["threads"] = scene.render.threads if threads > 0 else None
    try:
        scene.view_settings.view_transform = "AgX"
    except Exception:
        pass

    world = bpy.data.worlds.new("sg_studio")
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    bg.inputs[0].default_value = (0.80, 0.81, 0.83, 1.0)
    bg.inputs[1].default_value = 0.9
    scene.world = world

    # ground plane for soft contact shadows
    bpy.ops.mesh.primitive_plane_add(size=diag * 40, location=(center.x, center.y, mn.z - diag * 0.002))
    ground = bpy.context.active_object
    gm = bpy.data.materials.new("sg_ground")
    gm.use_nodes = True
    gb = principled(gm)
    set_sock(gb, "Base Color", (0.78, 0.79, 0.81, 1.0))
    set_sock(gb, "Roughness", 0.85)
    ground.data.materials.append(gm)

    p = diag * diag  # area light power scales with distance^2
    c = tuple(center)
    add_area("sg_key", (center.x + diag * 1.2, center.y - diag * 1.4, center.z + diag * 1.8), c, diag * 1.6, 260 * p, (1.0, 0.97, 0.92))
    add_area("sg_fill", (center.x - diag * 1.6, center.y - diag * 0.8, center.z + diag * 0.7), c, diag * 2.2, 90 * p, (0.92, 0.95, 1.0))
    add_area("sg_rim", (center.x - diag * 0.6, center.y + diag * 1.8, center.z + diag * 1.4), c, diag * 1.2, 180 * p, (0.95, 0.97, 1.0))

    cam_data = bpy.data.cameras.new("sg_cam")
    fov = 34.0
    cam_data.sensor_fit = "VERTICAL"
    cam_data.angle_y = math.radians(fov)
    cam_data.clip_start = max(diag * 0.001, 1e-4)
    cam_data.clip_end = diag * 100
    cam = bpy.data.objects.new("sg_cam", cam_data)
    scene.collection.objects.link(cam)
    scene.camera = cam
    half = math.radians(fov) / 2
    dist = radius / math.sin(half) * 1.06
    os.makedirs(tiles_dir, exist_ok=True)
    tiles = []
    for i, (label, az, el) in enumerate(VIEWS):
        a, e = math.radians(az), math.radians(el)
        eye = Vector((center.x + dist * math.cos(e) * math.cos(a),
                      center.y + dist * math.cos(e) * math.sin(a),
                      center.z + dist * math.sin(e)))
        cam.location = eye
        cam.rotation_euler = (center - eye).to_track_quat("-Z", "Y").to_euler()
        path = os.path.join(tiles_dir, f"tile{i}.png")
        scene.render.filepath = path
        try:
            bpy.ops.render.render(write_still=True)
        except RuntimeError as exc:
            msg = str(exc).lower()
            if scene.cycles.use_denoising and ("denois" in msg or "oidn" in msg or "openimagedenoise" in msg):
                scene.cycles.use_denoising = False
                stats["denoiser"] = None
                stats["denoiser_warning"] = str(exc)
                bpy.ops.render.render(write_still=True)
            else:
                raise
        tiles.append({"label": label, "path": path})
    stats["tiles"] = tiles


def main():
    t0 = time.time()
    src, dst, render_png, opts = parse_args(sys.argv)
    stats = {"blender_version": bpy.app.version_string, "meshes": 0, "beveled": 0, "bevel_skipped": 0,
             "merged_verts": 0, "faces_before": 0, "faces_after": 0,
             "glass": [], "paint": [], "rubber": [], "metal": [], "emissive": []}
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.gltf(filepath=src)
    stats["objects_imported"] = len(bpy.data.objects)
    process_meshes(stats)
    polish_materials(stats)
    bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB", export_normals=True, export_materials="EXPORT",
                              export_extras=True, export_draco_mesh_compression_enable=False, export_apply=True,
                              export_cameras=False, export_lights=False, export_yup=True)
    stats["postprocess_elapsed_s"] = round(time.time() - t0, 2)
    stats["render_elapsed_s"] = None
    if render_png:
        t1 = time.time()
        render_tiles(opts.get("tiles-dir") or os.path.dirname(os.path.abspath(render_png)),
                     int(opts.get("samples", 16)), stats, int(opts.get("threads", 0) or 0))
        stats["render_elapsed_s"] = round(time.time() - t1, 2)
    stats["ok"] = os.path.exists(dst) and os.path.getsize(dst) > 0
    if opts.get("json-stats"):
        with open(opts["json-stats"], "w") as f:
            json.dump(stats, f, indent=2)
    print("SCULTA_BLENDER_STATS " + json.dumps({k: v for k, v in stats.items() if k != "tiles"}))


main()
