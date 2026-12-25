<div align="center">

<img src="docs/hero.png" alt="sculta-gen: a parametric CAD wireframe of an excavator transitioning into a polished PBR render" width="100%">

# sculta-gen

**Image-to-3D GLB generator: parametric Python CAD, headless Blender PBR post-processing, and Three.js game-ready rigging.**

[![Docker Hub](https://img.shields.io/docker/v/matrunchyk/sculta-gen?label=Docker%20Hub&logo=docker&sort=semver)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![CI](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/matrunchyk/sculta-gen)](https://github.com/matrunchyk/sculta-gen/releases)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Three.js / glTF 2.0](https://img.shields.io/badge/Three.js-glTF%202.0-000000?logo=threedotjs&logoColor=white)](https://threejs.org/)

</div>

`sculta-gen` turns **one image** (a single 3D view or a multi-view collage of the same object) into a game-ready `model.glb` plus a `rig.json`, using a vision LLM (**OpenAI**, **Anthropic Claude**, or **Google Gemini**) and the [sculta](https://github.com/wrong-nebula/sculta) 0.5.1 engine. It runs as a CLI or as an HTTP service with a live web dashboard, and everything is CPU-only: no GPU is required.

## What it does

- **Parametric Python CAD builder.** The model writes a concise `build.py` on top of the `sculta_dsl` helper library (`box`, `cyl`, `rivets`, `line_array`, `ring_array`, `track_loop`, `mirror_x`, `group`, `pivot`, ...), which generates the `.sculta` script. It runs in a sandboxed subprocess (`python -I`, stripped environment without API keys, 15 s timeout, 4 MB output cap); build and compile errors go back to the model for up to `--max-repairs` fixes (default 3).
- **Floating-part connectivity check.** After every iteration the compiled GLB is analysed in world space (including nested groups, pivots and instances). Disconnected parts are reported with their nearest part, gap and Sculta Z-up coordinates, and fed into the next refinement iteration.
- **Sculta lint.** Every compiled iteration also runs `sculta lint --scene --json --profile visual` (the prop/asset preset of sculta 0.5.1, which keeps the contact graph but allows small seated hardware overlaps; override with `--lint-profile general|mechanical|print|visual`, the `lint_profile` form field of `POST /jobs`, or `SCULTA_GEN_LINT_PROFILE`), which reports part intersections, self-intersections, thin walls, floating shells and grazing contacts. Results are saved as `iterations/vN_lint.json` and `lint.json`; actionable findings are fed into the next refinement prompt, and the dashboard shows a `Lint: OK` / `Lint: N intersections` badge next to the connectivity badge.
- **Expanded sculta 0.5.1 language coverage.** The cheat sheet and `sculta_dsl` cover the sculta 0.5.1 additions `map_surface` (wrap/project details such as ribs, knurling and `text3d` onto curved surfaces), `extrude2d(..., plane="xy"|"xz"|"yz")`, per-corner `fillet2d([(x, y, r), ...])` including open polylines, plus smooth booleans (`smooth_add`, `smooth_cut`, `smooth_intersect`), `deform` / `solidify`, `gear`, `thread`, `capsule`, `nurbs`, `facets`, 2D booleans, face ops, `ior=` / `double_sided=`, bevel selectors, stdlib macros, mesh ops (`repair`, `decimate`, `unwrap`, `vcolor`, `tangents`) and motion contracts (`swing_clear`, `slide_clear`, `clearance`, `grounded`).
- **CAD and 3D-print exports.** STL, STEP, 3MF, USDZ and OBJ plus a 3-view SVG blueprint with callouts, generated on demand from `model.sculta` (HTTP API, CLI `--export`, dashboard download chips).
- **Mesh repair fallback.** When strict compilation fails on a geometry invariant, the relaxed `--no-strict` GLB is passed through `sculta convert --repair` when that keeps the node names and does not worsen the mesh.
- **Headless Blender 4.2 LTS post-processing.** Per object, without joining meshes: cleanup, adaptive bevels, smooth shading by angle (37°) with weighted normals, and PBR polish for glass, `paint_*` clearcoat, metals, rubber and emissive parts. Cycles CPU + OpenImageDenoise renders the 2×2 studio sheet that the VLM compares against the input on iterations 2..N.
- **Three.js game-ready output.** `model.glb` keeps its node hierarchy and pivots and carries `extras.game` / `extras.tags`; `rig.json` describes movable parts, lights and paintable materials.
- **CLI, HTTP API and live dashboard.** FastAPI service with a background job pool, WebSocket live updates, and an optional 3-page dashboard (Jobs, Job detail with a Three.js studio viewer and Rig Controls, Settings).

## Pipeline

```mermaid
flowchart LR
    A[Reference image] --> B[VLM<br/>OpenAI / Anthropic / Gemini]
    B --> C[build.py<br/>sandboxed Python]
    C --> D[sculta eval<br/>raw.glb]
    D --> E[Connectivity check<br/>floating parts]
    D --> L[sculta lint<br/>intersections / thin walls]
    D --> F[Blender 4.2 LTS<br/>bevel / normals / PBR / Cycles sheet]
    E -. floating-part report .-> B
    L -. lint findings .-> B
    F -. studio sheet .-> B
    F --> G[Three.js rig<br/>extras.game + rig.json]
    G --> H[model.glb + rig.json]
```

## Quick start

Pull the multi-arch image (`linux/amd64` and `linux/arm64` — native on Apple Silicon Macs, no Rosetta emulation needed) or build it locally with `docker build -t sculta-gen:latest .`. API keys are passed only at runtime as environment variables and are never baked into the image.

**HTTP service with the dashboard**

```bash
mkdir -p data
docker run -d --name sculta-gen -p 8000:8000 -v "$PWD/data:/data" \
  -e OPENAI_API_KEY -e ANTHROPIC_API_KEY -e GEMINI_API_KEY \
  matrunchyk/sculta-gen:latest --serve --host 0.0.0.0 --port 8000 --jobs-dir /data/jobs --dashboard
# open http://localhost:8000/dashboard
```

With Docker Compose: `SCULTA_GEN_DASHBOARD=1 docker compose up -d`.

**One-shot CLI**

```bash
docker run --rm -e OPENAI_API_KEY -v "$PWD/data:/data" matrunchyk/sculta-gen:latest \
  /data/input.png --provider openai --model gpt-6-luna --iters 3 --out /data/out

docker run --rm -e ANTHROPIC_API_KEY -v "$PWD/data:/data" matrunchyk/sculta-gen:latest \
  /data/collage.jpg --provider anthropic --model claude-opus-5-6 --effort high --input-mode multiview --out /data/out_claude

docker run --rm -e GEMINI_API_KEY -v "$PWD/data:/data" matrunchyk/sculta-gen:latest \
  /data/input.webp --provider gemini --model gemini-4-neon --prompt "toy fire truck, red" --out /data/out_gemini
```

**HTTP API**

```bash
curl -s http://localhost:8000/health

curl -s -X POST http://localhost:8000/jobs \
  -F image=@input.png -F provider=openai -F model=gpt-6-luna -F iters=3

curl -s http://localhost:8000/jobs/<job_id>
curl -s -o model.glb http://localhost:8000/jobs/<job_id>/files/model.glb
```

### Output files

| File | Content |
|---|---|
| `model.glb` | Final model (Blender post-processed when post-processing was applied), with rig extras |
| `model_raw.glb` | Raw sculta GLB before Blender post-processing (only when post-processing was applied) |
| `rig.json` | Game-ready rig metadata in glTF / Three.js Y-up (only when at least one node or material matched) |
| `model.sculta` | Final Sculta-Pipe script |
| `build.py` | Final parametric Python builder (only when the final iteration was authored in Python) |
| `preview_sheet.png` | 4-view render of the final model |
| `metrics.json` | Provider, model, iterations, repairs, token usage, estimated USD cost, wall time, GLB stats, connectivity and post-process stats |
| `input_normalized.png` | Normalized input sent to the model |
| `lint.json` | `sculta lint --scene --json` report of the final model (findings, contacts with `min_distance`, counts, summary) |
| `iterations/` | Per-iteration scripts, GLBs, renders, eval JSON, lint JSON (`vN_lint.json`, `vN/lint.json`) and repair attempts |
| `model.stl`, `model.step`, `model.3mf`, `model.usdz`, `model.obj`, `blueprint.svg` | Extra exports written by CLI `--export` (the API generates and caches them on demand) |

## Dashboard and renders

<p align="center">
  <img src="docs/dashboard-demo.gif" alt="Dashboard 3D preview: orbiting the excavator, opening the cab door, toggling the headlights, and moving the boom, arm and bucket" width="100%">
</p>
<p align="center"><sub>Interactive dashboard preview: orbit, cab door, headlights, boom, arm and bucket</sub></p>

<table>
  <tr>
    <td width="60%"><img src="docs/dashboard-3d.png" alt="Dashboard job page: Three.js 3D preview with Rig Controls"></td>
    <td width="40%"><img src="docs/cycles-render.png" alt="Blender Cycles CPU 2x2 studio render sheet"></td>
  </tr>
  <tr>
    <td align="center"><sub>Job page: Three.js studio viewer (RoomEnvironment) with Rig Controls</sub></td>
    <td align="center"><sub>Blender Cycles CPU studio sheet used for refinement iterations</sub></td>
  </tr>
</table>

The dashboard is off by default; enable it with `--dashboard` or `SCULTA_GEN_DASHBOARD=1`.

- **Jobs** (`/dashboard`): job cards with thumbnails, status, provider/model, iteration, cost and connectivity badge; **+ New Job** modal with drag-and-drop or paste.
- **Job detail** (`/dashboard/jobs/{job_id}`): **Input vs Render**, **3D Preview** (orbit, grid, wireframe, auto-rotate, Rig Controls for motion, spin, lights and paint) and **Iterations** tabs, downloads, metrics, cost breakdown and a live log panel.
- **Settings** (`/dashboard/settings`): browser-saved defaults and read-only server info from `/health` (never the keys).
- **Live updates:** one WebSocket to `/ws` pushes job and log events; the UI reconnects automatically.

## Three.js game-ready rigging (`rig.json`)

Rigging is always on. The model is asked to put movable parts (doors, hood, wheels, turret, boom, ...) into `group` hierarchies with `pivot`s at the hinge or axle, to use dedicated `paint_*` materials for recolorable surfaces and dedicated emissive materials for lights, and optionally to emit a `rig` JSON block. `rig.py` then validates the names against the GLB, converts Sculta Z-up axes to glTF Y-up, and writes:

- `extras.game` and `extras.tags` on the matching glTF nodes and materials (existing `extras.sculta` is kept), and `asset.extras.sculta_rig_version = 1`;
- `rig.json` (`"space": "gltf_y_up"`) listing interactive nodes (hinges, slides, spin) and materials (`paint_*` colors, emissive lights and beacons).

Blender post-processing keeps every object name, parent/child hierarchy and pivot, so the rig works the same with or without it. A missing or malformed rig block never fails the job.

## Configuration and concurrency

| Variable | Default | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | — | OpenAI API key |
| `ANTHROPIC_API_KEY` | — | Anthropic API key |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | — | Google Gemini API key |
| `SCULTA_GEN_WORKERS` | `2` | Concurrent generation jobs in the server thread pool. The `sculta-gen` CLI entrypoint applies `--workers` (default `2`), which overrides this variable |
| `SCULTA_GEN_BLENDER_CONCURRENCY` | `1` | Max simultaneous Blender processes; other jobs wait for a slot (logged in `job.log`) |
| `SCULTA_GEN_BLENDER_THREADS` | auto (all cores) | Fixed Cycles render thread count per Blender process |
| `SCULTA_GEN_DASHBOARD` | off | `1` / `true` / `yes` enables the web UI (an explicit `--dashboard` wins) |
| `SCULTA_GEN_PRICING_JSON` | built-in table | Price overrides (JSON file path or inline JSON) for cost estimates |
| `SCULTA_GEN_JOBS_DIR` | `/data/jobs` | Job storage directory (also `--jobs-dir`) |
| `SCULTA_BIN` / `SCULTA_GEN_BLENDER_BIN` | `PATH` | Paths to the `sculta` and `blender` binaries |
| `SCULTA_GEN_BLENDER_TIMEOUT` | `120` | Blender pass timeout in seconds |

Other `sculta-gen` settings: `SCULTA_GEN_BRIDGE_TOKEN` (optional bearer token for `sculta-gen bridge`, also sent by the `openai-compat` provider), `SCULTA_GEN_OPENAI_BASE_URL` (OpenAI-compatible base URL for `openai-compat`, e.g. the local bridge; falls back to `OPENAI_BASE_URL`), `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT` (default `true`), and `SCULTA_GEN_CODEX_BIN` / `SCULTA_GEN_CLAUDE_BIN` / `SCULTA_GEN_AGENT_BIN` (explicit CLI backend binaries).

All `sculta-gen` settings use the `SCULTA_GEN_*` prefix. The legacy `SCULTA_*` names from earlier releases (`SCULTA_DASHBOARD`, `SCULTA_LINT_PROFILE`, `SCULTA_BLENDER_*`, `SCULTA_PRICING_JSON`, `SCULTA_OPENAI_BASE_URL`, `SCULTA_BRIDGE_TOKEN`, `SCULTA_AUTO_PAUSE_ON_RATE_LIMIT`, `SCULTA_CODEX_BIN`, `SCULTA_CLAUDE_BIN`, `SCULTA_AGENT_BIN`) remain supported as fallbacks and are used only when the canonical `SCULTA_GEN_*` variable is unset or empty. `SCULTA_BIN` (and the Docker build args `SCULTA_REPO` / `SCULTA_REF`) refer to the upstream `sculta` binary and keep their names.

`GET /health` reports `workers`, `dashboard`, `blender_available`, `blender_version`, `blender_concurrency` and `blender_threads`.

**Per-job options**

| Option | CLI | API (`POST /jobs`) | Effect |
|---|---|---|---|
| Post-processing | `--no-postprocess` | `postprocess=false` | Skip Blender; the raw sculta GLB and sculta renders are used (the raw sculta path). On by default |
| Builder mode | `--raw-sculta` or `--builder-mode sculta` | `builder_mode=sculta` | Ask the model for raw `.sculta` instead of `build.py`. Default `python` |
| Iterations | `--iters` | `iters` | Generation iterations, 1–10 (default 3) |
| Repairs | `--max-repairs` | `max_repairs` | Auto-repair attempts per iteration (default 3) |
| Input mode | `--input-mode auto\|single\|multiview` | `input_mode` | How to read the input image |
| Other | `--prompt`, `--effort`, `--max-tokens`, `--max-image-size`, `--build-timeout`, `--blender-bin` | `prompt`, `effort`, `max_tokens`, `max_image_size` | Text hint, reasoning effort, token cap, input long edge (default 1600), `build.py` timeout (default 15 s) |
| Extra exports | `--export stl,step,svg` or repeated `--export stl --export svg` | `GET /jobs/{job_id}/export/{fmt}`, `GET /jobs/{job_id}/blueprint.svg` | CLI writes `model.<fmt>` / `blueprint.svg` next to `model.glb`. Formats: `stl`, `step`, `3mf`, `usdz`, `obj`, `svg` |

If Blender is missing or a Blender pass fails, the job logs a warning and falls back to the raw sculta output; it never fails because of Blender.

## HTTP API reference

| Endpoint | Description |
|---|---|
| `GET /health` | Status, versions, configured providers (which have a key), dashboard, workers, Blender info |
| `POST /jobs` | Multipart: `image`, `provider`, `model`, optional `iters`, `prompt`, `input_mode`, `effort`, `max_tokens`, `max_repairs`, `max_image_size`, `builder_mode`, `postprocess`. Returns `202` + `job_id` |
| `GET /jobs` | Recent jobs |
| `GET /jobs/{job_id}` | Status, iteration/stage, error, metrics, download URLs, builder mode, connectivity, lint and post-process reports |
| `WS /ws` | Live `job_update` and `job_log` events; `/ws?job_id=<id>` limits events to one job |
| `GET /jobs/{job_id}/files/{filename}` | `model.glb`, `model_raw.glb`, `rig.json`, `build.py`, `model.sculta`, `preview_sheet.png`, `metrics.json`, `input_normalized.png`, `lint.json` |
| `GET /jobs/{job_id}/export/{fmt}` | Download the finished model as `stl`, `step`, `3mf`, `usdz` or `obj` (`Content-Disposition: attachment; filename="<job_id>.<fmt>"`). Generated from `model.sculta` on first request and cached. `400` for another format, `404` if the job or `model.sculta` is missing |
| `GET /jobs/{job_id}/blueprint.svg` | 3-view orthographic SVG blueprint with bore callouts (`sculta draw --scene --callouts`), generated on demand and cached |
| `GET /jobs/{job_id}/build.py` | Final `build.py` (`404` if the job did not use the Python builder) |
| `GET /jobs/{job_id}/log` | `job.log` as plain text (last 256 KiB) |
| `GET /jobs/{job_id}/iterations` | Per-iteration list with sheet/hero URLs, eval stats and repairs |
| `GET /jobs/{job_id}/iterations/{filename}` | `vN_sheet.png`, `vN_hero.png`, `vN_eval.json` |
| `GET /dashboard`, `/dashboard/jobs/{job_id}`, `/dashboard/settings` | Web UI, only when enabled |

Jobs live in `<jobs-dir>/<job_id>/`; `paused` and `queued` jobs (with `request.json`) survive restarts, while interrupted `running` jobs are marked `failed`. Every job log line is mirrored to stdout as `[job <id8>] ...`.


## CLI subscriptions & local host bridge (no API keys required)

If you prefer using your existing **Codex**, **Claude Code**, or **agent** CLI subscription instead of API credits:

### Option A: Local host bridge + Dockerized `sculta-gen` (recommended)

Run the OpenAI-compatible bridge on your host (where the CLI is logged in — no OAuth tokens or Keychain entries enter Docker):

```bash
sculta-gen bridge --host 0.0.0.0 --port 8765 --default-backend codex
# Optional bearer auth:
SCULTA_GEN_BRIDGE_TOKEN=secret sculta-gen bridge --host 0.0.0.0 --port 8765 --default-backend codex
```

Bridge endpoints: `GET /health`, `GET /v1/models`, `POST /v1/chat/completions` (SSE streaming and non-streaming; returns HTTP `429` with `Retry-After` on subscription rate limits).

Then connect Dockerized `sculta-gen` (on macOS Docker Desktop, `host.docker.internal` reaches the host):

```bash
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e SCULTA_GEN_OPENAI_BASE_URL=http://host.docker.internal:8765/v1 \
  -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
  matrunchyk/sculta-gen:latest --serve --dashboard
```

Submit jobs with `provider=openai-compat` and `model=codex` (or `codex/<model>`, `claude`, `claude/<model>`, `agent`, `agent/<model>`).

### Option B: Native `--provider cli` (no HTTP hop)

When running `sculta-gen` directly on a machine where `codex`, `claude`, or `agent` is on `PATH`:

```bash
sculta-gen input.png --provider cli --model codex --out out
```

## Persistent job pool & `paused` status

Upload a batch of images as `paused` jobs and let the worker pool drain them on demand:

- `POST /jobs` accepts optional `paused=true` and `base_url=http://...` (non-secret config is saved in `<job_dir>/request.json`; secrets and API keys are never persisted).
- Both `paused` and `queued` jobs survive server restarts (interrupted `running` jobs are marked `failed`).
- Pool & queue endpoints:
  - `GET /queue` — global pause state, reason, counts, and worker count
  - `POST /queue/pause` / `POST /queue/resume` — persist global queue pause in `<jobs_dir>/queue_state.json`
  - `POST /jobs/{job_id}/pause` / `POST /jobs/{job_id}/resume` — per-job `queued` ⇄ `paused`
  - `POST /jobs/resume-all` / `POST /jobs/pause-all` — bulk transitions (FIFO creation order)
- `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT` (default `true`): when a job hits HTTP `429` or subscription quota exhaustion, the global queue pauses automatically and that job returns to `paused` with a `status_note` so it can be resumed cleanly later.
- `/dashboard` adds multi-file upload, an **Add paused (to pool)** checkbox, a queue status/control bar, **Start** / **Pause** per-job buttons, and a `Paused` status filter.

## Development and agent docs

```bash
pip install '.[dev]'
pytest -q
```

Local install without Docker: `pip install .`, then `SCULTA_BIN=/path/to/sculta sculta-gen input.png --provider openai --model gpt-6-luna --out out`. Without Blender installed, post-processing is skipped automatically.

- [AGENTS.md](AGENTS.md): architecture, development, testing, release and security rules.
- [SKILL.md](SKILL.md): how agents call `sculta-gen` via Docker, CLI or HTTP API, and how to use `rig.json` in Three.js.
- [RELEASE_NOTES.md](RELEASE_NOTES.md): release history.
- CI runs `pytest` on every push and pull request to `main`.

### Releases

Releases are automated from [Conventional Commits](https://www.conventionalcommits.org/) pushed to `main`:

| Commits since the last `vX.Y.Z` tag | Bump |
|---|---|
| Any `type!:` or `BREAKING CHANGE:` | major |
| Any `feat` | minor |
| Any `fix`, `perf` or `refactor` | patch |
| Only `docs`, `chore`, `ci`, `test`, `style`, `build` or non-conventional commits | no release |

When a release is due, the workflow runs `pytest`, bumps `pyproject.toml` and `sculta_gen/__init__.py`, prepends categorized notes to `RELEASE_NOTES.md`, commits `chore(release): vX.Y.Z [skip release]`, tags `vX.Y.Z`, builds and pushes the multi-arch (`linux/amd64` + `linux/arm64`) `matrunchyk/sculta-gen:X.Y.Z` and `:latest` images to Docker Hub on native runners, and creates the GitHub Release.

To push to `main` without releasing, add `[skip release]`, `[no-release]` or `[norelease]` to the HEAD commit message (case-insensitive). A manual run of **Release & Docker Hub** can override the bump (`auto`, `patch`, `minor`, `major`), but the skip markers still apply.

## Notes

- `--effort` maps to OpenAI `reasoning_effort`, Anthropic `output_config.effort`, and Gemini `thinkingConfig.thinkingLevel` (or `thinkingBudget` if given as an integer).
- The service and dashboard have no authentication of their own. Expose them only on a trusted network or behind an authenticating proxy.

## License

`sculta-gen` itself is licensed under the MIT License (see [LICENSE](LICENSE)). The Docker image bundles external `sculta` and `Blender` binaries, which are licensed under GPL-3.0-or-later.
