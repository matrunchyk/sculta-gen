---
name: sculta-gen
description: Generate game-ready Three.js 3D models (.glb + rig.json) from a reference image using the sculta-gen Docker container, CLI, HTTP API, local subscription bridge, or distributed pull workers.
---

# `sculta-gen` Skill

Turn a single reference image (3D view or multi-view collage) into a parametric, Blender-polished, Three.js game-ready `.glb` model with `rig.json`.

## Quick Start (Docker HTTP API + Dashboard)
```bash
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  -e SCULTA_GEN_API_WORKERS=2 \
  -e SCULTA_GEN_BLENDER_CONCURRENCY=1 \
  matrunchyk/sculta-gen:latest --serve --dashboard
```
- Health: `GET http://localhost:8000/health` (public; with `SCULTA_GEN_AUTH_TOKEN` set, unauthenticated requests get only `{"status": "ok"}`, send a token for the full payload; reports `version`, `auth_required`, `workers_online`, `workers_healthy`, `worker_backends`, `providers_configured`, `blender_available`, `queue_paused`, `queue_counts`).
- Dashboard: `http://localhost:8000/dashboard`.

## Optional Server Auth (`SCULTA_GEN_AUTH_TOKEN`)
Start with `-e SCULTA_GEN_AUTH_TOKEN="<secret>"` (or `--auth-token <secret>`). When set, attach one of:
- Header: `Authorization: Bearer <secret>` (preferred)
- Header: `X-API-Key: <secret>`
- Query param (WebSockets / file downloads): `?token=<secret>`

Protected routes: `/jobs*`, `/queue*`, `/workers*`, `/ws`, `/ws/worker`. Public routes: `/health`, `/dashboard*` HTML.

## Submit a Job via HTTP API
```bash
curl -s -X POST http://localhost:8000/jobs \
  -H "Authorization: Bearer $SCULTA_GEN_AUTH_TOKEN" \
  -F "image=@reference.png" \
  -F "provider=openai" \
  -F "model=gpt-6.2-sol" \
  -F "iters=3" \
  -F "postprocess=true" \
  -F "paused=false" \
  -F "prompt=Optional extra guidance"
```
Valid `provider` values: `openai`, `anthropic`, `gemini`, `openai-compat`, `cli`, `worker`.
Key optional fields: `iters` (1–10, default 3), `paused` (`true`/`false`), `postprocess` (`true`/`false`), `builder_mode` (`python`/`sculta`), `input_mode` (`auto`/`single`/`multiview`), `effort`, `max_repairs`, `max_image_size`, `lint_profile` (`general`|`mechanical`|`print`|`visual`), `base_url`.

## Watch Progress & Download Outputs
- Live WebSocket: `ws://localhost:8000/ws?job_id=<id>` (add `&token=<secret>` when auth is enabled). Events: `hello`, `job_update`, `job_log`, `queue_update`, `workers_update`.
- Job status: `GET /jobs/<id>`
- Log tail: `GET /jobs/<id>/log`
- Artifacts:
  - `GET /jobs/<id>/files/model.glb` — final Three.js-ready `.glb` (`extras.game`, `extras.tags`, `extras.sculta`)
  - `GET /jobs/<id>/files/rig.json` — glTF Y-up motion axes/pivots, emissive lights, recolorable `paint_*` materials
  - `GET /jobs/<id>/files/model_raw.glb` — pre-Blender raw `sculta` `.glb`
  - `GET /jobs/<id>/files/build.py` (or `GET /jobs/<id>/build.py`) — parametric Python source
  - `GET /jobs/<id>/files/model.sculta` — compiled `.sculta` script
  - `GET /jobs/<id>/files/preview_sheet.png` — 2×2 studio render sheet
  - `GET /jobs/<id>/files/metrics.json` — usage, cost breakdown, connectivity, lint, Blender timing
  - `GET /jobs/<id>/files/lint.json` — `sculta lint --scene --json` report
  - `GET /jobs/<id>/export/<fmt>` — `stl`, `step`, `3mf`, `usdz`, `obj`
  - `GET /jobs/<id>/blueprint.svg` — 3-view SVG blueprint with callouts
  - `GET /jobs/<id>/iterations` & `GET /jobs/<id>/iterations/<filename>`

## Zero-API Subscription Mode (Local Bridge or Native CLI)
```bash
# Host where codex / claude / agent is signed in:
SCULTA_GEN_BRIDGE_TOKEN=secret sculta-gen bridge --host 127.0.0.1 --port 8765 --default-backend codex
```
Pass `-e SCULTA_GEN_OPENAI_BASE_URL=http://host.docker.internal:8765/v1 -e SCULTA_GEN_BRIDGE_TOKEN=secret` to Docker and submit jobs with `provider=openai-compat`, `model=codex` (or `codex/<model>`, `claude`, `agent`). For native runs without Docker, use `--provider cli --model codex`.

## Distributed Pull Workers (`sculta-gen connect`)
Let remote machines contribute CLI subscriptions over an outbound WebSocket (no Docker, Blender, or `sculta` needed on the worker):
```bash
# Host exposes server with auth token via ngrok:
ngrok http 8000

# Remote worker joins:
sculta-gen connect --server https://<ngrok-url> --token "$SCULTA_GEN_AUTH_TOKEN" --backend codex --name friend-mac
```
- Supports `--backends codex,claude`, `--backend auto`, `--model <default>`, `--concurrency N`.
- Inspect workers: `GET /workers`.
- Submit jobs with `provider=worker`, `model=auto` (or `codex`, `claude`, `agent`, `codex/<model>`). Uploading with `paused=true` works even when zero workers are connected yet.
- Per-worker 429 cooldown fails over automatically to another healthy matching worker; the global queue auto-pauses only when no healthy matching worker remains.

## Persistent Job Pool & Queue Control
- Upload paused: `POST /jobs` with `-F "paused=true"` (survives restarts via non-secret `request.json`).
- Queue: `GET /queue`, `POST /queue/pause`, `POST /queue/resume`.
- Jobs: `POST /jobs/<id>/pause`, `POST /jobs/<id>/resume`, `POST /jobs/resume-all`, `POST /jobs/pause-all`.
- Env prefix: use `SCULTA_GEN_*` only.

## One-Shot CLI Mode
```bash
docker run --rm -v "$PWD:/work" -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:latest /work/ref.png --out /work/out \
  --provider openai --model gpt-6.2-sol --export stl,step,svg
```
