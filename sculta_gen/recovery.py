"""Rebind from the selected generation history, never from a converted GLB."""

import argparse
import json
import math
import re
import tempfile
from pathlib import Path

from .delivery import digest, measure, options, prepare
from .rig import (
    _entries,
    _pick_node_indices,
    apply_rig_to_glb,
    extract_rig,
    normalize_rig,
    read_glb,
    scene_index,
)
from .sculta_runner import ScultaRunner, sculta_version


def load(path):
    return json.loads(path.read_text()) if path.exists() else {}


def response(folder, it, repairs):
    return folder / (f"v{it}" + (f"_repair{repairs}" if repairs else "") + "_response.txt")


def intent(folder, it, repairs, glb, changed=False):
    """Explicit rig snapshots supersede earlier ones, including an explicit empty rig."""
    report = {"issues": [], "revision": it}
    for rev in range(it, 0, -1):
        if rev != it:
            ev = load(folder / f"v{rev}_eval.json")
            if not ev.get("compiled"):
                continue
            repairs = ev.get("repairs", 0)
        for attempt in range(repairs, -1, -1):
            src = response(folder, rev, attempt)
            if not src.exists():
                report["issues"].append([src.name, "missing response"])
                continue
            text = src.read_text()
            raw = extract_rig(text)
            if raw is None:
                if "```rig" in text:
                    report["issues"].append([src.name, "invalid rig"])
                continue
            # Old repair replies sometimes emitted only one category. Preserve independently
            # named targets unless this is an explicit deletion or replacement.
            if attempt and raw and not raw.get("complete") and (raw.get("nodes") or raw.get("materials")):
                for prior in range(attempt - 1, -1, -1):
                    prev = response(folder, rev, prior)
                    earlier = extract_rig(prev.read_text()) if prev.exists() else None
                    if earlier is None:
                        continue
                    if earlier.get("space", "sculta_z_up") == raw.get("space", "sculta_z_up"):
                        for kind in ("nodes", "materials"):
                            values = _entries(raw.get(kind))
                            for k, v in _entries(earlier.get(kind)).items():
                                if k not in values and k not in (raw.get("removed") or []):
                                    values[k] = v
                                    report["issues"].append([k, "retained from earlier repair, review"])
                            raw[kind] = values
                        raw.setdefault("inventory", earlier.get("inventory", []))
                    break
            report.update(
                source=src.name,
                response_sha256=digest(src),
                inventory=raw.get("inventory") if isinstance(raw.get("inventory"), list) else [],
            )
            if rev != it:
                old = folder / f"v{rev}.glb"
                if changed or not old.exists():
                    report["issues"].append([src.name, "changed request or missing previous scene"])
                    return None, report
                raw = compatible(raw, old, glb, report)
            if attempt != repairs or rev != it:
                report["issues"].append([src.name, "retained intent, review poses and assignments"])
            return raw, report
    report["issues"].append(["inventory", "no rig declaration, interaction unknown"])
    return None, report


def compatible(raw, old, current, report):
    """Require the same parent chain, frame, geometry and material ownership across revisions."""
    from .connectivity import _accessor

    def signature(path):
        g, ch = read_glb(str(path))
        paths, index = scene_index(g)
        parents = {c: i for i, n in enumerate(g["nodes"]) for c in n.get("children", [])}

        def tree(i):
            n = g["nodes"][i]
            shape = []
            if "mesh" in n:
                for p in g["meshes"][n["mesh"]]["primitives"]:
                    shape.append(
                        (
                            _accessor(g, ch[0][1], p["attributes"]["POSITION"]).tobytes(),
                            _accessor(g, ch[0][1], p["indices"]).tobytes() if "indices" in p else None,
                            g["materials"][p["material"]] if "material" in p else None,
                        )
                    )
            return (
                paths[i],
                {k: v for k, v in n.items() if k not in ("mesh", "children")},
                shape,
                [tree(c) for c in n.get("children", [])],
            )

        def identify(kind, name):
            if kind == "materials":
                # Paint survives a color/shape refinement only if its complete owner set,
                # primitive slots and shading role remain stable.
                specs = _entries(raw.get(kind))
                owners = []
                for i in paths:
                    if "mesh" not in g["nodes"][i]:
                        continue
                    for slot, p in enumerate(g["meshes"][g["nodes"][i]["mesh"]]["primitives"]):
                        if "material" not in p:
                            continue
                        mat = g["materials"][p["material"]]
                        if mat.get("name") != name:
                            continue
                        if "paintable" in (specs[name].get("tags") or []) and not specs[name].get("light"):
                            owners.append(
                                (
                                    paths[i],
                                    slot,
                                    mat.get("alphaMode", "OPAQUE"),
                                    any(mat.get("emissiveFactor", [])),
                                    sorted(mat.get("extensions", {})),
                                )
                            )
                        else:
                            owners.append((paths[i], slot, tree(i)))
                return sorted(owners, key=lambda row: row[:2])
            ids = _pick_node_indices(g, name, index)
            if not ids:
                return None
            i = ids[0]
            key = [tree(i)]
            while i in parents:
                i = parents[i]
                key.append({k: v for k, v in g["nodes"][i].items() if k not in ("mesh", "children")})
            return key

        return identify

    a, b = signature(old), signature(current)
    result = normalize_rig(raw)
    for kind in ("nodes", "materials"):
        for name in list(result[kind]):
            sig = a(kind, name)
            if not sig or sig != b(kind, name):
                del result[kind][name]
                report["issues"].append([name, "prior target changed or absent"])
    return result


