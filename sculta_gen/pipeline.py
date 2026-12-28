"""Image -> .sculta -> .glb generation pipeline (provider-agnostic)."""
from __future__ import annotations

import json
import os
import re
import inspect
import shutil
import threading
import time
from dataclasses import dataclass, field
from importlib import resources
from typing import Callable

from PIL import Image, ImageOps

from .builder import (SCULTA_CONCAT_LIST_LIMIT, SCULTA_FACES_PER_PART_LIMIT, SCULTA_STATEMENT_LIMIT,
                      configured_build_timeout_s, configured_max_sculta_bytes, extract_authored,
                      normalize_builder_mode, run_build_py)
from .connectivity import analyze_glb_connectivity, prompt_section, summarize
from .providers import get_provider, normalize_provider
from pathlib import Path
from .rig import apply_rig_to_glb, extract_rig
from .delivery import options, digest, triangle_cost, annotate_inspect
from .recovery import intent, deliver
from .sculta_runner import normalize_lint_profile, sculta_version
from .pricing import cost_breakdown, split_usage
from .postprocess import (DEFAULT_TIMEOUT_S as BLENDER_TIMEOUT_S, blender_render_enabled, blender_version,
                          resolve_blender, run_blender_post)
from .sculta_runner import ScultaRunner, lint_prompt_section, lint_summary, run_lint

INPUT_MODES = ("auto", "single", "multiview")


def cheat_sheet() -> str:
    return resources.files("sculta_gen").joinpath("assets/sculta_reference.md").read_text(encoding="utf-8")


@dataclass
class GenOptions:
    provider: str
    model: str
    out_dir: str
    iters: int = 3
    max_repairs: int = 3
    prompt: str = ""
    input_mode: str = "auto"
    effort: str | None = None
    max_tokens: int | None = None
    max_image_size: int = 1600
    sculta_bin: str | None = None
    builder_mode: str = "python"  # "python" (parametric build.py, default) or "sculta" (raw .sculta)
    build_timeout: float | None = None  # None -> $SCULTA_GEN_BUILD_TIMEOUT_S or 15
    postprocess: bool = True  # headless Blender post-process (bevel, normals, PBR, Cycles studio render)
    blender_bin: str | None = None
    blender_timeout: float = BLENDER_TIMEOUT_S
    lint_profile: str | None = None  # sculta lint --profile; None -> $SCULTA_GEN_LINT_PROFILE or "visual"
    base_url: str | None = None  # optional OpenAI-compatible base URL (e.g. local bridge)
    extra: dict = field(default_factory=dict)
    # User refinement requests: [{"from_iteration": N, "to_iteration": M, "comment": str, "created_at": float}].
    # Iteration `it` (from_iteration < it <= to_iteration) gets the comment as a high-priority instruction.
    refinements: list[dict] = field(default_factory=list)
    # Set by the server when the user cancels the job (POST /jobs/{id}/cancel).
    cancel_event: threading.Event | None = None
    post_options: dict = field(default_factory=dict)


# ---------------------------------------------------------------- input image
def normalize_image(src: str, dst: str, max_long_edge: int = 1600) -> dict:
    """Convert PNG/JPG/WebP (any mode) to RGB PNG, downscaling the long edge to max_long_edge."""
    with Image.open(src) as im:
        fmt = im.format
        im = ImageOps.exif_transpose(im)
        orig = im.size
        if im.mode in ("RGBA", "LA", "P", "PA"):
            im = im.convert("RGBA")
            bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
            im = Image.alpha_composite(bg, im)
        im = im.convert("RGB")
        w, h = im.size
        long_edge = max(w, h)
        if max_long_edge and long_edge > max_long_edge:
            s = max_long_edge / long_edge
            im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
        im.save(dst, "PNG")
        return {"source_format": fmt, "source_size": list(orig), "normalized_size": list(im.size)}


# ---------------------------------------------------------------- text helpers
FENCE = chr(96) * 3


def extract_code(text: str) -> str:
    pat = re.escape(FENCE) + r"[ \t]*([A-Za-z0-9_-]*)[ \t]*\n(.*?)" + re.escape(FENCE)
    blocks = re.findall(pat, text, flags=re.S)
    if blocks:
        sc = [b for lang, b in blocks if lang.lower() == "sculta"]
        if sc:
            return sc[-1].strip() + "\n"
        # never mistake a rig / JSON metadata block for the script
        others = [b for lang, b in blocks if lang.lower() not in ("rig", "json")]
        if others:
            return others[-1].strip() + "\n"
        return ""
    return text.strip() + "\n"


def numbered(src: str) -> str:
    return "\n".join(f"{i:4d}| {l}" for i, l in enumerate(src.splitlines(), 1))


REPAIR_ERR_MAX_CHARS = 6_000
REPAIR_GENERATED_MAX_CHARS = 12_000
REPAIR_SRC_MAX_CHARS = 60_000
REPAIR_CONTEXT_LINES = 30


def error_lines(err: str) -> list[int]:
    nums = []
    for m in re.finditer(r"(?i:\bline)[ ]+(\d+)|:[ ]*(\d+)(?::\d+)?|\bL(\d+)(?=\D|$)", err or ""):
        raw = m.group(1) or m.group(2) or m.group(3)
        if not raw:
            continue
        n = int(raw)
        if n > 0 and n not in nums:
            nums.append(n)
    return nums


def _cap_text(text: str, max_chars: int, head_frac: float = 0.65) -> str:
    if len(text) <= max_chars:
        return text
    head_n = max(1, int(max_chars * head_frac))
    tail_n = max(1, max_chars - head_n - 80)
    omitted = len(text) - head_n - tail_n
    return f"{text[:head_n]}\n... (omitted {omitted} chars) ...\n{text[-tail_n:]}"


def _excerpt_around_lines(text: str, err: str, max_chars: int = REPAIR_GENERATED_MAX_CHARS,
                          context: int = REPAIR_CONTEXT_LINES, head_lines: int = 40,
                          tail_lines: int = 20) -> tuple[str, bool]:
    """Return (formatted_numbered_text, was_excerpted)."""
    if len(text) <= max_chars:
        return numbered(text), False
    lines = text.splitlines()
    total = len(lines)
    nums = [n for n in error_lines(err) if 1 <= n <= total]
    ranges: list[tuple[int, int]] = []
    if head_lines > 0:
        ranges.append((1, min(total, head_lines)))
    for n in nums[:10]:
        ranges.append((max(1, n - context), min(total, n + context)))
    if tail_lines > 0:
        ranges.append((max(1, total - tail_lines + 1), total))
    # Merge overlapping/adjacent ranges.
    ranges.sort()
    merged: list[list[int]] = []
    for a, b in ranges:
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    def render(spans: list[list[int]]) -> str:
        out: list[str] = [f"(Total: {total} lines, {len(text)} chars — excerpted around error line(s): {nums[:10] or 'none'})"]
        prev = 0
        for a, b in spans:
            if a > prev + 1:
                out.append(f"... (omitted lines {prev + 1}..{a - 1}) ...")
            for i in range(a, b + 1):
                out.append(f"{i:4d}| {lines[i - 1]}")
            prev = b
        if prev < total:
            out.append(f"... (omitted lines {prev + 1}..{total}) ...")
        return "\n".join(out)

    body = render(merged)
    if len(body) <= max_chars:
        return body, True

    # Tighten context if many distinct error lines blew past the budget.
    for tight in (12, 5, 2):
        tight_ranges: list[tuple[int, int]] = []
        for n in nums[:8]:
            tight_ranges.append((max(1, n - tight), min(total, n + tight)))
        if not tight_ranges:
            tight_ranges.append((1, min(total, head_lines)))
            if total > head_lines:
                tight_ranges.append((max(head_lines + 1, total - tail_lines + 1), total))
        tight_ranges.sort()
        tmerged: list[list[int]] = []
        for a, b in tight_ranges:
            if tmerged and a <= tmerged[-1][1] + 1:
                tmerged[-1][1] = max(tmerged[-1][1], b)
            else:
                tmerged.append([a, b])
        body = render(tmerged)
        if len(body) <= max_chars:
            return body, True

    return _cap_text(body, max_chars, head_frac=0.7), True


# ---------------------------------------------------------------- prompts
DSL_REFERENCE = (
    "sculta_dsl API (import everything with: from sculta_dsl import *). Coordinates are Sculta Z-up, rotations are degrees.\n"
    "- define_mat(name, color=(r,g,b), roughness=0.5, metallic=0.0, emissive=None, emissive_strength=None, alpha=None, "
    "transmission=None): define a named material ONCE. Pass mat=\"name\" to any part and the full mat(...) step is "
    "emitted automatically (never write mat(\"name\") with only the name).\n"
    "- part(name, expr, mat=None, pos=None, rot=None, scale=None, bevel=None, group=None, pivot=None, extra_pipes=None): "
    "assign any sculta expression string (booleans, cut/add, loft, sweep, shell, ...) to a named part.\n"
    "- box(name, (sx,sy,sz), pos=(0,0,0), rot=None, bevel=None, mat=None, group=None, pivot=None)\n"
    "- cyl(name, r, h, pos=(0,0,0), rot=None, axis=\"z\"|\"x\"|\"y\", segs=None, bevel=None, mat=None, group=None, pivot=None)\n"
    "- sphere(name, r, pos=...), cone(name, r0, r1, h, pos=..., axis=\"z\"), torus(name, R, r, pos=...), "
    "pipe(name, r_out, r_in, h, ...), capsule(name, r, h, ...), extrude_poly(name, [(x,y),...], z0=0, z1=1, holes=None, rot=...), "
    "tube(name, [(x,y,z),...], r=0.08, closed=False), revolve(name, [(r,z),...])\n"
    "- Repeated details (instances, cheap): rivets(name, positions=[...] | center=/radius=/count= | start=/end=/count=, "
    "r=0.02, h=0.012, axis=\"z\", mat=None, group=None); line_array(name, proto, count, start, step, mat=None); "
    "ring_array(name, proto, count, radius, center=..., axis=\"z\", mat=None); inst(name, proto, at=[...], rot=None, group=None). "
    "proto is a sculta expression string such as \"box(0.05, 0.6, 0.02)\" or the name of an existing temporary part.\n"
    "- mirror_x(name, source_part, mat=None, group=None, pivot=None): copy of an existing part mirrored across x=0.\n"
    "- track_loop(name, length, height, width, x=0, y=0, z=None, mat=None, pads=0): caterpillar track belt in the XZ plane.\n"
    "- raw(\"...\") appends raw Sculta-Pipe lines (macros, asserts, anything else); comment(\"...\") adds a comment.\n"
    "- group= takes \"name\" or \"parent/child\", or (\"parent/child\", (px,py,pz)) for a group pivot; pivot=(x,y,z) sets a "
    "part pivot. Use plain Python loops, functions, math (sin, cos, pi, polar, linspace are available) for repeated geometry.\n"
    "- Do not call emit(); model.sculta is written automatically. Do not read or write other files, and do not import "
    "anything except sculta_dsl (and math).\n"
    '- v0.7 helpers (each named helper takes the part name first and accepts mat=, pos=, rot=, group=, pivot=, pipes=[...]): smooth_add/smooth_cut/smooth_intersect(name, base, other, r) for C1 filleted watertight booleans; deform(name, source, "bend"|"twist"|"taper"|"shear"|"curve"|"lattice"|"noise", axis=, angle=, factor=, dir=, path=, corners=, amount=, deform_scale=, octaves=, seed=); solidify(name, source, t, offset=, open_top=); gear(name, teeth, module=, h=, bore=), thread(name, r0, r1, pitch, turns), nurbs_tube(name, points, r=), facets(name, points, faces_as_lists), loft(name, [(z, [(x,y),...]), ...], t=); 2D profile expressions ellipse2d, rect2d, circle2d, slot2d, offset2d, union2d, cut2d, intersect2d, fillet2d combined with extrude_profile(name, profile, z0, z1); inset(name, source, faces, amt, depth=), extrude_faces(name, source, faces, d), grid_on(name, source, faces, du, dv); smooth(name, source, angle=), flat(name, source), repair(...), decimate(name, source, ratio=|faces=), unwrap(...), tangents(...), vcolor(...); bevel selectors e.g. bevel=("horizontal", 0.02). define_mat(..., ior=, double_sided=) for glass.\n- Stdlib macros: cbore_hole(...) and oring_groove(...) return cutter expressions (use inside part(..., "... | cut(" + cbore_hole(...) + ")")); heatset_boss(name, ...), snap_hook(name, ...), gusset(name, ...), pip_hinge_leaf(name, ...), d_shaft(name, ...) create parts; the macro definitions are written automatically.\n- Motion/placement contracts (a failing assert makes the script fail to compile and comes back for repair): swing_clear(moving, obstacle, origin=(x,y,z), axis="z", deg=70, message=...), slide_clear(moving, obstacle, dir="x", dist=0.3), clearance(a, b, minimum=0.01), grounded(part, z=0).\n- sculta 0.6.0 helpers: map_surface(name, detail, target, mode="project"|"wrap"|"radial", dir=, axis=, offset=, anchor=, angle=, span=, subdivs=) conforms a flat detail (ribs, knurling, text3d, vents) to a curved target (negative offset embeds it for add/cut); map_surface_step(...) returns the pipe step. extrude_poly(..., plane="xz"|"yz") and extrude_profile(..., plane="xz"|"yz") extrude a side/end profile without rot(): plane="xz" reads points as (x, z) and extrudes along Y, plane="yz" reads (y, z) and extrudes along X. fillet2d([(x, y, r), ...], segs=) or fillet2d(points, radii=[...]) rounds each corner with its own radius; fillet2d(points, r=..., closed=False) rounds an open polyline.'
)

