"""Render the prepared GLB without passing delivery geometry through the Blender exporter."""
import shutil
import json
import math
import os
import sys
import time

import bpy
from mathutils import Vector

TILE = 512
# Same views as sculta's 2x2 contact sheet (azimuth, elevation in sculta Z-up degrees).
VIEWS = [("Azimuth 40° · Elevation 14°", 40.0, 14.0), ("Azimuth -90° · Elevation 5°", -90.0, 5.0),
         ("Azimuth -140° · Elevation 15°", -140.0, 15.0), ("Azimuth 50° · Elevation 45°", 50.0, 45.0)]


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


def set_sock(bsdf, name, value):
    s = bsdf.inputs.get(name)
    if s is not None:
        s.default_value = value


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
    try:
        scene.cycles.denoiser = "OPENIMAGEDENOISE"
        scene.cycles.use_denoising = True
        stats["denoiser"] = "OPENIMAGEDENOISE"
    except Exception as exc:
        scene.cycles.use_denoising = False
        stats["denoiser"] = None
        stats["denoiser_warning"] = str(exc)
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
    stats = {"blender_version": bpy.app.version_string}
    shutil.copyfile(src, dst)
    if render_png:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.import_scene.gltf(filepath=src)
        stats["objects_imported"] = len(bpy.data.objects)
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
