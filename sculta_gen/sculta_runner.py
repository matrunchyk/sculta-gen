"""Thin wrapper around the `sculta` CLI: compile, render, inspect."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess

from PIL import Image, ImageDraw, ImageFont


class ScultaNotFound(RuntimeError):
    pass


def resolve_sculta(explicit: str | None = None) -> str:
    """Resolve the sculta binary: --sculta-bin > $SCULTA_BIN > PATH."""
    for cand in (explicit, os.environ.get("SCULTA_BIN")):
        if cand:
            p = shutil.which(cand) or (cand if os.path.isfile(cand) else None)
            if p and os.access(p, os.X_OK):
                return os.path.abspath(p)
            raise ScultaNotFound(f"sculta binary not found or not executable: {cand}")
    p = shutil.which("sculta")
    if p:
        return p
    raise ScultaNotFound("sculta binary not found (use --sculta-bin, set SCULTA_BIN, or put sculta on PATH)")


def sculta_version(binary: str) -> str | None:
    try:
        r = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30)
        return (r.stdout or r.stderr).strip() or None
    except Exception:
        return None


def _font(size: int):
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


class ScultaRunner:
    def __init__(self, binary: str | None = None, timeout: int = 900):
        self.binary = resolve_sculta(binary)
        self.timeout = timeout

    # -- compile ----------------------------------------------------------
    def compile_script(self, path: str, glb: str) -> tuple[bool, str, dict | None]:
        """Compile in strict mode; if the script is valid but only geometry invariants fail
        (e.g. a self-intersecting surface), retry with --no-strict, which exports the GLB and
        reports those problems as warnings. Syntax/semantic errors still fail."""
        ok, err, info = self._eval(path, glb, strict=True)
        if not ok and "invariant violation" in err:
            ok2, err2, info2 = self._eval(path, glb, strict=False)
            if ok2:
                info2 = dict(info2 or {})
                info2["strict_error"] = err
                info2["compiled_with"] = "--no-strict"
                return True, "", info2
        return ok, err, info

    def _eval(self, path: str, glb: str, strict: bool) -> tuple[bool, str, dict | None]:
        if os.path.exists(glb):
            os.remove(glb)
        cmd = [self.binary, "eval", "--scene", "--json"] + ([] if strict else ["--no-strict"]) + ["--out", glb, path]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            return False, f"sculta eval timed out after {self.timeout}s", None
        info = _loads(r.stdout)
        ok = r.returncode == 0 and os.path.exists(glb) and os.path.getsize(glb) > 0
        if strict and info is not None and info.get("ok") is False:
            ok = False
        err = ""
        if not ok:
            err = (r.stderr or "") + ("\n" + r.stdout if info is None else "")
            if info is not None:
                err += "\n" + json.dumps({k: v for k, v in info.items() if k != "parts"})[:3000]
            err = err.strip()[:6000] or f"sculta exited with code {r.returncode}"
        return ok, err, info

    # -- camera / render --------------------------------------------------
    @staticmethod
    def scene_bbox(info: dict | None):
        parts = (info or {}).get("parts") or {}
        mn = [1e18] * 3
        mx = [-1e18] * 3
        for name, p in parts.items():
            if name.startswith("_") or "bbox_min" not in p:
                continue
            for i in range(3):
                mn[i] = min(mn[i], p["bbox_min"][i])
                mx[i] = max(mx[i], p["bbox_max"][i])
        if mn[0] > mx[0]:
            return None
        return mn, mx

    @staticmethod
    def camera(az: float, el: float, mn, mx, w: int, h: int, fov: float = 34.0) -> dict:
        c = [(mn[i] + mx[i]) / 2 for i in range(3)]
        radius = max(math.sqrt(sum((mx[i] - mn[i]) ** 2 for i in range(3))) / 2, 1e-6)
        half = math.radians(fov) / 2
        half_h = math.atan(math.tan(half) * (w / h))
        dist = radius / math.sin(min(half, half_h)) * 1.06
        a, e = math.radians(az), math.radians(el)
        eye = [c[0] + dist * math.cos(e) * math.cos(a), c[1] + dist * math.cos(e) * math.sin(a),
               c[2] + dist * math.sin(e)]
        return {"eye": eye, "target": c, "up": [0, 0, 1], "width": w, "height": h, "fov_y_degrees": fov}

    def _render(self, script: str, cfg: dict, out: str) -> bool:
        cf = out[:-4] + "_cam.json" if out.endswith(".png") else out + "_cam.json"
        with open(cf, "w") as f:
            json.dump(cfg, f)
        try:
            r = subprocess.run([self.binary, "render", "--scene", "--no-strict", "--camera", cf, "--out", out, script],
                               capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            return False
        finally:
            if os.path.exists(cf):
                os.remove(cf)
        return r.returncode == 0 and os.path.exists(out)

    def render_hero(self, script: str, info: dict | None, out: str) -> bool:
        bb = self.scene_bbox(info)
        if bb is None:
            return False
        if not self._render(script, self.camera(40, 14, bb[0], bb[1], 2048, 1640), out):
            return False
        Image.open(out).convert("RGB").resize((1024, 820), Image.LANCZOS).save(out)
        return True

    SHEET_VIEWS = [("Front-left 3/4 (hero)", 40, 14), ("Right side", -90, 5),
                   ("Rear-right 3/4", -140, 15), ("Top 3/4", 50, 45)]

    def render_sheet(self, script: str, info: dict | None, out: str) -> bool:
        """Render a 2x2 4-view contact sheet."""
        bb = self.scene_bbox(info)
        if bb is None:
            return False
        tiles = []
        tmp = []
        try:
            for i, (name, az, el) in enumerate(self.SHEET_VIEWS):
                p = out[:-4] + f"_tile{i}.png"
                tmp.append(p)
                if not self._render(script, self.camera(az, el, bb[0], bb[1], 1024, 820), p):
                    return False
                tiles.append((name, Image.open(p).convert("RGB")))
            W, H = 1024, 820
            sheet = Image.new("RGB", (2 * W, 2 * H), (242, 242, 244))
            font = _font(30)
            d = ImageDraw.Draw(sheet)
            for i, (name, im) in enumerate(tiles):
                x, y = (i % 2) * W, (i // 2) * H
                sheet.paste(im, (x, y))
                d.text((x + 20, y + 16), name, fill=(30, 30, 34), font=font)
            sheet.save(out)
            return True
        finally:
            for p in tmp:
                if os.path.exists(p):
                    os.remove(p)

    # -- stats ------------------------------------------------------------
    def inspect_glb(self, glb: str, script: str | None = None) -> dict:
        st: dict = {"glb_bytes": os.path.getsize(glb) if os.path.exists(glb) else 0}
        try:
            r = subprocess.run([self.binary, "inspect", "--json", glb], capture_output=True, text=True,
                               timeout=self.timeout)
            d = _loads(r.stdout) or {}
            inv = d.get("invariants", {})
            st.update({"vertices": inv.get("verts"), "faces": inv.get("faces"), "tris": inv.get("tris"),
                       "watertight": inv.get("watertight"), "non_manifold_edges": inv.get("non_manifold_edges"),
                       "boundary_edges": inv.get("boundary_edges"), "glb_nodes": len(d.get("parts") or []),
                       "size": inv.get("size"), "bbox_min": inv.get("bbox_min"), "bbox_max": inv.get("bbox_max")})
        except Exception as e:  # noqa: BLE001
            st["inspect_error"] = str(e)[:300]
        if script:
            try:
                r2 = subprocess.run([self.binary, "eval", "--scene", "--json", "--no-strict", script], capture_output=True,
                                    text=True, timeout=self.timeout)
                d2 = _loads(r2.stdout) or {}
                parts = d2.get("parts") or {}
                st["parts"] = len([n for n in parts if not n.startswith("_")])
                m = re.search(r"parts=(\d+) insts=(\d+)", str(d2.get("text", "") or ""))
                if m:
                    st["instances"] = int(m.group(2))
                st["parts_not_watertight"] = [n for n, p in parts.items() if p.get("watertight") is False]
            except Exception as e:  # noqa: BLE001
                st["eval_error"] = str(e)[:300]
        return st


def _loads(s: str):
    try:
        return json.loads(s)
    except Exception:
        s = (s or "").strip()
        i = s.find("{")
        if i > 0:
            try:
                return json.loads(s[i:])
            except Exception:
                return None
        return None