def deliver(raw, report, baseline, model, log=print):
    side = Path(model).with_name("rig.json")
    side.unlink(missing_ok=True)
    before = measure(model)
    if raw:
        expected = apply_rig_to_glb(str(baseline), raw, dry_run=True)
        actual = apply_rig_to_glb(str(model), raw, str(side), log=log, report=report)
        if expected != (actual and {k: actual[k] for k in ("nodes", "materials")}):
            raise ValueError("Rig bindings changed after processing")
        if expected and actual is None:
            raise ValueError("Rig could not be written")
        if actual and load(side) != actual:
            raise ValueError("Sidecar mismatch")
        if actual:
            scene = read_glb(str(model))[0]
            for kind in ("nodes", "materials"):
                for key, spec in actual[kind].items():
                    extras = scene[kind][spec["binding"]["index"]]["extras"]
                    if (
                        extras["game"].get("target") != key
                        or any(
                            extras["game"].get(k) != spec[k] for k in ("motion", "light", "label") if k in spec
                        )
                        or not set(spec["tags"]) <= set(extras.get("tags", []))
                    ):
                        raise ValueError("Mismatched embedded controls")
    final = measure(model)
    if any(final[k] != before[k] for k in before if k not in ("bytes", "sha256", "extras_bytes")):
        raise ValueError("Rig injection changed geometry")
    if final["bytes"] > before["bytes"] + max(0, final["extras_bytes"] - before["extras_bytes"]) + 1024:
        raise ValueError("Unexplained rig overhead")
    selected = measure(baseline)
    return dict(
        selected=selected,
        post=before,
        final=final,
        growth={k: round(final[k] / selected[k], 5) for k in ("bytes", "triangles", "meshes") if selected[k]},
        rig=report,
    )


def restore_groups(text):
    """Recognize only the legacy DSL's exact inst(..., group="('path', (x, y, z))") form."""
    number = r"[-+0-9.eE]+"
    pattern = re.compile(
        r"""^(\w+ = inst\(.*?, group=)"\('([\w ./-]+)', \((%s), (%s), (%s)\)\)"\)$""" % (number, number, number),
        re.M,
    )
    pivots = {}

    def fix(m):
        prefix, path, *values = m.groups()
        point = tuple(map(float, values))
        if not all(map(math.isfinite, point)) or pivots.setdefault(path, point) != point:
            raise ValueError(f"Invalid or inconsistent legacy frame for {path}")
        return f'{prefix}"{path}")\ngroup("{path}", [], pivot={point})'

    return pattern.sub(fix, text), pivots


