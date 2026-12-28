"""Thin wrapper around the `sculta` CLI: compile, render, inspect."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import subprocess
import time

from PIL import Image, ImageDraw, ImageFont

from .env import env_get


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
        r = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30,
                           env=sculta_subprocess_env())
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


def sculta_subprocess_env() -> dict:
    """Environment for sculta subprocesses. Inherits the parent so upstream vars such as SCULTA_MAX_FACES pass through."""
    return os.environ.copy()


def run_cancellable(cmd: list[str], timeout: float, cancel_event=None) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output=True, text=True) that terminates the child when *cancel_event* is set.

    Raises subprocess.TimeoutExpired on timeout and JobCanceledError on cancellation.
    """
    env = sculta_subprocess_env()
    if cancel_event is None:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    from .providers.base import JobCanceledError
    if cancel_event.is_set():
        raise JobCanceledError("job canceled")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         start_new_session=True, env=env)
    deadline = time.time() + float(timeout)
    while True:
        try:
            so, se = p.communicate(timeout=0.2)
            return subprocess.CompletedProcess(cmd, p.returncode, so, se)
        except subprocess.TimeoutExpired:
            canceled = cancel_event.is_set()
            if not canceled and time.time() < deadline:
                continue
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:  # noqa: BLE001
                p.terminate()
            try:
                p.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    p.kill()
            so, se = p.communicate()
            if canceled:
                raise JobCanceledError("job canceled") from None
            raise subprocess.TimeoutExpired(cmd, timeout, output=so, stderr=se) from None


def _reraise_if_canceled(e: BaseException) -> None:
    from .providers.base import JobCanceledError
    if isinstance(e, JobCanceledError):
        raise e


