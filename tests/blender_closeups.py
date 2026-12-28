"""Matched close-up Cycles renders for raw / default / bevel GLBs. Run inside Blender."""

import json
import math
import os
import sys

import bpy
from mathutils import Vector

TILE = 512
# Close-ups: glass, highlight/normal, trim/gap, bevel-eligible edge.
SHOTS = [
    ("glass", (0.18, 0.0, 0.62), 28.0, 8.0, 0.55),
    ("highlight", (0.0, 0.0, 0.45), 40.0, 18.0, 1.15),
    ("trim_gap", (0.35, 0.38, 0.40), 25.0, 10.0, 0.7),
    ("bevel_edge", (0.85, -0.35, 0.28), -50.0, 12.0, 0.5),
]


def parse_args(argv):
    args = argv[argv.index("--") + 1 :] if "--" in argv else []
    if len(args) < 2:
        raise SystemExit("usage: blender_closeups.py -- <in.glb> <out_dir>")
    return args[0], args[1]


def bounds():
    mn = Vector((1e18, 1e18, 1e18))
    mx = Vector((-1e18, -1e18, -1e18))
    for obj in bpy.data.objects:
        if obj.type != "MESH":
            continue
        for c in obj.bound_box:
            w = obj.matrix_world @ Vector(c)
            for i in range(3):
                mn[i] = min(mn[i], w[i])
                mx[i] = max(mx[i], w[i])
    return mn, mx


def main():
    src, out_dir = parse_args(sys.argv)
    os.makedirs(out_dir, exist_ok=True)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.gltf(filepath=src)
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 8
    scene.render.resolution_x = TILE
    scene.render.resolution_y = TILE
    scene.render.image_settings.file_format = "PNG"
    world = bpy.data.worlds.new("closeup")
    world.use_nodes = True
    world.node_tree.nodes["Background"].inputs[0].default_value = (0.8, 0.81, 0.83, 1)
    scene.world = world
    light = bpy.data.lights.new("key", "AREA")
    light.energy = 400
    light.size = 2
    lob = bpy.data.objects.new("key", light)
    scene.collection.objects.link(lob)
    lob.location = (2.2, -2.4, 2.6)
    cam_data = bpy.data.cameras.new("cam")
    cam = bpy.data.objects.new("cam", cam_data)
    scene.collection.objects.link(cam)
    scene.camera = cam
    written = []
    for name, target, az, el, dist in SHOTS:
        a, e = math.radians(az), math.radians(el)
        eye = Vector(
            (
                target[0] + dist * math.cos(e) * math.cos(a),
                target[1] + dist * math.cos(e) * math.sin(a),
                target[2] + dist * math.sin(e),
            )
        )
        cam.location = eye
        cam.rotation_euler = (Vector(target) - eye).to_track_quat("-Z", "Y").to_euler()
        path = os.path.join(out_dir, f"{name}.png")
        scene.render.filepath = path
        bpy.ops.render.render(write_still=True)
        written.append(path)
    print("CLOSEUPS " + json.dumps(written))


main()