def verify_regroup(original, corrected):
    """Regrouping may change local transforms but must preserve every placed instance."""
    import numpy as np

    from .connectivity import _node_matrix, _transform
    from .delivery import geometry

    def placed(path):
        g, ch = read_glb(str(path))
        paths, _ = scene_index(g)
        parents = {c: i for i, n in enumerate(g["nodes"]) for c in n.get("children", [])}
        parts = {}
        for i in paths:
            node = g["nodes"][i]
            if "mesh" not in node:
                continue
            world = _node_matrix(node)
            while i in parents:
                i = parents[i]
                world = _node_matrix(g["nodes"][i]) @ world
            for j, p in enumerate(g["meshes"][node["mesh"]]["primitives"]):
                v, t = geometry(g, ch[0][1], p)
                key = (node.get("name"), j, p.get("material"))
                parts.setdefault(key, []).append((_transform(v, world), t))
        return parts

    a, b = placed(original), placed(corrected)
    if a.keys() != b.keys():
        raise ValueError("Regrouping changed mesh identity")
    for key, items in a.items():
        for v, t in items:
            for j, (other, indices) in enumerate(b[key]):
                if (
                    np.array_equal(indices, t)
                    and v.shape == other.shape
                    and np.allclose(v, other, rtol=1e-6, atol=2e-5)
                ):
                    b[key].pop(j)
                    break
            else:
                raise ValueError("Regrouping changed placed geometry")
        if b[key]:
            raise ValueError("Regrouping created additional geometry")


def recover(src, dst, runner, settings=None):
    it = load(src / "metrics.json")["final_iteration"]
    folder = src / "iterations"
    script = folder / f"v{it}.sculta"
    if not script.is_file() or digest(script) != digest(src / "model.sculta"):
        raise ValueError("Selected source missing or mismatched")
    ev = load(folder / f"v{it}_eval.json")
    if not ev.get("compiled"):
        raise ValueError("Selected revision is not confirmed compiled")
    job = load(src / "metrics.json")
    record = next((v for v in job.get("iterations", []) if v.get("iteration") == it), {})
    if record.get("source_sha256") and digest(script) != record["source_sha256"]:
        raise ValueError("Selected source failed recorded digest check")
    dst.mkdir(parents=True, exist_ok=False)
    corrected, pivots = restore_groups(script.read_text())
    (dst / "model.sculta").write_text(corrected)
    base, model = dst / "model_raw.glb", dst / "model.glb"
    ok, err, info = runner.compile_script(str(dst / "model.sculta"), str(base))
    if not ok:
        raise ValueError(err)
    if pivots:
        with tempfile.TemporaryDirectory() as temp:
            pristine = str(Path(temp) / "original.glb")
            success, error, _ = runner.compile_script(str(script), pristine)
            if not success:
                raise ValueError(error)
            verify_regroup(pristine, base)
    raw, report = intent(
        folder, it, ev.get("repairs", 0), base, bool(record.get("refined") or job.get("refinements"))
    )
    recorded = record.get("rig", {}).get("response_sha256")
    if recorded and report.get("response_sha256") != recorded:
        raise ValueError("Selected rig failed recorded digest check")
    report["historical_digest_verified"] = bool(recorded and record.get("source_sha256"))
    opts = options({"studio_render": False, **(settings or {})})
    if opts["studio_render"]:
        from .postprocess import run_blender_post

        post = run_blender_post(str(base), str(model), str(dst / "preview_sheet.png"), post_options=opts)
        if not post["ok"]:
            raise ValueError(post["error"])
    else:
        post = prepare(str(base), str(model), opts)
    stages = deliver(raw, report, base, model)
    repair = (info or {}).get("repair")
    stages["compiled_with"] = (info or {}).get("compiled_with", "strict")
    stages.update(direct=(repair or {}).get("direct", stages["selected"]), repair=repair)
    metrics = dict(
        final_iteration=it,
        source_sha256=digest(script),
        compiled_sha256=digest(dst / "model.sculta"),
        restored_groups=pivots,
        sculta=sculta_version(runner.binary),
        delivery=stages,
        postprocess_stats=post,
        post_options=opts,
        preview="cycles" if post.get("rendered") else "not generated",
    )
    (dst / "metrics.json").write_text(json.dumps(metrics, indent=2))
    return metrics


def main(args):
    p = argparse.ArgumentParser(prog="sculta-gen recover")
    p.add_argument("source", type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--sculta-bin")
    add_options(p)
    p.set_defaults(studio_render=False)
    a = p.parse_args(args)
    recover(a.source, a.out, ScultaRunner(a.sculta_bin), cli_options(a))
    return 0


def add_options(parser):
    for key, default in options().items():
        parser.add_argument("--" + key.replace("_", "-"), action=argparse.BooleanOptionalAction, default=default)


def cli_options(args):
    return {key: getattr(args, key) for key in options()}