class ScultaRunner:
    def __init__(self, binary: str | None = None, timeout: int = 900):
        self.binary = resolve_sculta(binary)
        self.timeout = timeout
        self.cancel_event = None
        self.profile = "visual"

    # -- compile ----------------------------------------------------------
    def compile_script(self, path: str, glb: str) -> tuple[bool, str, dict | None]:
        """Compile in strict mode; if the script is valid but only geometry invariants fail
        (e.g. a self-intersecting surface), retry with --no-strict, which exports the GLB and
        reports those problems as warnings. Syntax/semantic errors still fail.

        Relaxed results require a usable direct scene or a verified safe repair."""
        ok, err, info = self._eval(path, glb, strict=True)
        if not ok and "invariant violation" in err:
            ok2, err2, info2 = self._eval(path, glb, strict=False)
            if ok2:
                info2 = dict(info2 or {})
                info2["strict_error"] = err
                info2["compiled_with"] = "--no-strict"
                info2["repair"] = self.repair_glb(glb)
                from .delivery import measure
                report = info2["repair"]
                try:
                    if not measure(glb)["triangles"]:
                        raise ValueError("empty mesh")
                except Exception as exc:
                    return False, f"Invalid relaxed export: {exc}", info2
                health = report.get("after" if report["applied"] else "before") or {}
                if health.get("watertight") is not True or any(
                    type(health.get(k)) is not int or health[k] != 0
                    for k in ("non_manifold_edges","boundary_edges")
                ):
                    if self.profile in ("print", "mechanical"):
                        return False, f"Correct topology for {self.profile}: {health}", info2
                    report["warning"] = "Relaxed geometry has residual or unverified topology"
                return True, "", info2
        if ok:
            from .delivery import measure
            try:
                if not measure(glb)["triangles"]:
                    raise ValueError("empty mesh")
            except Exception as exc:
                return False, f"Invalid direct export: {exc}", info
        return ok, err, info

    def _glb_health(self, glb: str) -> dict | None:
        try:
            r = run_cancellable([self.binary, "inspect", "--json", glb], self.timeout, self.cancel_event)
            if r.returncode != 0:
                return None
            d = _loads(r.stdout) or {}
            inv = d.get("invariants") or {}
            names = sorted(str(p.get("name")) for p in (d.get("parts") or []) if isinstance(p, dict))
            return {"watertight": inv.get("watertight"), "boundary_edges": inv.get("boundary_edges"),
                    "non_manifold_edges": inv.get("non_manifold_edges"), "names": names,
                    "faces": inv.get("faces")}
        except Exception as e:  # noqa: BLE001
            _reraise_if_canceled(e)
            return None

    def repair_glb(self, glb: str) -> dict:
        """Try `sculta convert --repair` on a GLB in place. Returns a small report dict."""
        rep: dict = {"attempted": True, "applied": False}
        if not os.path.exists(glb):
            rep["reason"] = "glb missing"
            return rep
        tmp = glb[:-4] + ".repair.glb" if glb.endswith(".glb") else glb + ".repair.glb"
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            before = self._glb_health(glb)
            rep["before"] = {k:v for k,v in (before or {}).items() if k != "names"}
            r = run_cancellable([self.binary, "convert", "--repair", glb, "-o", tmp], self.timeout, self.cancel_event)
            if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
                rep["reason"] = ("convert --repair failed: " + ((r.stderr or r.stdout).strip()[:300] or
                                                              f"exit {r.returncode}"))
                return rep
            after = self._glb_health(tmp)
            from .delivery import measure, repair_changes
            rep["after"] = {k:v for k,v in (after or {}).items() if k != "names"}
            rep["direct"], rep["candidate"] = measure(glb), measure(tmp)
            def score(h):
                if not h or type(h.get("watertight")) is not bool or any(
                        type(h.get(k)) is not int or h[k] < 0 for k in ("boundary_edges","non_manifold_edges")):
                    raise ValueError("Incomplete topology inspection")
                return int(not h["watertight"]), h["boundary_edges"], h["non_manifold_edges"]
            old, new = score(before), score(after)
            reasons = repair_changes(glb, tmp)
            if before.get("names") != after.get("names"):
                reasons.append("part names")
            if any(x > y for x,y in zip(new,old)):
                reasons.append("topology regression")
            if new == old or not rep["candidate"]["triangles"] or rep["candidate"]["sha256"] == rep["direct"]["sha256"]:
                reasons.append("no demonstrated benefit")
            if reasons:
                rep["reason"] = ", ".join(reasons)
                return rep
            shutil.copyfile(glb, glb + ".direct")
            os.replace(tmp, glb)
            rep.update(applied=True, changed=True)
            return rep
        except subprocess.TimeoutExpired:
            rep["reason"] = "convert --repair timed out"
            return rep
        except Exception as e:  # noqa: BLE001
            _reraise_if_canceled(e)
            rep["reason"] = f"{type(e).__name__}: {e}"[:300]
            return rep
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def _eval(self, path: str, glb: str, strict: bool) -> tuple[bool, str, dict | None]:
        if os.path.exists(glb):
            os.remove(glb)
        cmd = [self.binary, "eval", "--scene", "--json"] + ([] if strict else ["--no-strict"]) + ["--out", glb, path]
        try:
            r = run_cancellable(cmd, self.timeout, self.cancel_event)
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

    # Software-preview polish for the sculta fallback renderer (postprocess=false / no Blender).
    render_aa = True            # 2x supersampling (sculta --aa cannot be combined with --camera, so render 2x and downscale)
    render_smooth: float | None = None   # --smooth DEG auto-smooth angle
    render_mode: str | None = None       # shaded|section|wire|scale (only without --camera)

    def _render(self, script: str, cfg: dict, out: str, aa: bool | None = None, smooth: float | None = None,
                mode: str | None = None) -> bool:
        cf = out[:-4] + "_cam.json" if out.endswith(".png") else out + "_cam.json"
        aa = self.render_aa if aa is None else aa
        smooth = self.render_smooth if smooth is None else smooth
        mode = self.render_mode if mode is None else mode
        rcfg = dict(cfg)
        # sculta 0.5.0 limits camera width/height to 1..2048, so supersample only when 2x still fits.
        if aa and (int(cfg["width"]) * 2 > 2048 or int(cfg["height"]) * 2 > 2048):
            aa = False
        if aa:
            rcfg["width"] = int(cfg["width"]) * 2
            rcfg["height"] = int(cfg["height"]) * 2
        with open(cf, "w") as f:
            json.dump(rcfg, f)
        cmd = [self.binary, "render", "--scene", "--no-strict", "--camera", cf]
        if smooth is not None:
            cmd += ["--smooth", str(smooth)]
        cmd += ["--out", out, script]
        try:
            r = run_cancellable(cmd, self.timeout, self.cancel_event)
        except subprocess.TimeoutExpired:
            return False
        finally:
            if os.path.exists(cf):
                os.remove(cf)
        ok = r.returncode == 0 and os.path.exists(out)
        if ok and aa:
            try:
                im = Image.open(out).convert("RGB")
                im.resize((int(cfg["width"]), int(cfg["height"])), Image.LANCZOS).save(out)
            except Exception:  # noqa: BLE001
                pass
        return ok

    def render_preview(self, script: str, out: str, view: str = "quad", size: int = 512, aa: bool = True,
                       smooth: float | None = None, mode: str | None = None) -> bool:
        """Built-in sculta preview without a custom camera, so sculta's own --aa / --view / --mode apply."""
        cmd = [self.binary, "render", "--scene", "--no-strict", "--view", view, "--size", str(int(size))]
        if aa:
            cmd.append("--aa")
        if smooth is not None:
            cmd += ["--smooth", str(smooth)]
        if mode:
            cmd += ["--mode", mode]
        cmd += ["--out", out, script]
        try:
            r = run_cancellable(cmd, self.timeout, self.cancel_event)
        except subprocess.TimeoutExpired:
            return False
        return r.returncode == 0 and os.path.exists(out)

    def render_hero(self, script: str, info: dict | None, out: str) -> bool:
        bb = self.scene_bbox(info)
        if bb is None:
            return False
        if not self._render(script, self.camera(40, 14, bb[0], bb[1], 2048, 1640), out):
            return False
        Image.open(out).convert("RGB").resize((1024, 820), Image.LANCZOS).save(out)
        return True

    SHEET_VIEWS = [("Azimuth 40° · Elevation 14°", 40, 14), ("Azimuth -90° · Elevation 5°", -90, 5),
                   ("Azimuth -140° · Elevation 15°", -140, 15), ("Azimuth 50° · Elevation 45°", 50, 45)]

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
            r = run_cancellable([self.binary, "inspect", "--json", glb], self.timeout, self.cancel_event)
            d = _loads(r.stdout) or {}
            inv = d.get("invariants", {})
            st.update({"vertices": inv.get("verts"), "faces": inv.get("faces"), "tris": inv.get("tris"),
                       "watertight": inv.get("watertight"), "non_manifold_edges": inv.get("non_manifold_edges"),
                       "boundary_edges": inv.get("boundary_edges"), "glb_nodes": len(d.get("parts") or []),
                       "size": inv.get("size"), "bbox_min": inv.get("bbox_min"), "bbox_max": inv.get("bbox_max")})
        except Exception as e:  # noqa: BLE001
            _reraise_if_canceled(e)
            st["inspect_error"] = str(e)[:300]
        if script:
            try:
                r2 = run_cancellable([self.binary, "eval", "--scene", "--json", "--no-strict", script], self.timeout,
                                         self.cancel_event)
                d2 = _loads(r2.stdout) or {}
                parts = d2.get("parts") or {}
                st["parts"] = len([n for n in parts if not n.startswith("_")])
                m = re.search(r"parts=(\d+) insts=(\d+)", str(d2.get("text", "") or ""))
                if m:
                    st["instances"] = int(m.group(2))
                st["parts_not_watertight"] = [n for n, p in parts.items() if p.get("watertight") is False]
            except Exception as e:  # noqa: BLE001
                _reraise_if_canceled(e)
                st["eval_error"] = str(e)[:300]
        return st



