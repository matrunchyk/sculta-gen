"""Redistributable GLB fixtures for delivery, bevel, and visual-matrix checks."""

from __future__ import annotations

import math

import numpy as np

from sculta_gen.rig import write_glb

BOX_TRIS = np.array(
    [
        [0, 1, 3],
        [0, 3, 2],
        [4, 6, 7],
        [4, 7, 5],
        [0, 4, 5],
        [0, 5, 1],
        [2, 3, 7],
        [2, 7, 6],
        [0, 2, 6],
        [0, 6, 4],
        [1, 5, 7],
        [1, 7, 3],
    ],
    dtype="<u4",
)


def box_mesh(size):
    sx, sy, sz = (float(x) / 2 for x in size)
    v = np.array([[x, y, z] for x in (-sx, sx) for y in (-sy, sy) for z in (-sz, sz)], dtype="<f4")
    return v, BOX_TRIS.copy()


def cylinder_mesh(radius, height, segs=16):
    r, h = float(radius), float(height) / 2
    ring = [(r * math.cos(2 * math.pi * i / segs), r * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    verts = []
    for z in (-h, h):
        verts.extend([[x, y, z] for x, y in ring])
    verts.append([0.0, 0.0, -h])
    verts.append([0.0, 0.0, h])
    bottom, top = 2 * segs, 2 * segs + 1
    tris = []
    for i in range(segs):
        j = (i + 1) % segs
        tris.extend(([i, j, segs + j], [i, segs + j, segs + i], [bottom, j, i], [top, segs + i, segs + j]))
    return np.asarray(verts, dtype="<f4"), np.asarray(tris, dtype="<u4")


class Scene:
    def __init__(self):
        self.nodes = []
        self.meshes = []
        self.materials = []
        self.blobs = []
        self.views = []
        self.accessors = []

    def material(self, name, **pbr):
        mat = {"name": name, "pbrMetallicRoughness": {"baseColorFactor": [0.7, 0.7, 0.72, 1], **pbr}}
        self.materials.append(mat)
        return len(self.materials) - 1

    def mesh(self, verts, tris, material, extras=None):
        v = np.asarray(verts, dtype="<f4")
        t = np.asarray(tris, dtype="<u4").reshape(-1)
        vo = sum(len(b) for b in self.blobs)
        self.blobs.append(v.tobytes())
        to = sum(len(b) for b in self.blobs)
        self.blobs.append(t.tobytes())
        self.views.append(dict(buffer=0, byteOffset=vo, byteLength=v.nbytes, target=34962))
        self.views.append(dict(buffer=0, byteOffset=to, byteLength=t.nbytes, target=34963))
        self.accessors.append(
            dict(
                bufferView=len(self.views) - 2,
                componentType=5126,
                count=len(v),
                type="VEC3",
                min=v.min(0).tolist(),
                max=v.max(0).tolist(),
            )
        )
        self.accessors.append(dict(bufferView=len(self.views) - 1, componentType=5125, count=len(t), type="SCALAR"))
        mesh = dict(primitives=[dict(attributes={"POSITION": len(self.accessors) - 2}, indices=len(self.accessors) - 1, material=material)])
        if extras:
            mesh["extras"] = extras
        self.meshes.append(mesh)
        return len(self.meshes) - 1

    def node(self, name, mesh=None, translation=None, extras=None):
        n = {"name": name}
        if mesh is not None:
            n["mesh"] = mesh
        if translation is not None:
            n["translation"] = list(translation)
        if extras:
            n["extras"] = extras
        self.nodes.append(n)
        return len(self.nodes) - 1

    def write(self, path):
        data = b"".join(self.blobs)
        g = dict(
            asset={"version": "2.0", "generator": "sculta-gen-fixture"},
            nodes=self.nodes,
            meshes=self.meshes,
            materials=self.materials,
            scenes=[dict(nodes=list(range(len(self.nodes))))],
            buffers=[dict(byteLength=len(data))],
            bufferViews=self.views,
            accessors=self.accessors,
        )
        write_glb(str(path), g, [(0x004E4942, data)])
        return g


def vehicle(path):
    """Toy vehicle with bevel-eligible boxes plus glass, trim, wheels, and thin gaps."""
    s = Scene()
    paint = s.material("paint_primary", baseColorFactor=[0.75, 0.12, 0.1, 1], metallicFactor=0.1, roughnessFactor=0.35)
    glass = s.material("window_glass", baseColorFactor=[0.6, 0.8, 0.9, 0.35], metallicFactor=0, roughnessFactor=0.05)
    s.materials[glass]["alphaMode"] = "BLEND"
    rubber = s.material("rubber_tyre", baseColorFactor=[0.08, 0.08, 0.08, 1], metallicFactor=0, roughnessFactor=0.9)
    metal = s.material("chrome", baseColorFactor=[0.8, 0.82, 0.85, 1], metallicFactor=1, roughnessFactor=0.08)
    lamp = s.material("paint_beacon", baseColorFactor=[1, 0.85, 0.2, 1], metallicFactor=0, roughnessFactor=0.2)
    s.materials[lamp]["emissiveFactor"] = [1.0, 0.7, 0.1]

    chassis = s.mesh(*box_mesh((1.8, 0.8, 0.28)), paint)
    cabin = s.mesh(*box_mesh((0.7, 0.72, 0.38)), paint)
    bumper = s.mesh(*box_mesh((1.7, 0.14, 0.16)), paint)
    windshield = s.mesh(*box_mesh((0.62, 0.04, 0.28)), glass)
    trim = s.mesh(*box_mesh((1.6, 0.03, 0.04)), metal)
    grille = s.mesh(*box_mesh((0.5, 0.04, 0.16)), metal)
    light = s.mesh(*box_mesh((0.04, 0.04, 0.04)), lamp)
    wheel = s.mesh(*cylinder_mesh(0.16, 0.1, 24), rubber)

    s.node("chassis", chassis, (0, 0, 0.28), extras={"sculta": {"part": "chassis"}})
    s.node("cabin", cabin, (-0.15, 0, 0.61), extras={"sculta": {"part": "cabin"}})
    s.node("bumper", bumper, (0, -0.47, 0.22), extras={"sculta": {"part": "bumper"}})
    s.node("windshield", windshield, (0.18, 0, 0.62), extras={"sculta": {"part": "windshield"}})
    s.node("trim", trim, (0, 0.41, 0.4), extras={"sculta": {"part": "trim"}})
    s.node("grille", grille, (0.88, 0, 0.3), extras={"sculta": {"part": "grille"}})
    s.node("lamp_l", light, (0.86, 0.28, 0.32), extras={"sculta": {"part": "lamp_l"}})
    s.node("lamp_r", light, (0.86, -0.28, 0.32), extras={"sculta": {"part": "lamp_r"}})
    for name, xy in (("wheel_fl", (0.55, 0.48)), ("wheel_fr", (0.55, -0.48)), ("wheel_rl", (-0.55, 0.48)), ("wheel_rr", (-0.55, -0.48))):
        s.node(name, wheel, (xy[0], xy[1], 0.16), extras={"sculta": {"part": name}})
    return s.write(path)
