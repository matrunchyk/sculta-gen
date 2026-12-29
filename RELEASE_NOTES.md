# Release Notes

## v0.23.0 (2026-12-29)

### Features

- report delivery counts and remap bevel surfaces (#11) (deba92d)

## v0.22.0 (2026-12-28)

### Features

- classify rig intent, travel contact and beacon groups (#10) (ec7fde2)

## v0.21.0 (2026-12-28)

### Features

- upgrade bundled sculta to v0.6.0 (#9) (01e3f57)

## v0.20.0 (2026-12-27)

### Features

- refine visible detail by triangle cost and validate vehicle steering and rig controls (ddff63a)

## v0.19.0 (2026-12-27)

### Features

- preserve GLB scenes, recover rig bindings and fix dashboard playback (9543d42)

## v0.18.0 (2026-12-27)

### Features

- add optional Blender studio render toggle (#2) (e3a012a)

## v0.17.0 (2026-12-27)

### Features

- make refine incremental and configurable build budgets (#1) (776b528)

### Other

- add 3D Inspector demo GIF and showcase recent dashboard features (ac0fbea)

## v0.16.0 (2026-12-26)

### Features

- add DevTools-style 3D Inspector tab with part targeting for Refine (2153961)

## v0.15.0 (2026-12-26)

### Features

- add job cancellation API, worker/Blender abort, and dashboard Cancel button (6ea0a15)

### Other

- set OPENAI_API_KEY in paused-job cancel test (0684a84)

## v0.14.1 (2026-12-26)

### Fixes

- **dashboard:** polish Refine model panel styling and feedback (bc7b459)

## v0.14.0 (2026-12-26)

### Features

- add job refine iterations with user comments (a9a58bc)

## v0.13.0 (2026-12-26)

### Features

- schedule worker jobs by live remote capacity and rename --api-workers (a39f097)

### Other

- use api_workers in existing server tests (8a205da)

## v0.12.5 (2026-12-26)

### Fixes

- keep waiting for a free slot while healthy workers are busy (7bf44a7)

## v0.12.4 (2026-12-25)

### Fixes

- checkpoint completed iterations and resume without repeating LLM calls (654935c)

## v0.12.3 (2026-12-25)

### Fixes

- wait for worker reconnect and pause jobs instead of failing the queue (c439782)

## v0.12.2 (2026-12-25)

### Fixes

- show dashboard Settings only to admin tokens (025ec67)

## v0.12.1 (2026-12-25)

### Fixes

- harden root path, OpenAPI docs, and unauthenticated /health when auth is enabled (6fdf658)

## v0.12.0 (2026-12-25)

### Features

- add scoped, revocable API and worker tokens with dashboard Tokens panel (78e6d48)

### Other

- set OPENAI_API_KEY in scoped token submit test for CI (8422cb4)

## v0.11.4 (2026-12-25)

### Fixes

- align WorkerProvider.generate signature with pipeline and BaseProvider (6657d50)

## v0.11.3 (2026-12-25)

### Fixes

- serve uploaded input image preview for paused and queued jobs (bdc648c)

### Other

- set OPENAI_API_KEY in input preview tests for CI (71b2282)

## v0.11.2 (2026-12-25)

### Fixes

- place authOverlay modal before inline script in dashboard.html (75410f1)

### Other

- migrate docs site from MkDocs to Fumadocs [skip release] (2a1dcf2)
- add MkDocs Material docs site, Q&A recipes, llms.txt, and slim README [skip release] (d18dbfc)

## v0.11.1 (2026-12-25)

### Fixes

- remove legacy SCULTA_* env var fallbacks in favor of SCULTA_GEN_* (1dc8fca)

## v0.11.0 (2026-12-25)

### Features

- add sculta-gen connect reverse-bridge workers, server auth token, and OSS docs polish (e92ad91)

## v0.10.1 (2026-12-25)

### Fixes

- standardize sculta-gen environment variables to SCULTA_GEN_* prefix with SCULTA_* fallback (aff2d41)

## v0.10.0 (2026-12-25)

### Features

- add CLI subscription bridge, native cli provider, and persistent paused job pool (6da700a)

## v0.9.3 (2026-12-25)

### Fixes

- **ci:** pass -R repository flag to gh release in merge job (ffffe98)

## v0.9.2 (2026-12-25)

### Fixes

- use jq for multi-arch manifest check and keep Cycles OIDN fallback reliable (eb25b62)

## v0.9.1 (2026-12-25)

### Fixes

- **docker:** install python3-numpy for Debian arm64 Blender glTF addon (9ed7260)

## v0.9.0 (2026-12-25)

### Features

- optimize connectivity, trim repair prompts, and publish multi-arch arm64 Docker images (fa9d0da)

## v0.8.0 (2026-12-25)

### Features

- upgrade to Sculta v0.5.1 with map_surface, plane extrude2d, per-corner fillet2d, and visual lint profile (d08b12f)

### Fixes

- write job DONE log line before publishing terminal status [skip release] (7605c16)

### Other

- add interactive excavator dashboard demo GIF [skip release] (0c4d7b0)

## v0.7.0 (2026-12-25)

### Features

- add sculta lint feedback, CAD exports, expanded DSL and studio floor (c74d183)

### Other

- polish README, hero artwork, RELEASE_NOTES and conventional-commit release workflow [skip release] (dfeb8b5)

## v0.6.0 (2026-12-25)

### Features

- Headless **Blender 4.2 LTS** post-processing, enabled by default: per-node geometry cleanup, adaptive angle-limited bevels, smooth shading by angle (37°) with weighted normals, and PBR polish (glass transmission with IOR 1.48, `paint_*` clearcoat, metals, rubber, emissive). Meshes are never joined, so the node hierarchy, pivots and `rig.json` are preserved.
- Cycles CPU + OpenImageDenoise 2×2 studio render sheet for the refinement iterations.
- Per-job opt-out: `--no-postprocess` (CLI), `postprocess=false` (`POST /jobs`), and a checkbox in the dashboard **+ New Job** and **Settings**. The raw sculta GLB is kept as `model_raw.glb`.
- Blender concurrency controls: `SCULTA_BLENDER_CONCURRENCY` (default `1`) serializes Blender passes across parallel jobs, and optional `SCULTA_BLENDER_THREADS` fixes the Cycles thread count.
- Dashboard 3D viewer uses Three.js `RoomEnvironment` for realistic reflections on metal, clearcoat and glass, and shows a **Blender post-process** / **Raw sculta** badge.

### Other

- Graceful fallback to the raw sculta GLB and sculta renders when Blender is unavailable or a pass fails.
- `GET /health` reports `blender_available`, `blender_version`, `blender_concurrency` and `blender_threads`.

## v0.5.0 (2026-12-25)

### Features

- Parametric Python builder (default): the model writes `build.py` using the `sculta_dsl` helper library, which generates `model.sculta`. It runs in a sandboxed subprocess (`python -I`, environment without API keys, timeout, 4 MB output cap) with automatic repair feedback.
- Raw `.sculta` fallback, plus `--builder-mode sculta`, `--raw-sculta` and API `builder_mode=sculta`.
- Floating-part connectivity detector (`connectivity.py`): world-space connected components of the compiled GLB; the floating-part report with Sculta Z-up coordinates is fed into the next iteration.
- `GET /jobs/{id}/build.py`, a connectivity badge on the job page, and a `build.py` download.

## v0.4.0 (2026-12-25)

### Features

- Game-ready rigging: `rig.py` writes `extras.game` / `extras.tags` into the GLB and `rig.json` (glTF / Three.js Y-up) for movable parts, lights and `paint_*` materials.
- Three.js studio viewer in the dashboard **3D Preview** tab with Rig Controls (motion, spin, lights, paint).
- Live dashboard updates over `WS /ws` instead of polling.
- Cost estimation: `cost_usd` and `cost_breakdown` in `metrics.json`, shown in the dashboard; prices overridable with `SCULTA_PRICING_JSON`.

## v0.3.0 (2026-12-25)

### Features

- Dashboard became a 3-page app: Jobs (`/dashboard`), job detail (`/dashboard/jobs/{job_id}`) and Settings (`/dashboard/settings`).
- **+ New Job** modal with drag-and-drop and paste, and an Iterations tab with per-iteration renders.
- `GET /jobs/{job_id}/iterations` and `GET /jobs/{job_id}/iterations/{filename}`.

## v0.2.0 (2026-12-25)

### Features

- Optional web dashboard at `/dashboard` (`--dashboard` or `SCULTA_DASHBOARD=1`).
- Per-job `job.log` with streaming heartbeats, exposed at `GET /jobs/{job_id}/log` and mirrored to stdout.
- `input_normalized.png` available through the files endpoint.

## v0.1.0 (2026-12-24)

### Features

- Initial release: image-to-3D generation (`model.glb` + `.sculta`) from a single view or a multi-view collage with OpenAI, Anthropic or Gemini and the sculta 0.5.0 engine.
- Multi-iteration refinement with 4-view render sheets and automatic compile-error repair.
- CLI and FastAPI HTTP service (`--serve`) with `/health`, `POST /jobs`, `GET /jobs` and job files; CPU-only Docker image.