# ---------------------------------------------------------------- lint
LINT_FEEDBACK_CODES = ("PART_INTERSECTION", "SELF_INTERSECTION", "THIN_WALL", "FLOATING_SHELL")

# sculta 0.6.0: sculta lint --profile general|mechanical|print|visual (aliases prop/asset = visual).
LINT_PROFILES = ("general", "mechanical", "print", "visual")
LINT_PROFILE_ALIASES = {"default": "general", "mech": "mechanical", "dfm": "print", "prop": "visual", "asset": "visual"}
DEFAULT_LINT_PROFILE = "visual"  # prop/asset generation: small seated hardware overlaps are allowed


def normalize_lint_profile(profile: str | None) -> str:
    """Canonical lint profile name. None/"" -> $SCULTA_GEN_LINT_PROFILE, else DEFAULT_LINT_PROFILE (visual)."""
    if profile is None or str(profile).strip() == "":
        profile = env_get("SCULTA_GEN_LINT_PROFILE") or DEFAULT_LINT_PROFILE
    p = str(profile).strip().lower()
    p = LINT_PROFILE_ALIASES.get(p, p)
    if p not in LINT_PROFILES:
        raise ValueError(f"unknown lint profile {profile!r}; use one of {', '.join(LINT_PROFILES)}")
    return p


