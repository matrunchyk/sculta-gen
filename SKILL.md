---
name: sculta-gen
description: Generate game-ready Three.js 3D models (.glb + rig.json) from a reference image using the sculta-gen Docker container, CLI, or HTTP API.
---

# `sculta-gen` Skill

Use `sculta-gen` (`matrunchyk/sculta-gen:latest`) to turn a single reference image (3D view or multi-view collage) into a parametric, post-processed, Three.js game-ready `.glb` model with `rig.json`.

## Quick Start (Docker HTTP API + Dashboard)
```bash
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  -e SCULTA_GEN_WORKERS=2 \
  -e SCULTA_BLENDER_CONCURRENCY=1 \
  matrunchyk/sculta-gen:latest --serve --dashboard
```
- Health check: `GET http://localhost:8000/health` (reports `version`, `blender_available`, `blender_concurrency`, `workers`, configured providers).
- Dashboard UI: `http://localhost:8000/dashboard` (Jobs list + New Job modal, Job detail with Input vs Render / 3D Rig Studio / Iterations, Settings).

## Submit a Generation Job via HTTP API
```bash
curl -s -X POST http://localhost:8000/jobs \
  -F "image=@reference.png" \
  -F "provider=openai" \
  -F "model=gpt-5.4" \
  -F "iterations=3" \
  -F "postprocess=true" \
  -F "prompt=Optional extra guidance"
```
Key optional fields:
- `postprocess`: `"true"` (default, Blender bevel/normals/PBR + Cycles CPU 2×2 studio render) or `"false"` (fast raw `sculta` mode).
- `builder_mode`: `"python"` (default, parametric `build.py` -> `.sculta`) or `"sculta"` (raw `.sculta`).

## Poll Status or Stream Live Events
- WebSocket (preferred): `ws://localhost:8000/ws?job_id=<id>`
- REST status: `GET /jobs/<id>` (includes `status`, `connectivity`, `lint`, `postprocess_stats`, `cost_usd`, `has_build_py`).
- Live log: `GET /jobs/<id>/log`

## Download Outputs
- `GET /jobs/<id>/model.glb` — final Three.js-ready `.glb` (with `extras.game`, `extras.tags`, `extras.sculta`).
- `GET /jobs/<id>/rig.json` — motion axes/pivots, lights/beacons, and recolorable `paint_*` materials.
- `GET /jobs/<id>/model_raw.glb` — pre-Blender raw `sculta` `.glb` (when `postprocess=true`).
- `GET /jobs/<id>/build.py` — parametric Python source that generated `model.sculta`.
- `GET /jobs/<id>/preview_sheet.png` — 2×2 studio render sheet.
- `GET /jobs/<id>/metrics.json` — token usage, per-iteration USD cost, connectivity, lint, and Blender timing stats.
- `GET /jobs/<id>/files/lint.json` — `sculta lint --scene --profile visual` report of the final model (sculta 0.5.1; `lint_profile` form field on `POST /jobs` selects `general`, `mechanical`, `print` or `visual`).
- `GET /jobs/<id>/export/<fmt>` — `stl`, `step`, `3mf`, `usdz` or `obj` export generated from `model.sculta` on demand.
- `GET /jobs/<id>/blueprint.svg` — 3-view SVG blueprint with callouts.

## One-Shot CLI Mode
```bash
docker run --rm -v "$PWD:/work" -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:latest /work/ref.png --out /work/out --provider openai --model gpt-5.4
```
Pass `--no-postprocess` to skip Blender or `--raw-sculta` to skip Python builder mode. Add `--export stl,step,3mf,usdz,obj,svg` (comma-separated or repeated) to also write those formats into the output directory.