SYSTEM = ("You are an expert 3D modeling agent that writes code in the Sculta-Pipe language (.sculta) for the "
          "sculta 0.6.0 engine. You always answer with exactly one complete, self-contained .sculta script inside a "
          "single " + FENCE + "sculta fenced code block (you may briefly reason before it).")

SYSTEM_BLUEPRINT = ("You are an expert 3D modeling agent that writes code in the Sculta-Pipe language (.sculta) for the "
                    "sculta 0.6.0 engine. For the first design pass you FIRST write a concise Coordinate & Pivot "
                    "Blueprint, and THEN output exactly one complete, self-contained .sculta script inside a single "
                    + FENCE + "sculta fenced code block.")

SYSTEM_PY = ("You are an expert 3D modeling agent that models objects for the sculta 0.6.0 engine by writing a concise, "
             "parametric Python script (build.py) that uses the sculta_dsl helper library to generate the .sculta "
             "script. You always answer with exactly one complete, self-contained Python script inside a single "
             + FENCE + "python fenced code block (you may briefly reason before it).")

SYSTEM_PY_BLUEPRINT = ("You are an expert 3D modeling agent that models objects for the sculta 0.6.0 engine by writing a "
                       "concise, parametric Python script (build.py) that uses the sculta_dsl helper library to generate "
                       "the .sculta script. For the first design pass you FIRST write a concise Coordinate & Pivot "
                       "Blueprint, and THEN output exactly one complete, self-contained Python script inside a single "
                       + FENCE + "python fenced code block.")


def input_description(mode: str) -> str:
    if mode == "single":
        return ("The attached image shows ONE 3D view of a single object. Infer the sides that are not visible "
                "plausibly, using symmetry where the object looks symmetric.")
    if mode == "multiview":
        return ("The attached image is a MULTI-VIEW COLLAGE: several views/angles of the SAME single object "
                "(e.g. front, side, back, top, 3/4). Treat all tiles as one object: extract consistent proportions "
                "from all visible views, reconcile them into one coherent 3D shape, and infer hidden sides "
                "symmetrically where appropriate.")
    return ("The attached image is EITHER a single 3D view of one object OR a multi-view collage showing several "
            "views/angles of the SAME single object. First decide which it is. If it is a collage, treat all tiles "
            "as one object, extract consistent proportions from all visible views and reconcile them into one "
            "coherent 3D shape. Infer sides that are not visible plausibly, using symmetry where the object looks "
            "symmetric.")


def _hint(prompt: str) -> str:
    if prompt and prompt.strip():
        return ("\n\nAdditional user hint about the object (follow it where it does not contradict the image): "
                + prompt.strip())
    return ""

RIG_INSTRUCTIONS = (
    "Maximize recognizable detail per triangle. Prioritize silhouette, proportions and working "
    "parts. Use local profiles, material contrasts and economical repeated details. Use fewer "
    "segments on small radii. Avoid hidden layers, global subdivision and blanket bevels. "
    "Instances save storage but each copy still costs rendered triangles. "
    "Before authoring, inventory visible and explicitly requested mechanisms and color regions. "
    "Include inventory in the rig JSON as a list of {role, count, side, parent, attachment, action, "
    "kind, targets, group, uncertain, evidence}. Count independent targets (two lamps sharing one material target count as 1). Use kind node or material, "
    "action hinge, slide, spin, light, blink, paint or static. Set complete=true for a full replacement. Use exact root/child paths for repeated "
    "nodes. Include static exclusions and flag uncertain evidence. Provide a complete snapshot every "
    "revision, including an explicit empty rig for removed actions. Preserve prior working controls. "
    "Check local axes and pivots, independent leaves, handles attached to their moving parent, "
    "wheel centers, paired emitters, separate paint and fixed trim. Check clearance through travel. "
    "Use light.group only for shared switches. If inventory names a group, set the same light.group on every member. Never infer switches from emission alone.\n"
    "For a road vehicle with front steering, set top-level steering:true in the rig. Use four separate "
    "wheel_fl, wheel_fr, wheel_rl, wheel_rr spin groups with local hub origins, all in one vehicle frame. "
    "Each wheel includes its tire, rim and moving hub. Keep suspension and body fixed. Leave room to "
    "yaw front wheels 25 degrees each way while rolling. Calculate a real empty wheel well BEFORE coding. "
    "Let R be the largest rolling radius, W the largest axial half-width including hub trim, "
    "D=hypot(R,W), gap=max(0.01,0.04*R) metres. Around each front hub reserve D+gap along the car, "
    "W+R*sin(radians(25))+gap across it, R+gap vertically. Keep every body panel, chassis, interior, "
    "fender, trim and running board outside that swept box. Split solids before/after/above/inboard "
    "of the opening instead of drawing tires over a continuous box. Only a narrow connecting axle may "
    "cross the hub core. Verify the inner body width at the axle numerically in the blueprint. "
    "The viewer composes yaw before roll, so do not "
    "add a duplicate yaw joint. Model steering_wheel as a separate group with rim, spokes and hub, "
    "pivot at the column center, hinge along its true inclined column axis, range -180..180 deg. "
    "Keep the fixed column separate. Do not enable steering for fixed axles or caster furniture. "
    "For swivel casters distinguish the vertical fork swivel from the offset rolling axle of EACH wheel. "
    "Classify every emitting material. Link lenses to the matching lamp via light.group, use blink for "
    "flashing beacons, and mark decorative emission static. Use distinct named materials for body and rims. "
    "Use parent only for a real enclosing node path. For a scene root omit parent.\n"
    "Game-ready rig (always do this when it applies):\n"
    "- If the object naturally has movable or interactive parts (doors, hood, trunk, hatches, windows, mirrors, "
    "wipers, wheels, turret/boom/stick/bucket, drawers, lids, levers, rotors, ...), organize them as a clean "
    "parent -> child hierarchy with group(\"name\") / group(\"parent/child\"), and put the rotation/slide origin "
    "exactly on the hinge line or axle with | pivot((x, y, z)) on a movable part, or group(\"name\", pivot=(x, y, z)) "
    "on a movable group. Apply pivot(...) ONLY to movable parts/groups, so static repeated parts keep mesh "
    "deduplication. Behind opening doors/hatches/lids, model a simple interior recess or cabin cavity so opening "
    "them does not reveal an empty void. Do NOT invent joints on purely static objects (a rock, statue, mug, ...).\n"
    "- Optional motion checks (sculta 0.6.0 contracts): you may add `assert swing_clear(moving, obstacle, "
    "origin=(x, y, z), axis=z, deg=70) >= 0, \"door hits body\"` for a hinged part or `assert "
    "slide_clear(moving, obstacle, dir=(1, 0, 0), dist=0.3) >= 0` for a sliding part (also `clearance(a, b)` and "
    "`grounded(part)`), so a door, drawer, boom or bucket that hits the body during its motion fails to compile "
    "and gets fixed. Only add such asserts when the motion is really meant to be clear.\n"
    "- Put paintable exterior surfaces on dedicated named materials (paint_primary, paint_accent, ...), and lights, "
    "beacons and screens on dedicated named materials with emissive=(r,g,b) and optionally emissive_strength= "
    "(light_headlight, light_brake, beacon_amber, ...). To reuse a named material on another part, repeat its full "
    "arguments; mat(\"name\") alone creates a default material.\n"
    "- After the closing fence of the " + FENCE + "sculta block, add one " + FENCE + "rig block with JSON "
    "listing the interactive nodes and materials, for example:\n"
    + FENCE + "rig\n"
    "{\n"
    "  \"space\": \"sculta_z_up\",\n"
    "  \"nodes\": {\n"
    "    \"door_fl\": {\"label\": \"Front-Left Door\", \"tags\": [\"door\", \"movable\"], "
    "\"motion\": {\"type\": \"hinge\", \"axis\": \"z\", \"min\": 0, \"max\": 70, \"unit\": \"deg\"}},\n"
    "    \"wheel_fl\": {\"label\": \"Front-Left Wheel\", \"tags\": [\"wheel\"], "
    "\"motion\": {\"type\": \"spin\", \"axis\": \"y\", \"speed\": 1.0}}\n"
    "  },\n"
    "  \"materials\": {\n"
    "    \"paint_primary\": {\"label\": \"Body Paint\", \"tags\": [\"paintable\"]},\n"
    "    \"light_headlight\": {\"label\": \"Headlights\", \"tags\": [\"emissive\", \"headlight\"], "
    "\"light\": {\"role\": \"headlight\", \"color\": \"#fff4d6\", \"intensity\": 3.0, \"mode\": \"toggle\"}}\n"
    "  }\n"
    "}\n"
    + FENCE + "\n"
    "  Node keys must be exact part or group paths (or unambiguous names) from your script, material keys exact mat(...) names. "
    "motion.type is hinge (degrees), slide (meters) or spin. Write every axis in SCULTA Z-UP coordinates "
    "(X right, Y depth, Z up), exactly as in your .sculta script, and set \"space\": \"sculta_z_up\"; the pipeline "
    "converts axes to glTF/Three.js Y-up itself. Angles follow the right-hand rule around the axis; use negative "
    "min/max or a \"-z\" axis for the opposite direction. If the object is purely static and has no paintable or "
    "emissive materials, write a static inventory and empty nodes and materials."
)