def _lint_unavailable(reason: str) -> dict:
    return {"available": False, "status": "unavailable", "clean": None, "issues": [], "contacts": [],
            "counts": {}, "summary": "Lint: unavailable", "error": reason[:500], "raw": None}


def lint_summary(lint: dict | None) -> str:
    """Short human label, e.g. 'Lint: OK', 'Lint: 2 intersections', 'Lint: 1 intersection, 2 other issues'."""
    if not lint or not lint.get("available"):
        return "Lint: unavailable"
    counts = lint.get("counts") or {}
    inter = int(counts.get("PART_INTERSECTION", 0))
    total = sum(int(v) for v in counts.values())
    if lint.get("clean") and total == 0:
        return "Lint: OK"
    if total == 0:
        return "Lint: OK" if lint.get("clean") is not False else "Lint: warnings"
    parts = []
    if inter:
        parts.append(f"{inter} intersection" + ("" if inter == 1 else "s"))
    other = total - inter
    if other:
        parts.append((f"{other} other issue" + ("" if other == 1 else "s")) if inter
                     else (f"{other} issue" + ("" if other == 1 else "s")))
    return "Lint: " + ", ".join(parts)


def parse_lint(data: dict | None, relaxed: bool = False, profile: str | None = None) -> dict:
    """Normalize the JSON of `sculta lint --scene --json` (sculta 0.5.0)."""
    if not isinstance(data, dict):
        return _lint_unavailable("lint produced no JSON")
    if data.get("ok") is False and "findings" not in data:
        return _lint_unavailable(str(data.get("error") or "lint failed"))
    issues = [f for f in (data.get("findings") or []) if isinstance(f, dict)]
    contacts = [c for c in (data.get("contacts") or []) if isinstance(c, dict)]
    counts: dict[str, int] = {}
    for f in issues:
        code = str(f.get("code") or "UNKNOWN")
        counts[code] = counts.get(code, 0) + 1
    out = {"available": True, "clean": bool(data.get("clean")) if "clean" in data else not issues,
           "issues": issues, "contacts": contacts, "counts": counts,
           "warnings": list(data.get("warnings") or []), "boolean_approximate": data.get("boolean_approximate"),
           "relaxed": relaxed, "raw": data}
    if profile is not None:
        out["profile"] = profile
    out["status"] = "ok" if (out["clean"] and not issues) else "issues"
    out["feedback_codes"] = [c for c in LINT_FEEDBACK_CODES if counts.get(c)]
    out["summary"] = lint_summary(out)
    return out


