"""Matched raw/default/bevel visual matrix. Writes artifacts under --out; does not modify inputs."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from sculta_gen.delivery import measure, options, prepare
from sculta_gen.postprocess import resolve_blender, run_blender_post

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from delivery_fixtures import vehicle  # noqa: E402


def three_closeups(glb, out_png, chrome):
    html = out_png.with_suffix(".html")
    html.write_text(
        f"""<!doctype html><html><body style="margin:0;background:#cfd3d8">
<canvas id="c" width="640" height="480"></canvas>
<script type="module">
import * as T from "https://unpkg.com/three@0.170.0/build/three.module.js";
import {{ GLTFLoader }} from "https://unpkg.com/three@0.170.0/examples/jsm/loaders/GLTFLoader.js";
const renderer = new T.WebGLRenderer({{canvas: document.getElementById("c"), antialias:true}});
renderer.setSize(640,480);
const scene = new T.Scene(); scene.background = new T.Color(0xcfd3d8);
scene.add(new T.HemisphereLight(0xffffff, 0x444444, 1.1));
const key = new T.DirectionalLight(0xffffff, 1.4); key.position.set(2,-3,4); scene.add(key);
const camera = new T.PerspectiveCamera(35, 640/480, 0.01, 50);
camera.position.set(1.6, 1.1, 1.3); camera.lookAt(0.2, 0.4, 0);
new GLTFLoader().load("{glb.name}", (g) => {{ scene.add(g.scene); renderer.render(scene, camera); document.body.dataset.ready="1"; }});
</script></body></html>"""
    )
    subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--virtual-time-budget=8000", f"--screenshot={out_png}", f"file://{html}"],
        check=False,
        capture_output=True,
        timeout=20,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    args = p.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    raw = out / "raw.glb"
    vehicle(raw)
    variants = {"raw": raw}
    for name, opts in (("default", options()), ("bevel", options({"bevel": True}))):
        dst = out / f"{name}.glb"
        prepare(str(raw), str(dst), opts)
        variants[name] = dst
    report = {name: measure(path) for name, path in variants.items()}
    blender = resolve_blender(None)
    if blender:
        close = ROOT / "tests" / "blender_closeups.py"
        for name, path in variants.items():
            sheet = out / f"{name}_sheet.png"
            post_opts = options(
                {
                    "bevel": name == "bevel",
                    "studio_render": True,
                    "polish_materials": name != "raw",
                    "cleanup": name != "raw",
                }
            )
            stats = run_blender_post(
                str(raw),
                str(out / f"{name}_post.glb"),
                str(sheet),
                blender_bin=blender,
                samples=4,
                post_options=post_opts,
            )
            report[name]["cycles"] = {k: stats.get(k) for k in ("ok", "rendered", "postprocess_elapsed_s", "render_elapsed_s", "beveled")}
            dest = out / f"{name}_closeups"
            subprocess.run([blender, "--background", "--factory-startup", "--python", str(close), "--", str(path), str(dest)], check=False)
    chrome = shutil.which("google-chrome") or shutil.which("chrome") or shutil.which("chromium")
    if chrome:
        for name, path in variants.items():
            three_closeups(path, out / f"{name}_three.png", chrome)
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({k: {"triangles": v["triangles"], "meshes": v["meshes"]} for k, v in report.items()}))


if __name__ == "__main__":
    main()