RIG_INSTRUCTIONS_PY = (
    "For circular primitives use segs=circle_segments(radius, tolerance) from sculta_dsl. "
    "Choose a radial error in scene units appropriate to visible scale (e.g. 0.002 m for a "
    "full-size car), tighter on critical outlines. Use the same sampling on mating surfaces. "
    + RIG_INSTRUCTIONS
    .replace("with group(\"name\") / group(\"parent/child\")",
             "with group=... on the sculta_dsl helpers (group(\"name\") / group(\"parent/child\") in the generated .sculta)")
    .replace("with | pivot((x, y, z)) on a movable part, or group(\"name\", pivot=(x, y, z)) on a movable group",
             "with pivot=(x, y, z) on a movable part, or group=(\"name\", (x, y, z)) on a movable group")
    .replace("To reuse a named material on another part, repeat its full arguments; mat(\"name\") alone creates a default material.",
             "Define each material once with define_mat(...) and pass mat=\"name\" to the parts that use it.")
    .replace("After the closing fence of the " + FENCE + "sculta block", "After the closing fence of the " + FENCE + "python block")
    .replace("exactly as in your .sculta script", "exactly as in the generated .sculta script"))

PY_STYLE = (
    "Write clean parametric Python: compute shared coordinates as variables, use loops/functions for repeated details "
    "(treads, bolts, rivets, louvers, windows, wheels, ribs, grilles, railings, teeth), and reuse named materials. "
    "Every visible part gets a descriptive name that does not start with an underscore. Every part that should be "
    "attached must touch the part it belongs to (share contact coordinates, overlap slightly rather than leave a gap)."
)


def prompt_iter1(cheat: str, mode: str, hint: str, builder_mode: str = "sculta") -> str:
    if builder_mode == "python":
        return f"""Below is the Sculta-Pipe language reference for sculta 0.6.0 (the Python helpers generate this language), followed by the sculta_dsl helper API.

=== SCULTA LANGUAGE REFERENCE START ===
{cheat}
=== SCULTA LANGUAGE REFERENCE END ===

=== SCULTA_DSL PYTHON API START ===
{DSL_REFERENCE}
=== SCULTA_DSL PYTHON API END ===

{input_description(mode)}{_hint(hint)}

Task: write a complete, detailed, parametric Python script (build.py, using sculta_dsl) that models the object shown in the image as a multi-part scene, matching it as closely as you can (overall shape and silhouette, proportions, part layout, pose, fine details, colors and materials). Decompose the object into its meaningful named parts, model each with suitable helpers, add characteristic small details, and give the parts realistic PBR materials (colors, metallic, roughness, glass with alpha/transmission where appropriate).
Rules: {PY_STYLE} The generated script must compile with sculta eval --scene. Keep the object resting on the ground plane z = 0, Z-up, in a natural orientation.

Step 1 - Coordinate & Pivot Blueprint (write this FIRST): before writing any code, write a concise blueprint that fixes the layout in one consistent coordinate system: overall bounds, the main assemblies and their bounds, and the joint/pivot coordinates of connected parts. Parts that connect must share exactly the same joint coordinates, so that no part floats or is detached.

Step 2 - Code: THEN output the complete build.py script, implementing the blueprint coordinates, inside one {FENCE}python fenced code block.

{RIG_INSTRUCTIONS_PY}"""
    return f"""Below is the Sculta-Pipe language reference for sculta 0.6.0.

=== SCULTA LANGUAGE REFERENCE START ===
{cheat}
=== SCULTA LANGUAGE REFERENCE END ===

{input_description(mode)}{_hint(hint)}

Task: write a complete, detailed, valid .sculta script that models the object shown in the image as a multi-part scene, matching it as closely as you can (overall shape and silhouette, proportions, part layout, pose, fine details, colors and materials). Decompose the object into its meaningful named parts, model each with suitable primitives and operations, add characteristic small details, and give the parts realistic PBR materials (colors, metallic, roughness, glass with alpha/transmission where appropriate).
Rules: every visible part must be a named part whose name does NOT start with an underscore (underscore names are temporary helpers and are excluded from scene export). Use descriptive part names. Make sure the script compiles with sculta eval --scene. Keep the object resting on the ground plane z = 0, Z-up, in a natural orientation.

Step 1 - Coordinate & Pivot Blueprint (write this FIRST): before writing any code, write a concise blueprint that fixes the layout in one consistent coordinate system: overall bounds, the main assemblies and their bounds, and the joint/pivot coordinates of connected parts. Parts that connect must share exactly the same joint coordinates, so that no part floats or is detached.

Step 2 - Code: THEN output the complete .sculta script, implementing the blueprint coordinates, inside one {FENCE}sculta fenced code block.

{RIG_INSTRUCTIONS}"""


def budget_prompt_section(build_timeout: float, max_sculta_bytes: int,
                          current_sculta_bytes: int | None = None) -> str:
    """Hard generation budgets, using the configured timeout and .sculta size cap."""
    mb = max_sculta_bytes / (1024 * 1024)
    lines = [
        "## Generation budgets (hard limits)",
        "",
        f"- build.py sandbox timeout: {build_timeout:g} seconds. The script must finish within this time.",
        f"- Generated .sculta size cap: {max_sculta_bytes} bytes ({mb:g} MB).",
        f"- sculta concatenated list limit: {SCULTA_CONCAT_LIST_LIMIT} items. `list + list` may not exceed "
        f"{SCULTA_CONCAT_LIST_LIMIT} items. A single literal facets() point or face list may be longer than "
        f"{SCULTA_CONCAT_LIST_LIMIT}, but do not join chunks with `+`.",
        f"- sculta statement limit: {SCULTA_STATEMENT_LIMIT} statements per evaluation.",
        f"- sculta face limit: {SCULTA_FACES_PER_PART_LIMIT} faces per part.",
        "- facets() thickness rule: an open surface (any boundary edge) requires thickness `t` "
        "(for example `t=0.2`). Closed solids may omit `t`. Splitting a closed mesh into open patches "
        "without `t` will fail to compile.",
    ]
    if current_sculta_bytes is not None:
        used = max(0, int(current_sculta_bytes))
        pct = (100.0 * used / max_sculta_bytes) if max_sculta_bytes else 0.0
        remain = max(0, max_sculta_bytes - used)
        lines.append(
            f"- Current successful model uses {used} bytes of the .sculta size budget "
            f"({pct:.1f}%). Remaining: {remain} bytes."
        )
    lines.append(
        "Stay inside these budgets. Prefer parametric helpers and modest sampling over dumping huge facets() meshes."
    )
    lines.append("")
    return "\n".join(lines)


def incremental_refine_guidance() -> str:
    return (
        "Build on the previous successful script below. Keep existing part names unless the user "
        "explicitly asks to rename, remove, or replace a part. Modify that script incrementally: "
        "add, adjust, or refine details while preserving the working structure.\n"
        "Vague requests such as \"more detailed\" or \"10x detailed\" mean add as much useful detail "
        "as fits in the remaining budgets. Do not throw away the working model to rebuild it from scratch.\n"
        "Only replace the whole design when the user explicitly asks for a redesign, rebuild, "
        "or a completely new model."
    )