def run_lint(sculta_path: str, binary: str | None = None, timeout: int = 300, runner: "ScultaRunner | None" = None,
             profile: str | None = None) -> dict:
    """Run `sculta lint --scene --json` on a .sculta script and return structured lint data.

    Retries with --no-strict when strict lint stops on an invariant violation (e.g. a self-intersecting
    surface), so SELF_INTERSECTION is still reported. Never raises: failures return
    {"available": False, "status": "unavailable", ...}.

    profile (sculta 0.6.0): general | mechanical | print | visual (aliases prop/asset -> visual). None uses
    $SCULTA_GEN_LINT_PROFILE, else "visual", the prop/asset preset that keeps the contact graph but does not
    flag small seated hardware overlaps. A binary without --profile is retried without the flag."""
    try:
        prof = normalize_lint_profile(profile)
    except ValueError as e:
        return _lint_unavailable(str(e))
    try:
        b = runner.binary if runner is not None else resolve_sculta(binary)
    except Exception as e:  # noqa: BLE001
        return _lint_unavailable(str(e))
    if not sculta_path or not os.path.exists(sculta_path):
        return _lint_unavailable(f"script not found: {sculta_path}")

    use_profile = [True]

    def call(relaxed: bool):
        cmd = ([b, "lint", "--scene", "--json"] + (["--profile", prof] if use_profile[0] else [])
               + (["--no-strict"] if relaxed else []) + [sculta_path])
        ce = runner.cancel_event if runner is not None else None
        r = run_cancellable(cmd, timeout, ce)
        return r, _loads(r.stdout)

    try:
        r, data = call(False)
        relaxed = False
        if (not isinstance(data, dict) or "findings" not in data):
            msg = (json.dumps(data) if isinstance(data, dict) else "") + (r.stderr or "") + (r.stdout or "")
            low = msg.lower()
            if use_profile[0] and ("--profile" in msg or "profile" in low) and ("unknown" in low or "unexpected" in low):
                use_profile[0] = False
                r, data = call(False)
                msg = (json.dumps(data) if isinstance(data, dict) else "") + (r.stderr or "")
            if (not isinstance(data, dict) or "findings" not in data) and (r.returncode == 3 or "invariant violation" in msg):
                r, data = call(True)
                relaxed = True
        if isinstance(data, dict) and "findings" in data:
            return parse_lint(data, relaxed, prof if use_profile[0] else "general")
        err = ""
        if isinstance(data, dict):
            err = str(data.get("error") or "")
        err = err or (r.stderr or r.stdout or f"sculta lint exited with code {r.returncode}").strip()
        return _lint_unavailable(err)
    except subprocess.TimeoutExpired:
        return _lint_unavailable(f"sculta lint timed out after {timeout}s")
    except Exception as e:  # noqa: BLE001
        from .providers.base import JobCanceledError
        if isinstance(e, JobCanceledError):
            raise
        return _lint_unavailable(f"{type(e).__name__}: {e}")


def lint_prompt_section(lint: dict | None, max_items: int = 6) -> str:
    """Concise lint feedback for refinement prompts (only for actionable geometry problems)."""
    if not lint or not lint.get("available"):
        return ""
    issues = [f for f in lint.get("issues") or [] if f.get("code") in LINT_FEEDBACK_CODES]
    if not issues:
        return ""
    dist = {}
    for c in lint.get("contacts") or []:
        dist[(c.get("a"), c.get("b"))] = c.get("min_distance")
        dist[(c.get("b"), c.get("a"))] = c.get("min_distance")
    hints = {
        "PART_INTERSECTION": "parts interpenetrate: separate them with clearance, or boolean-union them into one part",
        "SELF_INTERSECTION": "faces of one shell pass through each other: fix the profile/boolean or reduce thickness",
        "THIN_WALL": "paper-thin geometry: make it thicker",
        "FLOATING_SHELL": "one part contains disconnected shells: overlap/union them or split into separate named parts",
    }
    order = {c: i for i, c in enumerate(LINT_FEEDBACK_CODES)}
    issues.sort(key=lambda f: order.get(f.get("code"), 99))
    lines = []
    for f in issues[:max_items]:
        code = f.get("code")
        where = str(f.get("part") or "scene")
        extra = ""
        if code == "PART_INTERSECTION" and "<->" in where:
            a, b = where.split("<->", 1)
            d = dist.get((a, b))
            if isinstance(d, (int, float)):
                extra = f" (min_distance {d:.4g})"
        msg = str(f.get("message") or "")
        if code == "THIN_WALL" and msg:
            extra = f" ({msg})"
        lines.append(f"- {code} {where}{extra}: {hints.get(code, '')}")
    more = len(issues) - len(lines)
    tail = f"\n(+{more} more lint findings not listed)" if more > 0 else ""
    counts = lint.get("counts") or {}
    head = ", ".join(f"{counts[c]} {c}" for c in LINT_FEEDBACK_CODES if counts.get(c))
    return ("\nSculta lint (sculta lint --scene): " + head + ". Fix these geometry problems in the next version "
            "without changing parts that are already correct:\n" + "\n".join(lines) + tail + "\n")


# ---------------------------------------------------------------- export / blueprint
EXPORT_FORMATS = {
    "stl": "model/stl",
    "step": "model/step",
    "3mf": "model/3mf",
    "usdz": "model/vnd.usdz+zip",
    "obj": "model/obj",
}


def export_model(sculta_path: str, out_path: str, fmt: str, binary: str | None = None, timeout: int = 600,
                 runner: "ScultaRunner | None" = None) -> tuple[bool, str]:
    """Export the whole scene of a .sculta script to stl/step/3mf/usdz/obj (or glb).

    Uses `sculta eval --scene --out <file>` (format from the extension); retries with --no-strict when
    strict mode rejects the geometry, like compile_script. Returns (ok, error)."""
    fmt = str(fmt or "").lower().lstrip(".")
    if fmt not in EXPORT_FORMATS and fmt != "glb":
        return False, f"unsupported export format: {fmt}"
    try:
        b = runner.binary if runner is not None else resolve_sculta(binary)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    if not os.path.exists(sculta_path):
        return False, f"script not found: {sculta_path}"
    last = ""
    for strict in (True, False):
        tmp = out_path + ".part." + fmt
        if os.path.exists(tmp):
            os.remove(tmp)
        cmd = [b, "eval", "--scene"] + ([] if strict else ["--no-strict"]) + ["--out", tmp, sculta_path]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=sculta_subprocess_env())
        except subprocess.TimeoutExpired:
            return False, f"sculta eval timed out after {timeout}s"
        if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out_path)
            return True, ""
        if os.path.exists(tmp):
            os.remove(tmp)
        last = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()[:2000] or f"sculta exited with code {r.returncode}"
        if strict and "invariant violation" not in last and r.returncode != 3:
            break
    return False, last


def draw_blueprint(sculta_path: str, out_svg_path: str, callouts: bool = True, binary: str | None = None,
                   timeout: int = 600, runner: "ScultaRunner | None" = None) -> tuple[bool, str]:
    """3-view orthographic blueprint SVG via `sculta draw --scene [--callouts] --out file.svg`."""
    try:
        b = runner.binary if runner is not None else resolve_sculta(binary)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    if not os.path.exists(sculta_path):
        return False, f"script not found: {sculta_path}"
    last = ""
    for strict in (True, False):
        tmp = out_svg_path + ".part.svg"
        if os.path.exists(tmp):
            os.remove(tmp)
        cmd = ([b, "draw", "--scene"] + (["--callouts"] if callouts else []) + ([] if strict else ["--no-strict"])
               + ["--out", tmp, sculta_path])
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=sculta_subprocess_env())
        except subprocess.TimeoutExpired:
            return False, f"sculta draw timed out after {timeout}s"
        if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out_svg_path)
            return True, ""
        if os.path.exists(tmp):
            os.remove(tmp)
        last = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()[:2000] or f"sculta exited with code {r.returncode}"
        if strict and "invariant violation" not in last and r.returncode != 3:
            break
    return False, last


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