def _norm_model_text(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").strip()


def unchanged_from_last_success(src: str | None, sculta_text: str | None, prev: dict | None) -> str | None:
    """If this attempt repeats the last successful script or .sculta, return a failure reason."""
    if not prev:
        return None
    if _norm_model_text(src) and _norm_model_text(src) == _norm_model_text(prev.get("src")):
        return ("the authored script is identical to the last successful model; "
                "return a changed model, or fall back to the last successful script and edit it")
    if (_norm_model_text(sculta_text) and prev.get("sculta")
            and _norm_model_text(sculta_text) == _norm_model_text(prev.get("sculta"))):
        return ("the generated .sculta is identical to the last successful model; "
                "return a changed model, or fall back to the last successful script and edit it")
    return None


def density_only(previous, current, previous_glb, current_glb, request):
    """Reject pure segment inflation when the actual scene cost increases."""
    if not previous or not current or previous == current:
        return None
    if re.search(r"smooth|rounder|tessellat|subdivi|segment|зглад|гладк|сегмент|округл", request, re.I):
        return None
    pattern = r"\bsegs\s*=\s*\d+\b"
    if re.sub(pattern, "segs", previous) != re.sub(pattern, "segs", current):
        return None
    before, after = triangle_cost(previous_glb), triangle_cost(current_glb)
    if before and after and after["triangles"] > before["triangles"]:
        return (f"only segs changed ({before['triangles']} to {after['triangles']} triangles). "
                "Restore the previous sampling and add visible reference details instead.")
    return None


def _repair_context_block(last_successful_src: str | None, refinement_block: str,
                          budgets: str, last_successful_mode: str | None) -> str:
    parts = []
    if budgets:
        parts.append(budgets.rstrip())
    if refinement_block and refinement_block.strip():
        parts.append(refinement_block.strip())
        parts.append("Keep satisfying the user refinement request while fixing the error.")
    if last_successful_src and last_successful_src.strip():
        last_lang = "python" if last_successful_mode == "python" else "sculta"
        if last_successful_mode not in ("python", "sculta"):
            last_lang = ""
        parts.append(
            "Last successful script from the previous successful iteration. If the failed script abandoned this "
            "working model, exceeded the budgets, or cannot be repaired cleanly, fall back to this "
            "script and apply the requested change incrementally within the budgets:"
        )
        if last_lang:
            parts.append(f"{FENCE}{last_lang}\n{last_successful_src.rstrip()}\n{FENCE}")
        else:
            parts.append(last_successful_src.rstrip())
    return ("\n\n".join(parts) + "\n\n") if parts else ""


def prompt_repair(src: str, err: str, cheat: str, mode: str = "sculta", generated: str | None = None,
                  last_successful_src: str | None = None, refinement_block: str = "",
                  build_timeout: float | None = None, max_sculta_bytes: int | None = None,
                  current_sculta_bytes: int | None = None,
                  last_successful_mode: str | None = None) -> str:
    err_capped = _cap_text(err or "", REPAIR_ERR_MAX_CHARS)
    nums = error_lines(err)
    lines = src.splitlines()
    ctx = ""
    timeout = configured_build_timeout_s() if build_timeout is None else float(build_timeout)
    cap = configured_max_sculta_bytes() if max_sculta_bytes is None else int(max_sculta_bytes)
    budgets = budget_prompt_section(timeout, cap, current_sculta_bytes)
    extra = _repair_context_block(last_successful_src, refinement_block, budgets, last_successful_mode)
    if nums and mode != "python":
        show: set[int] = set()
        for n in nums[:5]:
            show.update(range(max(1, n - 3), min(len(lines), n + 3) + 1))
        ctx = "\nOffending lines (with context):\n" + "\n".join(f"{i:4d}| {lines[i - 1]}" for i in sorted(show))
    if mode == "python":
        gen = ""
        if generated:
            gen_body, excerpted = _excerpt_around_lines(generated, err, max_chars=REPAIR_GENERATED_MAX_CHARS)
            label = "Generated .sculta excerpt" if excerpted else "Generated .sculta (produced by your build.py) with line numbers"
            gen = f"\n{label}:\n{gen_body}\n"
            if nums and not excerpted:
                gl = generated.splitlines()
                show = set()
                for n in nums[:5]:
                    show.update(range(max(1, n - 3), min(len(gl), n + 3) + 1))
                if show:
                    gen += "Offending generated lines:\n" + "\n".join(f"{i:4d}| {gl[i - 1]}" for i in sorted(show)) + "\n"
        src_body, src_excerpted = _excerpt_around_lines(src, err, max_chars=REPAIR_SRC_MAX_CHARS)
        src_label = "build.py excerpt (line numbers preserved)" if src_excerpted else "Full build.py with line numbers"
        return f"""Your Python build.py script failed. It is executed in a sandbox and must generate a valid .sculta script for sculta 0.6.0 (sculta eval --scene) using the sculta_dsl helpers.

{extra}Error output:
{err_capped}
{gen}
{src_label}:
{src_body}

Fix the error(s) and reply with exactly one {FENCE}python code block containing the complete corrected build.py (keep the model otherwise unchanged unless falling back to the last successful script), followed by the complete {FENCE}rig JSON block including inventory and all retained actions consistent with the corrected script.
=== SCULTA_DSL PYTHON API START ===
{DSL_REFERENCE}
=== SCULTA_DSL PYTHON API END ===
Consult the language reference:
=== SCULTA LANGUAGE REFERENCE START ===
{cheat}
=== SCULTA LANGUAGE REFERENCE END ==="""
    src_body, src_excerpted = _excerpt_around_lines(src, err, max_chars=REPAIR_SRC_MAX_CHARS)
    src_label = "Script excerpt (line numbers preserved)" if src_excerpted else "Full script with line numbers"
    return f"""Your .sculta script failed to compile with sculta 0.6.0 (sculta eval --scene).

{extra}Compiler error output:
{err_capped}
{ctx}

{src_label}:
{src_body}

Fix the error(s) and reply with exactly one {FENCE}sculta code block containing the complete corrected script (keep the model otherwise unchanged unless falling back to the last successful script), followed by the complete {FENCE}rig JSON block including inventory and all retained actions consistent with the corrected script. Consult the language reference:
=== SCULTA LANGUAGE REFERENCE START ===
{cheat}
=== SCULTA LANGUAGE REFERENCE END ==="""


def prompt_refine(src: str, it_next: int, mode: str, hint: str, builder_mode: str = "sculta",
                  connectivity: dict | None = None, lint: dict | None = None,
                  cheat: str = "", build_timeout: float | None = None,
                  max_sculta_bytes: int | None = None, current_sculta_bytes: int | None = None) -> str:
    lang = "python" if builder_mode == "python" else "sculta"
    what = "build.py Python script (using sculta_dsl)" if lang == "python" else ".sculta script"
    conn = prompt_section(connectivity) + lint_prompt_section(lint)
    dsl = ""
    if lang == "python":
        dsl = f"\n=== SCULTA_DSL PYTHON API START ===\n{DSL_REFERENCE}\n=== SCULTA_DSL PYTHON API END ===\n"
    rig = RIG_INSTRUCTIONS_PY if lang == "python" else RIG_INSTRUCTIONS
    timeout = configured_build_timeout_s() if build_timeout is None else float(build_timeout)
    cap = configured_max_sculta_bytes() if max_sculta_bytes is None else int(max_sculta_bytes)
    budgets = budget_prompt_section(timeout, cap, current_sculta_bytes)
    reference = ""
    if cheat:
        reference = (f"=== SCULTA LANGUAGE REFERENCE START ===\n{cheat}\n"
                     "=== SCULTA LANGUAGE REFERENCE END ===\n\n")
    return f"""Image 1 is the input reference image. {input_description(mode)}{_hint(hint)}

Image 2 is a 4-angle contact sheet of renders (made by sculta) of the model produced by your current {what}: azimuth/elevation 40/14, -90/5, -140/15 and 50/45 degrees. Infer the front from the geometry.

Compare the renders with the reference from all these views (note that the render's orientation may differ from the reference's; compare corresponding sides). Identify the biggest gaps in overall shape/silhouette, proportions, part placement/alignment (floating, detached, intersecting or misaligned parts, joints that do not share coordinates), missing or wrong details, and materials/colors.
{incremental_refine_guidance()}
Each pass should add the next missing reference-backed details while preserving earlier ones and working controls. Spend triangles where they visibly improve the result. Reclaim waste from the most expensive meshes first. Increasing segment counts alone is not added detail. For steering and door travel, treat sampled surface contact, conservative sweep warnings and intentional pivot offsets as separate findings. Inspect the named obstacle parts and reshape clearance around the full travel, keeping wheel size, hinge origins and independent leaves. Split fused door geometry into separate meshes instead of binding two hinges to one leaf.
The result (iteration {it_next}) must still compile with sculta eval --scene, and visible parts must not use underscore-prefixed names.
{budgets}{conn}{reference}{dsl}
Current {"build.py" if lang == "python" else "script"}:
{FENCE}{lang}
{src}
{FENCE}

Reply with exactly one {FENCE}{lang} code block containing the complete improved {"build.py" if lang == "python" else "script"} (based on the current script unless the user explicitly asked for a redesign), followed by one complete {FENCE}rig JSON block describing its inventory, interactive nodes and materials.

{rig}"""


REFINEMENT_COMMENT_MAX_CHARS = 4000


def normalize_refinements(value) -> list[dict]:
    """Keep only well-formed refinement entries (ints from/to, non-empty comment)."""
    out: list[dict] = []
    if not isinstance(value, list):
        return out
    for e in value:
        if not isinstance(e, dict):
            continue
        f, t, c = e.get("from_iteration"), e.get("to_iteration"), e.get("comment")
        if isinstance(f, bool) or isinstance(t, bool) or not isinstance(f, int) or not isinstance(t, int):
            continue
        if not isinstance(c, str) or not c.strip() or f < 0 or t <= f:
            continue
        out.append({"from_iteration": f, "to_iteration": t,
                    "comment": c.strip()[:REFINEMENT_COMMENT_MAX_CHARS],
                    "created_at": e.get("created_at")})
    return out


def refinement_prompt_section(refinements, it: int) -> str:
    """High-priority user refinement block for iteration `it` (empty when none applies)."""
    refs = normalize_refinements(refinements)
    if it <= 1 or not refs:
        return ""
    active = [r for r in refs if r["from_iteration"] < it <= r["to_iteration"]]
    earlier = [r for r in refs if r["to_iteration"] < it]
    if not active and not earlier:
        return ""
    lines = ["", "## User Refinement Request", ""]
    if active:
        lines.append("The user reviewed the previous iteration and asked for the following change(s). "
                     "These instructions have HIGH PRIORITY: apply every one of them in this iteration, "
                     "while keeping everything that already matches the reference image.")
        lines.append("")
        for r in active:
            span = (f"iteration {r['to_iteration']}" if r["to_iteration"] == r["from_iteration"] + 1
                    else f"iterations {r['from_iteration'] + 1}-{r['to_iteration']}")
            lines.append(f"- (requested for {span}, after iteration {r['from_iteration']}) {r['comment']}")
        lines.append("")
    if earlier:
        lines.append("Earlier user refinement requests that were already applied. Keep them satisfied; do not regress them:")
        lines.append("")
        for r in earlier:
            lines.append(f"- (after iteration {r['from_iteration']}) {r['comment']}")
        lines.append("")
    lines.append(
        "Modeling guidance for controllable parts: if the user asks for a part to be controllable, movable, "
        "animated, or interactive (for example a steering wheel, door, wheel, or turret), model it as a "
        "SEPARATE named part or group (a clear part name such as `steering_wheel`, `door_left`, `wheel_front_left`) "
        "with clean separation from the surrounding geometry (no shared or merged geometry, no intersections "
        "with its mount). Place its pivot/origin on its real rotation or motion axis (for a steering wheel, the "
        "center of the wheel along the steering column axis; for a door, the hinge line; for a wheel, the axle "
        "center) and describe it in the rig JSON block (node name, type, axis, pivot) so 3D engines such as "
        "Three.js can animate it independently.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- usage accounting
_USAGE_KEYS = ("input_tokens", "cached_tokens", "output_tokens", "total_tokens")


def _add_usage(total: dict, u: dict) -> None:
    for k in _USAGE_KEYS:
        total[k] = total.get(k, 0) + (u.get(k) or 0)
    rt = u.get("reasoning_tokens")
    if rt:
        total["reasoning_tokens"] = total.get("reasoning_tokens", 0) + rt
    total["calls"] = total.get("calls", 0) + 1


def _annotate_costs(metrics: dict) -> None:
    """Add estimated USD cost (total, per call, per iteration) to metrics. None when the model is unpriced."""
    prov, model = metrics.get("provider"), metrics.get("model")
    calls = metrics.get("calls") or []
    total = 0.0
    priced = True
    agg = {"input_usd": 0.0, "cached_usd": 0.0, "output_usd": 0.0}
    by_it: dict[int, list[dict]] = {}
    for c in calls:
        b = cost_breakdown(prov, model, c)
        c["cost_usd"] = None if b is None else b["total_usd"]
        if b is None:
            priced = False
        else:
            total += b["total_usd"]
            for k in agg:
                agg[k] += b[k]
        m = re.match(r"v(\d+)", str(c.get("tag", "")))
        if m:
            by_it.setdefault(int(m.group(1)), []).append(c)
    price = cost_breakdown(prov, model, {})
    if priced and calls:
        metrics["cost_usd"] = round(total, 6)
        metrics["cost_breakdown"] = {k: round(v, 6) for k, v in agg.items()}
        metrics["cost_breakdown"]["total_usd"] = round(total, 6)
        metrics["cost_breakdown"]["pricing_per_1m"] = price["pricing_per_1m"] if price else None
        metrics["cost_breakdown"]["currency"] = "USD"
        metrics["cost_breakdown"]["estimated"] = True
    else:
        metrics["cost_usd"] = None
        metrics["cost_breakdown"] = None
    for rec in metrics.get("iterations") or []:
        cs = by_it.get(rec.get("iteration"), [])
        if not cs:
            continue
        usage = {}
        for c in cs:
            for k, v in split_usage(prov, c).items():
                usage[k] = usage.get(k, 0) + v
        rec["usage"] = usage
        known = all(c.get("cost_usd") is not None for c in cs)
        rec["cost_usd"] = round(sum(c["cost_usd"] for c in cs), 6) if known else None
        repairs = [c for c in cs if "repair" in str(c.get("tag", ""))]
        if repairs:
            rec["repairs_usage"] = {k: sum(split_usage(prov, c)[k] for c in repairs)
                                    for k in ("input_tokens", "cache_write_tokens", "cached_tokens", "output_tokens")}
            rec["repairs_cost_usd"] = round(sum(c["cost_usd"] for c in repairs), 6) if known else None
        rec["calls"] = [{"step": c.get("tag"), "usage": split_usage(prov, c), "elapsed_s": c.get("elapsed_s"),
                         "cost_usd": c.get("cost_usd")} for c in cs]


# ---------------------------------------------------------------- pipeline
def _postprocess_iteration(raw_glb: str, post_glb: str, sheet: str, label: str, blender_bin: str | None,
                          timeout: float, log: Callable[[str], None], cancel_event=None, post_options=None) -> dict:
    """One Blender pass on raw_glb -> post_glb (+ Cycles studio sheet replacing the sculta sheet).

    Never raises, except JobCanceledError when the job is canceled."""
    studio = sheet[:-4] + "_studio.png"
    try:
        kw = {"cancel_event": cancel_event} if _accepts_kwarg(run_blender_post, "cancel_event") else {}
        if _accepts_kwarg(run_blender_post, "post_options"):
            kw["post_options"] = post_options
        render_png = studio if blender_render_enabled() and options(post_options)["studio_render"] else None
        st = run_blender_post(raw_glb, post_glb, render_png, blender_bin=blender_bin, timeout=timeout, log=log, **kw)
    except JobCanceledError:
        if os.path.exists(studio):
            os.remove(studio)
        raise
    except Exception as e:  # noqa: BLE001
        st = {"ok": False, "error": f"{type(e).__name__}: {e}"[:500]}
    if st.get("ok"):
        if st.get("rendered") and os.path.exists(studio):
            os.replace(studio, sheet)
        mats = {k: st.get(k) or [] for k in ("glass", "paint", "rubber", "metal", "emissive")}
        log(f"{label}: Blender post-process ok in {st.get('postprocess_elapsed_s')}s "
            f"(meshes={st.get('meshes')} beveled={st.get('beveled')} triangles {st.get('triangles_before')}->{st.get('triangles_after')}; "
            f"PBR glass={len(mats['glass'])} paint={len(mats['paint'])} metal={len(mats['metal'])} "
            f"rubber={len(mats['rubber'])} emissive={len(mats['emissive'])})")
        if st.get("render_disabled"):
            log(f"{label}: Cycles studio render disabled; keeping the sculta render")
        elif st.get("rendered"):
            log(f"{label}: Cycles CPU studio 2x2 render done in {st.get('render_elapsed_s')}s")
        else:
            log(f"{label}: Cycles studio render failed; keeping the sculta render")
    else:
        log(f"{label}: WARNING Blender post-process failed ({str(st.get('error', ''))[:300]}); using raw sculta GLB")
    if os.path.exists(studio):
        os.remove(studio)
    return st


class GenerationError(RuntimeError):
    pass


from .providers.base import JobCanceledError  # noqa: E402  (re-exported for server / callers)


OUTPUT_FILES = ("model.glb", "model.sculta", "build.py", "preview_sheet.png", "metrics.json", "rig.json",
                "model_raw.glb", "lint.json")


def _lint_brief(lint: dict | None) -> dict:
    """Compact lint summary for metrics, job metadata and progress events (no raw JSON)."""
    lint = lint or {}
    return {"available": bool(lint.get("available")), "status": lint.get("status", "unavailable"),
            "clean": lint.get("clean"), "summary": lint.get("summary") or lint_summary(lint),
            "counts": dict(lint.get("counts") or {}),
            "issues": [{k: f.get(k) for k in ("code", "part", "severity", "message")}
                       for f in (lint.get("issues") or [])[:20]],
            "error": lint.get("error")}


def _lint_unavailable_safe() -> dict:
    return {"available": False, "status": "unavailable", "clean": None, "issues": [], "counts": {},
            "summary": "Lint: unavailable", "error": "no lint result"}


# ---------------------------------------------------------------- iteration checkpoints
CHECKPOINT_FILE = "checkpoint.json"
CHECKPOINT_VERSION = 1


def _nonempty(path: str | None) -> bool:
    try:
        return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: str, data) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _legacy_iteration_entry(itdir: str, it: int) -> dict | None:
    """Rebuild a checkpoint entry for iteration `it` from files written by v0.12.3 and earlier."""
    sculta = os.path.join(itdir, f"v{it}.sculta")
    glb = os.path.join(itdir, f"v{it}.glb")
    sheet = os.path.join(itdir, f"v{it}_sheet.png")
    if not (_nonempty(sculta) and _nonempty(glb) and _nonempty(sheet)):
        return None
    ev = _read_json(os.path.join(itdir, f"v{it}_eval.json"))
    ev = ev if isinstance(ev, dict) else {}
    repairs = ev.get("repairs")
    if not isinstance(repairs, int):
        repairs = 0
        while os.path.exists(os.path.join(itdir, f"v{it}_repair{repairs + 1}_response.txt")):
            repairs += 1
    build = os.path.join(itdir, f"v{it}_repair{repairs}_build.py" if repairs else f"v{it}_build.py")
    if not _nonempty(build):
        build = os.path.join(itdir, f"v{it}_build.py")
    mode = ev.get("builder") if ev.get("builder") in ("python", "sculta") else None
    if mode is None or (mode == "python" and not _nonempty(build)):
        mode = "python" if _nonempty(build) else "sculta"
    post = os.path.join(itdir, f"v{it}_post.glb")
    post_ok = _nonempty(post)
    pp = ev.get("postprocess") if isinstance(ev.get("postprocess"), dict) else None
    resp = os.path.join(itdir, f"v{it}_repair{repairs}_response.txt" if repairs else f"v{it}_response.txt")
    if not os.path.exists(resp):
        resp = os.path.join(itdir, f"v{it}_response.txt")
    lint = _read_json(os.path.join(itdir, f"v{it}_lint.json"))
    return {
        "iteration": it, "mode": mode, "builder": mode, "repairs": repairs, "compiled": True,
        "rendered": True, "analyzed": bool(ev),
        # Blender ran for this iteration if its GLB exists, or eval.json says it was attempted (and failed).
        "postprocessed": post_ok or pp is not None,
        "postprocess_stats": pp,
        "connectivity": ev.get("connectivity"),
        "lint": lint if isinstance(lint, dict) else None,
        "hero_rendered": bool(ev.get("hero_rendered", _nonempty(os.path.join(itdir, f"v{it}_hero.png")))),
        "sheet_rendered": bool(ev.get("sheet_rendered", True)),
        "src_file": os.path.basename(build) if mode == "python" else f"v{it}.sculta",
        "sculta_file": f"v{it}.sculta", "glb_file": f"v{it}.glb",
        "post_glb_file": f"v{it}_post.glb" if post_ok else None,
        "hero_file": f"v{it}_hero.png", "sheet_file": f"v{it}_sheet.png",
        "response_file": os.path.basename(resp),
        "legacy": True,
    }


def _checkpoint_entry_valid(itdir: str, it: int, e) -> bool:
    if not isinstance(e, dict) or e.get("iteration") != it or not e.get("compiled"):
        return False
    for key in ("sculta_file", "glb_file", "sheet_file"):
        name = e.get(key)
        if not isinstance(name, str) or os.path.basename(name) != name or not _nonempty(os.path.join(itdir, name)):
            return False
    return True



def _accepts_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def generate_model(image_path: str, opts: GenOptions,
                   progress: Callable[[dict], None] | None = None,
                   log: Callable[[str], None] | None = None) -> dict:
    """Run the full generation loop. Returns metrics dict; raises on failure."""
    log = log or (lambda s: None)
    progress = progress or (lambda d: None)
    if opts.input_mode not in INPUT_MODES:
        raise GenerationError(f"input_mode must be one of {INPUT_MODES}")
    if opts.iters < 1:
        raise GenerationError("iters must be >= 1")
    try:
        builder_mode = normalize_builder_mode(opts.builder_mode)
    except ValueError as e:
        raise GenerationError(str(e)) from None
    try:
        max_sculta_bytes = configured_max_sculta_bytes()
        env_build_timeout = configured_build_timeout_s()
        settings = options(opts.post_options)
        studio_render = settings["studio_render"] and blender_render_enabled()
        settings["studio_render"] = studio_render
    except ValueError as e:
        raise GenerationError(str(e)) from None
    if opts.build_timeout is None:
        build_timeout = env_build_timeout
    else:
        build_timeout = float(opts.build_timeout)
        if not (build_timeout > 0):
            raise GenerationError("build_timeout must be > 0")
    provider_name = normalize_provider(opts.provider)
    prov_kwargs = {}
    if opts.base_url:
        prov_kwargs["base_url"] = opts.base_url
    if provider_name == "worker" and opts.extra.get("worker_registry") is not None:
        prov_kwargs["registry"] = opts.extra["worker_registry"]
    provider = get_provider(provider_name, **prov_kwargs)
    runner = ScultaRunner(opts.sculta_bin)
    runner.profile = normalize_lint_profile(opts.lint_profile)
    cancel_event = opts.cancel_event
    runner.cancel_event = cancel_event

    def check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise JobCanceledError("job canceled")
    cheat = cheat_sheet()

    out = os.path.abspath(opts.out_dir)
    itdir = os.path.join(out, "iterations")
    os.makedirs(itdir, exist_ok=True)
    t_start = time.time()

    ref = os.path.join(out, "input_normalized.png")
    img_info = normalize_image(image_path, ref, opts.max_image_size)
    post_requested = bool(opts.postprocess)
    blender_bin = resolve_blender(opts.blender_bin) if post_requested else None
    blender_ver = blender_version(blender_bin) if blender_bin else None
    if blender_bin and not blender_ver:
        blender_bin = None
    post_active = post_requested and (not studio_render or bool(blender_bin))
    variant = {"format": 2, "enabled": post_active, "options": settings if post_active else dict.fromkeys(settings, False), "blender": blender_ver,
               "profile": runner.profile, "sculta": sculta_version(runner.binary)}
    log(f"input normalized: {img_info.get('source_size')} -> {img_info.get('normalized_size')}; "
        f"sculta={runner.binary}; iterations={opts.iters}; builder={builder_mode}")
    if post_requested and studio_render and not blender_bin:
        log("WARNING: Blender post-process requested but no working 'blender' binary was found; "
            "falling back to the raw sculta GLB and sculta renders")
    elif post_active and not studio_render:
        log(f"Native GLB processing: {settings}. Cycles studio render disabled")
    elif post_active:
        log(f"Blender post-process enabled (Blender {blender_ver}): {settings}"
            + (" + Cycles CPU studio render per iteration" if studio_render
               else "; Cycles studio render disabled (SCULTA_GEN_BLENDER_RENDER)"))
    else:
        log("Blender post-process disabled for this job (raw sculta GLB + sculta renders)")

    metrics: dict = {
        "provider": provider_name, "model": opts.model, "input_image": os.path.basename(image_path),
        "input_mode": opts.input_mode, "prompt_hint": opts.prompt or None, "effort": opts.effort,
        "max_tokens": opts.max_tokens, "requested_iterations": opts.iters, "image": img_info,
        "sculta": runner.binary, "builder_mode": builder_mode, "iterations": [], "usage_total": {},
        "status": "running", "postprocess": post_requested, "variant": variant,
        "postprocess_stats": {"requested": post_requested, "applied": False, "blender_available": bool(blender_bin),
                              "blender_version": blender_ver,
                              "fallback_reason": ("blender not available" if post_requested and studio_render and not blender_bin
                                                  else None)},
    }
    metrics_path = os.path.join(out, "metrics.json")
    calls: list[dict] = []
    metrics["calls"] = calls

    def save():
        metrics["wall_seconds"] = round(time.time() - t_start, 2)
        try:
            _annotate_costs(metrics)
        except Exception as e:  # noqa: BLE001
            log(f"cost estimate skipped ({type(e).__name__}: {e})")
        tmp = metrics_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(metrics, f, indent=2)
        os.replace(tmp, metrics_path)

    def call(system, messages, tag, label):
        log(f"{label}: calling {provider_name}/{opts.model}...")
        t_call = time.time()

        def heartbeat(info):
            if isinstance(info, dict) and info.get("message"):
                log(f"{label}: {info['message']}")
                return
            log(f"{label}: streaming... {info.get('chars', 0)} chars ({int(info.get('elapsed_s', 0))}s)")

        check_cancel()
        kwargs = {"on_progress": heartbeat}
        if cancel_event is not None and _accepts_kwarg(provider.generate, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        try:
            text, usage = provider.generate(system, messages, opts.model, opts.max_tokens, opts.effort, **kwargs)
        except TypeError as e:
            # tolerate providers/mocks with the older signature (no on_progress)
            if "on_progress" not in str(e):
                raise
            text, usage = provider.generate(system, messages, opts.model, opts.max_tokens, opts.effort)
        check_cancel()
        _add_usage(metrics["usage_total"], usage)
        calls.append({"tag": tag, **usage})
        el = usage.get("elapsed_s")
        if el is None:
            el = round(time.time() - t_call, 2)
        log(f"{label}: response received in {el}s, {len(text)} chars, "
            f"tokens in={usage.get('input_tokens')} out={usage.get('output_tokens')} "
            f"total={usage.get('total_tokens')} finish={usage.get('finish_reason')}")
        log(f"{tag}: in={usage.get('input_tokens')} out={usage.get('output_tokens')} "
            f"{usage.get('elapsed_s')}s finish={usage.get('finish_reason')}")
        return text

    def compile_logged(path, glb, label):
        check_cancel()
        log(f"{label}: running sculta eval...")
        t_c = time.time()
        ok_, err_, info_ = runner.compile_script(path, glb)
        dt = round(time.time() - t_c, 2)
        if ok_:
            log(f"{label}: sculta eval ok in {dt}s")
        else:
            first = (err_ or "").strip().splitlines()
            log(f"{label}: sculta eval FAILED in {dt}s: {(first[0] if first else '')[:300]}")
        return ok_, err_, info_

    best = None  # dict(iteration, script, glb, hero, sheet, response, mode, build, connectivity, lint)
    prev = None
    scratch_root = os.path.join(out, "_build")

    def author(text: str, it: int, stem: str, label: str):
        """Detect python vs raw sculta, run build.py in the sandbox for python, write the .sculta."""
        mode, src = extract_authored(text, builder_mode)
        spath = os.path.join(itdir, f"v{it}.sculta")
        suffix = "" if stem == f"v{it}" else "_" + stem.split("_", 1)[1]
        info_b: dict = {"mode": mode}
        if mode == "python":
            bpath = os.path.join(itdir, f"{stem}_build.py")
            for bp in (bpath, os.path.join(itdir, f"iter_{it:02d}{suffix}_build.py")):
                with open(bp, "w") as f:
                    f.write(src)
            info_b["build_py"] = bpath
            log(f"{label}: running build.py in sandbox (timeout {build_timeout:g}s)...")
            check_cancel()
            res = run_build_py(src, os.path.join(scratch_root, f"{it}_{stem}"), timeout=build_timeout,
                               max_bytes=max_sculta_bytes, cancel_event=cancel_event)
            info_b.update({"build_ok": res.ok, "build_seconds": res.elapsed_s})
            if not res.ok:
                last = (res.error.strip().splitlines() or [""])[-1]
                log(f"{label}: build.py FAILED in {res.elapsed_s}s: {last[:300]}")
                return False, res.error, None, src, info_b
            log(f"{label}: build.py ok in {res.elapsed_s}s, generated {len(res.sculta.splitlines())} .sculta lines")
            sculta_src = res.sculta
        else:
            if builder_mode == "python":
                log(f"{label}: response contains raw .sculta instead of Python; using raw .sculta fallback")
            sculta_src = src if src.strip() else extract_code(text)
        target = os.path.join(itdir, f"{stem}.sculta")
        with open(target, "w") as f:
            f.write(sculta_src)
        if stem == f"v{it}":
            shutil.copyfile(target, os.path.join(itdir, f"iter_{it:02d}.sculta"))
        if not sculta_src.strip():
            return False, "the response did not contain a code block", target, src, info_b
        return True, "", target, src, info_b

    # ---- resume: find iterations already completed on disk (checkpoint.json, or v0.12.3 files) ----
    ckpt_path = os.path.join(itdir, CHECKPOINT_FILE)
    ckpt: dict = {"version": CHECKPOINT_VERSION, "iterations": {}}
    prior_ckpt = _read_json(ckpt_path)
    prior_metrics = _read_json(metrics_path)
    ck_iters = prior_ckpt.get("iterations") if isinstance(prior_ckpt, dict) else None
    ck_iters = ck_iters if isinstance(ck_iters, dict) else {}
    restored_entries: dict[int, dict] = {}
    for _it in range(1, opts.iters + 1):
        _e = ck_iters.get(str(_it))
        if _checkpoint_entry_valid(itdir, _it, _e):
            restored_entries[_it] = dict(_e)
            ckpt["iterations"][str(_it)] = dict(_e)
            continue
        _leg = _legacy_iteration_entry(itdir, _it)
        if _leg:
            restored_entries[_it] = _leg
    if restored_entries:
        src_m = prior_ckpt if isinstance(prior_ckpt, dict) and isinstance(prior_ckpt.get("calls"), list) else prior_metrics
        if isinstance(src_m, dict):
            old_calls = src_m.get("calls")
            if isinstance(old_calls, list):
                calls[:] = [c for c in old_calls if isinstance(c, dict)]
            old_usage = src_m.get("usage_total")
            if isinstance(old_usage, dict) and old_usage:
                metrics["usage_total"] = dict(old_usage)
            elif calls:
                for c in calls:
                    _add_usage(metrics["usage_total"], c)
        # keep records of earlier iterations that failed to compile (no artifacts to restore)
        old_recs = None
        for src_r in (prior_ckpt, prior_metrics):
            if isinstance(src_r, dict) and isinstance(src_r.get("metrics_iterations", src_r.get("iterations")), list):
                old_recs = src_r.get("metrics_iterations", src_r.get("iterations"))
                break
        prior_failed_recs = [r for r in (old_recs or []) if isinstance(r, dict) and not r.get("compiled")]
        log(f"resume: found completed iteration(s) on disk: {sorted(restored_entries)}")
    else:
        prior_failed_recs = []

    def save_checkpoint():
        ckpt["metrics_iterations"] = list(metrics["iterations"])
        ckpt["calls"] = list(calls)
        ckpt["usage_total"] = dict(metrics.get("usage_total") or {})
        try:
            _write_json_atomic(ckpt_path, ckpt)
        except OSError as e:
            log(f"checkpoint: could not write {CHECKPOINT_FILE} ({type(e).__name__}: {e})")

    def entry_path(e: dict, key: str, default: str | None = None) -> str | None:
        name = e.get(key) or default
        if not isinstance(name, str) or os.path.basename(name) != name:
            return None
        return os.path.join(itdir, name)

    def iteration_done(e: dict) -> bool:
        if e.get("variant") != variant and (e.get("variant") or post_active or e.get("post_glb_file") or variant["sculta"]):
            return False
        for key,sha in e.get("hashes",{}).items():
            file = entry_path(e,key)
            if not file or not _nonempty(file) or digest(file) != sha:
                return False
        if e.get("postprocess_stats") and not e["postprocess_stats"].get("ok"):
            return False
        if not e.get("analyzed", True):
            return False
        if post_active and not e.get("postprocessed"):
            return False
        return True

    def set_best_prev(it, spath, glb, model_glb, pp, hero, hero_ok, sheet, sheet_ok, resp, mode, build_py, conn, lint):
        nonlocal best, prev
        best = {"iteration": it, "script": spath, "glb": model_glb, "raw_glb": glb,
                "postprocess": pp, "hero": hero if hero_ok else None,
                "sheet": sheet if sheet_ok else (hero if hero_ok else None), "response": resp,
                "mode": mode, "build": build_py, "connectivity": conn, "lint": lint}
        prev = None
        if best["sheet"]:
            if mode == "python" and build_py and os.path.exists(build_py):
                with open(build_py) as f:
                    prev_src = f.read()
            else:
                with open(spath) as f:
                    prev_src = f.read()
            sculta_text = ""
            sculta_bytes = None
            if spath and os.path.isfile(spath):
                with open(spath) as f:
                    sculta_text = f.read()
                sculta_bytes = os.path.getsize(spath)
            prev = {"src": prev_src, "sheet": best["sheet"], "mode": mode, "connectivity": conn, "lint": lint,
                    "iteration": it, "sculta_path": spath, "sculta": sculta_text, "sculta_bytes": sculta_bytes}

    def review_change(src, sculta_now, glb, it):
        same = unchanged_from_last_success(src, sculta_now, prev)
        if same or not prev:
            return same
        request = " ".join(
            entry["comment"] for entry in normalize_refinements(opts.refinements)
            if entry["from_iteration"] < it <= entry["to_iteration"]
        ) or opts.prompt or ""
        return density_only(prev.get("sculta"), sculta_now, best["raw_glb"], glb, request)

    def restore_completed(it: int, e: dict) -> None:
        for r_ in prior_failed_recs:
            if r_.get("iteration") == it and not any(x.get("iteration") == it for x in metrics["iterations"]):
                metrics["iterations"].append(dict(r_))
        spath = os.path.join(itdir, f"v{it}.sculta")
        glb = os.path.join(itdir, f"v{it}.glb")
        hero = os.path.join(itdir, f"v{it}_hero.png")
        sheet = os.path.join(itdir, f"v{it}_sheet.png")
        ev = _read_json(os.path.join(itdir, f"v{it}_eval.json"))
        ev = ev if isinstance(ev, dict) else {}
        rec = e.get("rec") if isinstance(e.get("rec"), dict) else None
        if rec is None:
            rec = next((dict(r_) for r_ in ((prior_metrics or {}).get("iterations") or [])
                        if isinstance(r_, dict) and r_.get("iteration") == it and r_.get("compiled")), None) \
                if isinstance(prior_metrics, dict) else None
        mode = e.get("mode") if e.get("mode") in ("python", "sculta") else "sculta"
        repairs = e.get("repairs") if isinstance(e.get("repairs"), int) else 0
        if rec is None:
            stats = ev.get("glb") if isinstance(ev.get("glb"), dict) else runner.inspect_glb(glb, spath)
            conn0 = e.get("connectivity") if isinstance(e.get("connectivity"), dict) else (ev.get("connectivity") or {})
            pp0 = e.get("postprocess_stats") if isinstance(e.get("postprocess_stats"), dict) else None
            lb = ev.get("lint") if isinstance(ev.get("lint"), dict) else _lint_brief(e.get("lint"))
            rec = {"iteration": it, "repairs": repairs, "compiled": True, "builder": mode,
                   "hero_rendered": bool(e.get("hero_rendered", _nonempty(hero))),
                   "sheet_rendered": bool(e.get("sheet_rendered", _nonempty(sheet))),
                   "faces": stats.get("faces"), "parts": stats.get("parts"), "instances": stats.get("instances"),
                   "watertight": stats.get("watertight"), "glb_bytes": stats.get("glb_bytes"),
                   "strict": ev.get("strict", True), "warnings": ev.get("warnings") or [],
                   "postprocess": ({"applied": bool(pp0.get("ok")),
                                    "postprocess_elapsed_s": pp0.get("postprocess_elapsed_s"),
                                    "render_elapsed_s": pp0.get("render_elapsed_s"),
                                    "studio_render": bool(pp0.get("rendered")),
                                    "studio_render_disabled": bool(pp0.get("render_disabled")),
                                    "error": pp0.get("error")} if pp0 is not None else None),
                   "connectivity": {"status": conn0.get("status"),
                                    "connected_components": conn0.get("connected_components"),
                                    "floating_count": conn0.get("floating_count", 0),
                                    "floating_parts": [f_.get("name") for f_ in conn0.get("floating_parts") or []]},
                   "lint": lb, "repair": ev.get("repair")}
        rec = dict(rec)
        rec["restored_from_checkpoint"] = True
        metrics["iterations"].append(rec)
        conn = e.get("connectivity") if isinstance(e.get("connectivity"), dict) else ev.get("connectivity")
        lint = e.get("lint") if isinstance(e.get("lint"), dict) else _read_json(os.path.join(itdir, f"v{it}_lint.json"))
        if not isinstance(lint, dict):
            lint = _lint_unavailable_safe()
        pp = e.get("postprocess_stats") if isinstance(e.get("postprocess_stats"), dict) else None
        post_glb = entry_path(e, "post_glb_file", f"v{it}_post.glb")
        model_glb = post_glb if (post_active and pp and pp.get("ok") and _nonempty(post_glb)) else glb
        if pp is None and post_active and e.get("post_glb_file") and _nonempty(post_glb) and e.get("postprocessed"):
            pp = {"ok": True}
            model_glb = post_glb
        hero_ok = bool(e.get("hero_rendered", True)) and _nonempty(hero)
        sheet_ok = bool(e.get("sheet_rendered", True)) and _nonempty(sheet)
        resp = entry_path(e, "response_file", f"v{it}_response.txt")
        build_py = entry_path(e, "src_file") if mode == "python" else None
        if mode == "python" and not (build_py and os.path.exists(build_py)):
            build_py = os.path.join(itdir, f"v{it}_build.py")
        set_best_prev(it, spath, glb, model_glb, pp, hero, hero_ok, sheet, sheet_ok, resp, mode, build_py, conn, lint)
        ckpt["iterations"][str(it)] = {k: v for k, v in e.items() if k != "legacy"}
        ckpt["iterations"][str(it)]["rec"] = {k: v for k, v in rec.items() if k != "restored_from_checkpoint"}
        best["feedback"] = json.dumps({"triangle_cost": rec.get("triangle_cost"), **(rec.get("rig") or {})})[:16000]
        save()

    try:
        for it in range(1, opts.iters + 1):
            check_cancel()
            saved = restored_entries.get(it)
            resume_compiled = False
            if saved is not None and iteration_done(saved):
                log(f"iter {it}: restored from checkpoint (skipping LLM call)")
                restore_completed(it, saved)
                continue
            if saved is not None:
                resume_compiled = True
                if post_active and not saved.get("postprocessed"):
                    log(f"iter {it}: restored compiled model from checkpoint "
                        "(skipping LLM call, running Blender post-process)")
                else:
                    log(f"iter {it}: restored compiled model from checkpoint (skipping LLM call)")
            else:
                progress({"iteration": it, "stage": "generating"})
                if it == 1 or prev is None:
                    system = SYSTEM_PY_BLUEPRINT if builder_mode == "python" else SYSTEM_BLUEPRINT
                    first_text = prompt_iter1(cheat, opts.input_mode, opts.prompt, builder_mode)
                    user_block = refinement_prompt_section(opts.refinements, it)
                    if user_block:
                        first_text = first_text + "\n" + user_block
                        log(f"iter {it}: applying user refinement request")
                    messages = [{"role": "user", "content": [
                        {"type": "text", "text": first_text},
                        {"type": "image", "path": ref}]}]
                else:
                    system = SYSTEM_PY if prev["mode"] == "python" else SYSTEM
                    prev_sculta_bytes = prev.get("sculta_bytes")
                    if prev_sculta_bytes is None and prev.get("sculta_path") and os.path.isfile(prev["sculta_path"]):
                        prev_sculta_bytes = os.path.getsize(prev["sculta_path"])
                    refine_text = prompt_refine(prev["src"], it, opts.input_mode, opts.prompt,
                                                prev["mode"], prev.get("connectivity"),
                                                prev.get("lint"), cheat=cheat,
                                                build_timeout=build_timeout,
                                                max_sculta_bytes=max_sculta_bytes,
                                                current_sculta_bytes=prev_sculta_bytes)
                    user_block = refinement_prompt_section(opts.refinements, it)
                    if best.get("feedback"):
                        refine_text += "\nPrevious scene costs and rig review. Correct issues and preserve working controls: " + best["feedback"]
                    if user_block:
                        refine_text = refine_text + "\n" + user_block
                        log(f"iter {it}: applying user refinement request")
                    messages = [{"role": "user", "content": [
                        {"type": "text", "text": refine_text},
                        {"type": "image", "path": ref},
                        {"type": "image", "path": prev["sheet"]}]}]
                rec: dict = {"iteration": it, "repairs": 0, "compiled": False}
                text = call(system, messages, f"v{it}", f"iter {it}")
                with open(os.path.join(itdir, f"v{it}_response.txt"), "w") as f:
                    f.write(text)
                spath = os.path.join(itdir, f"v{it}.sculta")
                glb = os.path.join(itdir, f"v{it}.glb")
                progress({"iteration": it, "stage": "compiling"})
                bok, berr, target, src, binfo = author(text, it, f"v{it}", f"iter {it}")
                mode = binfo["mode"]
                if bok:
                    ok, err, info = compile_logged(target, glb, f"iter {it}")
                    if ok and target != spath:
                        shutil.copyfile(target, spath)
                else:
                    ok, err, info = False, berr, None
                if ok:
                    sculta_now = ""
                    path_now = spath if os.path.isfile(spath) else target
                    if path_now and os.path.isfile(path_now):
                        with open(path_now) as f:
                            sculta_now = f.read()
                    same = review_change(src, sculta_now, glb, it)
                    if same:
                        ok, err, info = False, same, None
                        log(f"iter {it}: rejected unchanged result ({same.split(';')[0]})")

                last_intent = extract_rig(text) or {}
                repairs = 0
                while not ok and repairs < opts.max_repairs:
                    repairs += 1
                    rec["repairs"] = repairs
                    progress({"iteration": it, "stage": f"repairing ({repairs}/{opts.max_repairs})"})
                    log(f"iter {it}: repair attempt {repairs}/{opts.max_repairs}")
                    gen = None
                    if mode == "python" and bok and target and os.path.exists(target):
                        with open(target) as f:
                            gen = f.read()
                    last_ok = prev["src"] if prev else None
                    last_mode = prev.get("mode") if prev else None
                    prev_sculta_bytes = prev.get("sculta_bytes") if prev else None
                    if prev_sculta_bytes is None and prev and prev.get("sculta_path") and os.path.isfile(prev["sculta_path"]):
                        prev_sculta_bytes = os.path.getsize(prev["sculta_path"])
                    rtext = call(SYSTEM_PY if mode == "python" else SYSTEM, [{"role": "user", "content": [
                        {"type": "text", "text": prompt_repair(
                            src, err, cheat, mode, gen,
                            last_successful_src=last_ok,
                            last_successful_mode=last_mode,
                            refinement_block=refinement_prompt_section(opts.refinements, it),
                            build_timeout=build_timeout,
                            max_sculta_bytes=max_sculta_bytes,
                            current_sculta_bytes=prev_sculta_bytes) + "\nRetain and revalidate the complete rig: " +
                            json.dumps(last_intent)[:16000]}]}], f"v{it}_repair{repairs}",
                        f"iter {it} repair {repairs}")
                    with open(os.path.join(itdir, f"v{it}_repair{repairs}_response.txt"), "w") as f:
                        f.write(rtext)
                    if extract_rig(rtext) is not None:
                        last_intent = extract_rig(rtext)
                    bok, berr, target, src, binfo = author(rtext, it, f"v{it}_repair{repairs}",
                                                          f"iter {it} repair {repairs}")
                    mode = binfo["mode"]
                    if bok:
                        ok, err, info = compile_logged(target, glb, f"iter {it} repair {repairs}")
                        if ok:
                            sculta_now = ""
                            if target and os.path.isfile(target):
                                with open(target) as f:
                                    sculta_now = f.read()
                            same = review_change(src, sculta_now, glb, it)
                            if same:
                                ok, err, info = False, same, None
                                log(f"iter {it} repair {repairs}: rejected unchanged result ({same.split(';')[0]})")
                            else:
                                shutil.copyfile(target, spath)
                                shutil.copyfile(target, os.path.join(itdir, f"iter_{it:02d}.sculta"))
                                if mode == "python":
                                    shutil.copyfile(binfo["build_py"], os.path.join(itdir, f"iter_{it:02d}_build.py"))
                    else:
                        ok, err, info = False, berr, None

                rec["compiled"] = ok
                rec["builder"] = mode
                if not ok:
                    rec["error"] = err[:2000]
                    metrics["iterations"].append(rec)
                    save()
                    log(f"v{it}: failed to compile after {repairs} repairs")
                    continue

            if resume_compiled:
                spath = os.path.join(itdir, f"v{it}.sculta")
                glb = os.path.join(itdir, f"v{it}.glb")
                ev_prev = _read_json(os.path.join(itdir, f"v{it}_eval.json"))
                ev_prev = ev_prev if isinstance(ev_prev, dict) else {}
                repairs = saved.get("repairs") if isinstance(saved.get("repairs"), int) else 0
                mode = saved.get("mode") if saved.get("mode") in ("python", "sculta") else "sculta"
                info = {"compiled_with": "--no-strict" if ev_prev.get("strict") is False else None,
                        "warnings": ev_prev.get("warnings") or [], "repair": ev_prev.get("repair")}
                binfo = {"mode": mode}
                if mode == "python":
                    bp = entry_path(saved, "src_file")
                    binfo["build_py"] = bp if bp and os.path.exists(bp) else os.path.join(itdir, f"v{it}_build.py")
                rec = {"iteration": it, "repairs": repairs, "compiled": True, "builder": mode}
                hero = os.path.join(itdir, f"v{it}_hero.png")
                sheet = os.path.join(itdir, f"v{it}_sheet.png")
                hero_ok = bool(saved.get("hero_rendered", True)) and _nonempty(hero)
                sheet_ok = _nonempty(sheet)
                if saved.get("variant") != variant or saved.get("hashes"):
                    ok,err,info = compile_logged(spath,glb,f"iter {it} revalidate")
                    if not ok:
                        raise GenerationError(err)
                    resume_compiled = False
                    for stale in (sheet,hero,os.path.join(itdir,f"v{it}_post.glb")):
                        Path(stale).unlink(missing_ok=True)
            if not resume_compiled:
                progress({"iteration": it, "stage": "rendering"})
                hero = os.path.join(itdir, f"v{it}_hero.png")
                sheet = os.path.join(itdir, f"v{it}_sheet.png")
                check_cancel()
                log(f"iter {it}: rendering hero + 4-view sheet...")
                t_r = time.time()
                hero_ok = runner.render_hero(spath, info, hero)
                sheet_ok = runner.render_sheet(spath, info, sheet)
                log(f"iter {it}: render done in {round(time.time() - t_r, 2)}s hero={hero_ok} sheet={sheet_ok}")
            # checkpoint: compiled + rendered (before Blender), so a crash in Blender can resume here
            if _nonempty(spath) and _nonempty(glb) and _nonempty(sheet):
                _bp = binfo.get("build_py") if mode == "python" else None
                ckpt["iterations"][str(it)] = {
                    "iteration": it, "mode": mode, "builder": mode, "repairs": repairs, "compiled": True,
                    "rendered": True, "analyzed": False, "postprocessed": False, "postprocess_stats": None,
                    "connectivity": None, "lint": None,
                    "hero_rendered": bool(hero_ok), "sheet_rendered": bool(sheet_ok),
                    "src_file": os.path.basename(_bp) if _bp else f"v{it}.sculta",
                    "sculta_file": f"v{it}.sculta", "glb_file": f"v{it}.glb", "post_glb_file": None,
                    "hero_file": f"v{it}_hero.png", "sheet_file": f"v{it}_sheet.png",
                    "response_file": f"v{it}_repair{repairs}_response.txt" if repairs else f"v{it}_response.txt",
                }
                save_checkpoint()
            raw_intent, diagnostics = intent(Path(itdir),it,repairs,glb,bool(refinement_prompt_section(opts.refinements,it)))
            if raw_intent:
                apply_rig_to_glb(glb,raw_intent,report=diagnostics,dry_run=True)
            if diagnostics["issues"]:
                log(f"iter {it}: rig review {diagnostics['issues'][:6]}")
            rec["triangle_cost"] = triangle_cost(glb)
            rec["rig"] = diagnostics
            rec["refined"] = bool(refinement_prompt_section(opts.refinements,it))
            rec["source_sha256"] = digest(spath)
            rec["selected_sha256"] = digest(glb)
            # connectivity on the raw sculta GLB: original node names, before bevels
            pp = None
            model_glb = glb
            if post_active:
                check_cancel()
                progress({"iteration": it, "stage": "post-processing (Blender)"})
                post_glb = os.path.join(itdir, f"v{it}_post.glb")
                pp_kw = ({"cancel_event": cancel_event}
                         if _accepts_kwarg(_postprocess_iteration, "cancel_event") else {})
                if _accepts_kwarg(_postprocess_iteration, "post_options"):
                    pp_kw["post_options"] = settings
                pp = _postprocess_iteration(glb, post_glb, sheet, f"iter {it}", blender_bin,
                                            float(opts.blender_timeout or BLENDER_TIMEOUT_S), log, **pp_kw)
                if pp.get("ok"):
                    model_glb = post_glb
                    sheet_ok = sheet_ok or bool(pp.get("rendered"))
                _ce = ckpt["iterations"].get(str(it))
                if _ce is not None:
                    _ce["postprocessed"] = True
                    _ce["postprocess_stats"] = pp
                    _ce["post_glb_file"] = f"v{it}_post.glb" if (pp.get("ok") and _nonempty(post_glb)) else None
                    _ce["sheet_rendered"] = bool(sheet_ok)
                    save_checkpoint()
            stats = annotate_inspect(runner.inspect_glb(glb, spath), glb)
            try:
                conn = analyze_glb_connectivity(glb)
            except Exception as e:  # noqa: BLE001
                conn = {"status": "error", "error": f"{type(e).__name__}: {e}"[:300]}
            log(f"[iter {it}] {summarize(conn)}")
            check_cancel()
            lint = run_lint(spath, runner=runner, profile=opts.lint_profile)
            try:
                with open(os.path.join(itdir, f"v{it}_lint.json"), "w") as f:
                    json.dump(lint, f, indent=2)
                sub = os.path.join(itdir, f"v{it}")
                os.makedirs(sub, exist_ok=True)
                with open(os.path.join(sub, "lint.json"), "w") as f:
                    json.dump(lint, f, indent=2)
            except OSError:
                pass
            log(f"[iter {it}] {lint_summary(lint)}" + (f" ({lint.get('error')})" if not lint.get("available") else ""))
            lint_brief = _lint_brief(lint)
            progress({"iteration": it, "stage": "lint", "lint": lint_brief})
            relaxed = bool(info and info.get("compiled_with") == "--no-strict")
            warns = list((info or {}).get("warnings") or []) if relaxed else []
            with open(os.path.join(itdir, f"v{it}_eval.json"), "w") as f:
                json.dump({"compiled": True, "repairs": repairs, "builder": mode, "hero_rendered": hero_ok,
                           "sheet_rendered": sheet_ok, "strict": not relaxed,
                           "strict_error": (info or {}).get("strict_error") if relaxed else None,
                           "warnings": warns, "glb": stats, "connectivity": conn,
                           "postprocess": pp, "lint": lint_brief,
                           "rig":diagnostics,"variant":variant,"repair": (info or {}).get("repair")}, f, indent=2)
            rec.update({"hero_rendered": hero_ok, "sheet_rendered": sheet_ok,
                        "faces": stats.get("faces"), "tris": stats.get("tris"),
                        "scene_triangles": stats.get("scene_triangles"),
                        "stored_triangles": stats.get("stored_triangles"),
                        "parts": stats.get("parts"),
                        "instances": stats.get("instances"),
                        "watertight": stats.get("watertight"), "glb_bytes": stats.get("glb_bytes"),
                        "strict": not relaxed, "warnings": warns,
                        "postprocess": ({"applied": bool(pp.get("ok")),
                                         "postprocess_elapsed_s": pp.get("postprocess_elapsed_s"),
                                         "render_elapsed_s": pp.get("render_elapsed_s"),
                                         "studio_render": bool(pp.get("rendered")),
                                         "studio_render_disabled": bool(pp.get("render_disabled")),
                                         "error": pp.get("error")} if pp is not None else None),
                        "connectivity": {"status": conn.get("status"),
                                         "connected_components": conn.get("connected_components"),
                                         "floating_count": conn.get("floating_count"),
                                         "floating_parts": [f_.get("name") for f_ in conn.get("floating_parts") or []]},
                        "lint": lint_brief, "repair": (info or {}).get("repair")})
            metrics["iterations"].append(rec)
            save()
            log(f"v{it}: compiled (repairs={repairs}) faces={stats.get('faces')} "
                f"tris={stats.get('tris')} scene_triangles={stats.get('scene_triangles')} sheet={sheet_ok}")
            resp = os.path.join(itdir, f"v{it}_repair{repairs}_response.txt" if repairs else f"v{it}_response.txt")
            build_py = binfo.get("build_py") if mode == "python" else None
            set_best_prev(it, spath, glb, model_glb, pp, hero, hero_ok, sheet, sheet_ok, resp, mode, build_py,
                          conn, lint)
            _ce = ckpt["iterations"].get(str(it))
            if _ce is None:
                _ce = {"iteration": it, "sculta_file": f"v{it}.sculta", "glb_file": f"v{it}.glb",
                       "hero_file": f"v{it}_hero.png", "sheet_file": f"v{it}_sheet.png"}
                ckpt["iterations"][str(it)] = _ce
            _ce.pop("legacy", None)
            _ce.update({"variant": variant, "mode": mode, "builder": mode, "repairs": repairs, "compiled": True, "rendered": True,
                        "analyzed": True,
                        "postprocessed": bool(pp is not None) or not post_active,
                        "postprocess_stats": pp,
                        "post_glb_file": f"v{it}_post.glb" if (pp and pp.get("ok") and _nonempty(
                            os.path.join(itdir, f"v{it}_post.glb"))) else None,
                        "connectivity": conn, "lint": lint,
                        "hero_rendered": bool(hero_ok), "sheet_rendered": bool(sheet_ok),
                        "src_file": os.path.basename(build_py) if build_py else f"v{it}.sculta",
                        "response_file": os.path.basename(resp),
                        "rec": dict(rec)})
            _ce["hashes"] = {key:digest(entry_path(_ce,key)) for key in
                             ("glb_file","post_glb_file","sheet_file","sculta_file","response_file")
                             if _ce.get(key) and _nonempty(entry_path(_ce,key))}
            best["feedback"] = json.dumps({"triangle_cost":rec["triangle_cost"],"issues":diagnostics["issues"],
                "unclassified_emitters":diagnostics.get("unclassified_emitters",[]),
                "passive_emitters":diagnostics.get("passive_emitters",[]),
                "excluded_emitters":diagnostics.get("excluded_emitters",[]),
                "fused_geometry":diagnostics.get("fused_geometry",[]),
                "ambiguous":diagnostics.get("ambiguous",{}),
                "travel":diagnostics.get("travel",{}),
                "light_groups":diagnostics.get("light_groups",[]),
                "steering":diagnostics.get("steering",{}),
                "intent":raw_intent})[:16000]
            save_checkpoint()

        if best is None:
            raise GenerationError("no iteration produced a compilable .sculta model")

        for name in ("model_raw.glb","preview_sheet.png","rig.json","build.py"):
            (Path(out)/name).unlink(missing_ok=True)
        shutil.copyfile(best["glb"], os.path.join(out, "model.glb"))
        ppb = best.get("postprocess")
        applied = bool(ppb and ppb.get("ok") and best["glb"] != best.get("raw_glb"))
        if applied:
            shutil.copyfile(best["raw_glb"], os.path.join(out, "model_raw.glb"))
        pst = metrics["postprocess_stats"]
        pst["applied"] = applied
        pst["final_render"] = "blender_cycles" if (applied and ppb.get("rendered")) else "sculta"
        if ppb is not None:
            for k in ("postprocess_elapsed_s", "render_elapsed_s", "elapsed_s", "meshes", "beveled", "bevel_skipped",
                      "merged_verts", "triangles_before", "triangles_after", "stored_triangles_before",
                      "stored_triangles_after", "glass", "paint", "rubber", "metal", "emissive",
                      "render_disabled"):
                pst[k] = ppb.get(k)
            pst["studio_render_disabled"] = bool(ppb.get("render_disabled"))
            if not applied:
                pst["fallback_reason"] = str(ppb.get("error") or "blender failed")[:500]
        pst["iterations"] = [{"iteration": r_.get("iteration"), **(r_.get("postprocess") or {})}
                             for r_ in metrics["iterations"] if r_.get("postprocess")]
        log(f"final model: {'Blender post-processed GLB' if applied else 'raw sculta GLB'}; "
            f"preview render: {pst['final_render']}")
        shutil.copyfile(best["script"], os.path.join(out, "model.sculta"))
        if best.get("mode") == "python" and best.get("build") and os.path.exists(best["build"]):
            shutil.copyfile(best["build"], os.path.join(out, "build.py"))
        metrics["builder_used"] = best.get("mode")
        metrics["connectivity"] = best.get("connectivity")
        final_lint = best.get("lint") or _lint_unavailable_safe()
        try:
            with open(os.path.join(out, "lint.json"), "w") as f:
                json.dump(final_lint, f, indent=2)
        except OSError:
            pass
        metrics["lint"] = _lint_brief(final_lint)
        log(f"final model: {lint_summary(final_lint)}")
        shutil.rmtree(scratch_root, ignore_errors=True)
        if best["sheet"]:
            shutil.copyfile(best["sheet"], os.path.join(out, "preview_sheet.png"))

        metrics["final_iteration"] = best["iteration"]

        frec = [r for r in metrics["iterations"] if r["iteration"] == best["iteration"]][0]
        model = Path(out)/"model.glb"
        raw, report = intent(Path(itdir),best["iteration"],frec.get("repairs",0),best["raw_glb"],bool(refinement_prompt_section(opts.refinements,best["iteration"])))
        try:
            stages = deliver(raw,report,best["raw_glb"],model,log)
            repair = frec.get("repair") or {}
            stages.update(direct=repair.get("direct",stages["selected"]),repair=repair)
            metrics["delivery"] = stages
            try:
                metrics["final_connectivity"] = analyze_glb_connectivity(str(model))
            except Exception as e:  # noqa: BLE001
                metrics["final_connectivity"] = {"status": "error", "error": f"{type(e).__name__}: {e}"[:300]}
            baseline = best.get("connectivity") or {}
            final = metrics["final_connectivity"]
            keys = ("connected_components", "floating_count")
            if (
                final.get("status") not in (None, "error")
                and baseline.get("status") not in (None, "error")
                and all(isinstance(final.get(k), int) and isinstance(baseline.get(k), int) for k in keys)
                and any(final[k] > baseline[k] for k in keys)
            ):
                raise GenerationError("Delivery increased disconnected components")
            stages["source_sha256"] = digest(best["script"])
            stages["compiled_with"] = "strict" if frec.get("strict") else "--no-strict"
            if ppb:
                pst.update({k:ppb.get(k) for k in ("skipped","normals","before","after")})
        except (ValueError, KeyError) as exc:
            raise GenerationError(f"Delivery validation failed: {exc}") from exc
        metrics["glb"] = annotate_inspect(
            runner.inspect_glb(str(model), os.path.join(out, "model.sculta")), str(model)
        )
        metrics["glb"]["strict"] = frec.get("strict")
        metrics["glb"]["warnings"] = frec.get("warnings")
        metrics["status"] = "completed"
        metrics["files"] = [f for f in OUTPUT_FILES if f == "metrics.json" or os.path.exists(os.path.join(out, f))]
        save()
        progress({"iteration": best["iteration"], "stage": "completed"})
        return metrics
    except JobCanceledError:
        metrics["status"] = "canceled"
        metrics.pop("error", None)
        save()
        save_checkpoint()
        log("generation canceled by user; completed iteration checkpoints are kept")
        raise
    except Exception as e:
        if cancel_event is not None and cancel_event.is_set():
            metrics["status"] = "canceled"
            metrics.pop("error", None)
            save()
            save_checkpoint()
            raise JobCanceledError("job canceled") from None
        metrics["status"] = "failed"
        metrics["error"] = f"{type(e).__name__}: {e}"[:2000]
        save()
        raise
