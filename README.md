# sculta-gen

Generate a 3D model (\`model.glb\` + the \`.sculta\` script that builds it) from **one image** with an LLM and the
[sculta](https://github.com/wrong-nebula/sculta) 0.5.0 engine. The image can be a **single 3D view** or a
**multi-view collage** of the same object. Providers: **OpenAI**, **Anthropic (Claude)**, **Google Gemini**.
Runs as a CLI or as an HTTP service (\`--serve\`, FastAPI). CPU-only: sculta compiles and renders without a GPU.

## How it works

1. The input image is converted to RGB PNG and downscaled to a long edge of \`--max-image-size\` (default 1600, aspect ratio kept).
2. **Iteration 1:** the model gets the Sculta-Pipe cheat sheet, the \`sculta_dsl\` Python API, the image, and instructions that the image may be a single view or a collage. By default (0.5.0) it writes a blueprint and a parametric Python \`build.py\` that generates the \`.sculta\` script.
3. **Build + compile:** \`build.py\` runs in a sandbox and writes \`model.sculta\`; then \`sculta eval --scene\` builds the \`.glb\`. If \`build.py\` fails or the generated script does not compile, the traceback / compiler error and the numbered source go back to the model, up to \`--max-repairs\` times (default 3).
4. **Connectivity check:** after every successful build, the compiled GLB is checked for disconnected / floating parts.
5. **Iterations 2..N** (\`--iters\`, default 3): sculta renders a 4-view sheet (front-left 3/4, right side, rear-right 3/4, top 3/4). The model compares it with the input, sees the floating-part report, and writes an improved script.
6. The last iteration that compiled becomes \`model.glb\` / \`model.sculta\` / \`preview_sheet.png\`.

All LLM calls stream (SSE), so long reasoning responses don't hit idle timeouts.

## Build

\`\`\`bash
docker build -t sculta-gen:latest .
# pin another sculta revision: --build-arg SCULTA_REF=v0.5.0
\`\`\`

API keys are passed only at runtime through environment variables (\`OPENAI_API_KEY\`, \`ANTHROPIC_API_KEY\`, \`GEMINI_API_KEY\`, or \`GOOGLE_API_KEY\` for Gemini). They are never baked into the image.

## CLI (Docker)

\`\`\`bash
mkdir -p data
docker run --rm -e OPENAI_API_KEY -v "$PWD/data:/data" sculta-gen \
  /data/input.png --provider openai --model gpt-6-luna --iters 3 --out /data/out

docker run --rm -e ANTHROPIC_API_KEY -v "$PWD/data:/data" sculta-gen \
  /data/collage.jpg --provider anthropic --model claude-opus-5-6 --effort high --input-mode multiview --out /data/out_claude

docker run --rm -e GEMINI_API_KEY -v "$PWD/data:/data" sculta-gen \
  /data/input.webp --provider gemini --model gemini-4-neon --prompt "toy fire truck, red" --out /data/out_gemini
\`\`\`

Options: \`--iters\`, \`--max-repairs\`, \`--prompt\`, \`--input-mode auto|single|multiview\`, \`--effort\`, \`--max-tokens\`, \`--max-image-size\`, \`--sculta-bin\`, \`--builder-mode python|sculta\` (default \`python\`), \`--raw-sculta\` (same as \`--builder-mode sculta\`), \`--build-timeout\` (seconds for \`build.py\`, default 15), \`--no-postprocess\` (skip the Blender post-process, on by default), \`--blender-bin\`.

### Output (\`--out\` directory)

| File | Content |
|---|---|
| \`model.glb\` | final 3D model (Blender post-processed when post-processing was applied) |
| \`model_raw.glb\` | raw sculta GLB before Blender post-processing (only when post-processing was applied) |
| \`model.sculta\` | final Sculta-Pipe script |
| \`build.py\` | final parametric Python builder script (only when the final iteration was authored in Python) |
| \`preview_sheet.png\` | 4-view render of the final model |
| \`rig.json\` | game-ready rig metadata (interactive nodes and materials) in glTF / Three.js Y-up; written only when the model has matched rig entries |
| \`metrics.json\` | provider, model, iterations, repairs, token usage, estimated USD cost and per-call cost breakdown, wall time, GLB stats (bytes, faces, parts, instances, watertight) |
| \`input_normalized.png\` | normalized input sent to the model |
| \`iterations/\` | \`vN.sculta\`, \`vN.glb\`, \`vN_eval.json\`, \`vN_hero.png\`, \`vN_sheet.png\`, \`vN_response.txt\` (+ \`vN_repairK.*\`), plus \`iter_NN.sculta\` and, for Python iterations, \`iter_NN_build.py\` (repairs: \`vN_repairK_build.py\`, \`iter_NN_repairK_build.py\`) |

## HTTP service (\`--serve\`)

\`\`\`bash
docker compose up -d --build          # maps 8000, ./data:/data, passes the three API keys from the host env
# or:
docker run -d --name sculta-gen -p 8000:8000 -v "$PWD/data:/data" \
  -e OPENAI_API_KEY -e ANTHROPIC_API_KEY -e GEMINI_API_KEY \
  sculta-gen --serve --host 0.0.0.0 --port 8000 --jobs-dir /data/jobs
\`\`\`

| Endpoint | Description |
|---|---|
| \`GET /health\` | status, sculta binary/version, providers and which have a key configured, \`dashboard\` (whether the UI is enabled), \`workers\` |
| \`POST /jobs\` | multipart: \`image\` (file), \`provider\`, \`model\`, optional \`iters\`=3, \`prompt\`, \`input_mode\`=auto, \`effort\`, \`max_tokens\`=0, \`max_repairs\`=3, \`max_image_size\`=1600, \`builder_mode\`=\`python\`\|\`sculta\` (default \`python\`). Returns \`202\` + \`job_id\` |
| \`GET /jobs/{job_id}\` | \`status\` (queued/running/completed/failed), current \`iteration\`/\`stage\`, \`error\`, \`metrics\`, download URLs, \`has_build_py\`, \`builder_mode\` (requested), \`builder_used\` (how the final model was authored), \`connectivity\` (floating-part report of the final model) |
| \`GET /jobs/{job_id}/files/{filename}\` | \`model.glb\`, \`model.sculta\`, \`build.py\`, \`preview_sheet.png\`, \`metrics.json\`, \`input_normalized.png\`, \`rig.json\` when present (allowlist only) |
| \`GET /jobs/{job_id}/build.py\` | the final \`build.py\`; \`404\` if the job did not use the Python builder |
| \`GET /jobs\` | recent jobs |
| \`GET /jobs/{job_id}/files/input_normalized.png\` | normalized input image (also listed in the job's \`files\`) |
| \`GET /jobs/{job_id}/log\` | \`job.log\` as plain text (last 256 KiB at most; empty \`200\` if nothing is logged yet, \`404\` only if the job does not exist) |
| \`GET /jobs/{job_id}/iterations\` | sorted list of iterations from \`out/iterations/\`: \`iteration\`, \`sheet_url\`, \`hero_url\`, \`eval\` (parsed \`vN_eval.json\`), \`repairs\` |
| \`GET /jobs/{job_id}/iterations/{filename}\` | \`vN_sheet.png\`, \`vN_hero.png\`, \`vN_eval.json\` only (strict filename pattern) |
| \`GET /dashboard\`, \`/dashboard/jobs/{job_id}\`, \`/dashboard/settings\` | web UI pages (jobs list, job detail, settings), only when the server is started with \`--dashboard\` or \`SCULTA_DASHBOARD=1\`; otherwise \`404\` |

\`\`\`bash
curl -s http://localhost:8000/health

# OpenAI
curl -s -X POST http://localhost:8000/jobs -F image=@input.png -F provider=openai -F model=gpt-6-luna -F iters=3
# Anthropic
curl -s -X POST http://localhost:8000/jobs -F image=@collage.jpg -F provider=anthropic -F model=claude-opus-5-6 -F effort=high -F input_mode=multiview
# Gemini
curl -s -X POST http://localhost:8000/jobs -F image=@input.webp -F provider=gemini -F model=gemini-4-neon -F 'prompt=toy fire truck'

curl -s http://localhost:8000/jobs/<job_id>
curl -s -o model.glb http://localhost:8000/jobs/<job_id>/files/model.glb
curl -s -o preview_sheet.png http://localhost:8000/jobs/<job_id>/files/preview_sheet.png
\`\`\`

Each job is stored in \`<jobs-dir>/<job_id>/\` (\`input.*\`, \`job.json\`, \`job.log\`, \`out/\`). Jobs run in a background thread pool (\`--workers\`, default 2). Jobs interrupted by a restart are marked \`failed\`.

Logging: \`job.log\` is created as soon as a job is queued (\`QUEUED ...\` line), so \`tail -f <jobs-dir>/<job_id>/job.log\` works right away. Each job writes \`START\`, a line before and after every LLM call (elapsed time, output characters, token counts), a \`streaming... N chars (Ts)\` heartbeat about every 15 s while the model is generating, sculta eval/render start and result, every repair attempt, and \`DONE\` with the elapsed time. Every job log line is also mirrored to stdout as \`[job <id8>] ...\`, so \`docker logs -f sculta-gen\` shows job progress live next to the HTTP access logs.

### Web dashboard (\`--dashboard\`)

The optional web UI is **off by default**. Enable it with \`--dashboard\` or by setting \`SCULTA_DASHBOARD=1\` (\`true\`/\`yes\` also work; an explicit \`--dashboard\` wins over the env var):

\`\`\`bash
docker run -d --name sculta-gen -p 8000:8000 -v "$PWD/data:/data" \
  -e OPENAI_API_KEY -e ANTHROPIC_API_KEY -e GEMINI_API_KEY \
  sculta-gen --serve --host 0.0.0.0 --port 8000 --jobs-dir /data/jobs --dashboard
# or with docker compose:  SCULTA_DASHBOARD=1 docker compose up -d
\`\`\`

Since 0.3.0 the dashboard is a 3-page app (client-side routing, one \`dashboard.html\` served on all three routes):

| Page | Route | Content |
|---|---|---|
| Jobs | \`/dashboard\` | job cards with input/render thumbnails, status, provider/model, iteration/stage, elapsed time, faces and watertight badge; status and provider filters; **+ New Job** opens a modal (drag-and-drop, paste or pick an image, provider, model with presets, iterations, input mode, effort, max repairs, max image size, prompt) pre-filled from the saved Settings defaults, and after submit you land on the new job's page. Refreshes every 2.5 s while any job is queued or running, every 15 s otherwise |
| Job detail | \`/dashboard/jobs/{job_id}\` | breadcrumb back to Jobs, status, provider/model, elapsed time, copyable direct link; tabs **Input vs Render**, **3D Preview** and **Iterations** (\`v1 → v2 → v3\` selector with each iteration's sheet/hero render and \`vN_eval.json\` stats); download bar, metrics grid, and a live \`job.log\` panel with an auto-scroll toggle |
| Settings | \`/dashboard/settings\` | default generation settings saved in the browser (\`localStorage\`) and read-only server info from \`/health\` (versions, sculta binary, workers, jobs directory, which providers have a key — never the keys themselves) |

The top bar on every page shows the brand and version, the \`Jobs\` / \`Settings\` tabs, a live status pill with the sculta version, and provider badges. Since 0.4.0 the **3D Preview** tab is a Three.js studio viewer (loaded lazily from \`esm.sh\` only when the tab is opened; without internet access it falls back to the download link). It has studio lighting, a ground grid, automatic camera framing, and a floating toolbar with **Reset Camera**, **Grid**, **Wireframe**, **Auto-Rotate** and **Controls**. When the model has rig metadata (\`rig.json\` or glTF \`extras.game\`), a **Rig controls** panel appears beside the viewport with motion sliders (hinges in degrees, slides in meters), spin toggles for wheels/rotors, light switches (toggle or blink), paint color pickers with quick swatches, and **Reset All**. For static models the panel stays hidden.

The dashboard has no authentication of its own, just like the API, so enable it only on a trusted network or behind an authenticating proxy.

## Parametric Python builder (0.5.0)

By default the LLM no longer writes thousands of lines of raw \`.sculta\`. It writes a concise parametric Python script, \`build.py\`, that starts with \`from sculta_dsl import *\` and uses loops and helpers for repeated details (treads, bolts, louvers, windows, wheels, ribs, grilles, railings). \`sculta_gen/builder.py\` runs it and takes the generated \`model.sculta\`.

The helper library \`sculta_gen/assets/sculta_dsl.py\` is copied into the scratch directory of each build. It provides \`define_mat\`, \`part\`, \`box\`, \`cyl\`, \`sphere\`, \`cone\`, \`torus\`, \`pipe\`, \`capsule\`, \`extrude_poly\`, \`tube\`, \`revolve\`, \`inst\`, \`line_array\`, \`ring_array\`, \`rivets\`, \`mirror_x\`, \`track_loop\`, \`raw\` and \`comment\`, and writes \`model.sculta\` automatically when the script exits. \`define_mat(name, color=..., roughness=..., metallic=..., emissive=..., emissive_strength=..., alpha=..., transmission=...)\` stores the full material definition, and every part that uses \`mat="name"\` gets the complete \`mat(...)\` pipe step, so reusing a material can no longer silently turn it grey. Groups and pivots (\`group=\`, \`group=(name, (x,y,z))\`, \`pivot=\`) and semantic names (\`door_l\`, \`wheel_fl\`, \`turret\`, ...) work as before, so the game-ready rig is unchanged.

Sandbox guarantees for \`build.py\`:

- it runs as a separate process with the same interpreter in isolated mode (\`python -I\`), through a small boot wrapper that adds only the scratch directory to \`sys.path\`;
- the environment is stripped to \`PATH\`, \`HOME=/tmp\`, \`TMPDIR=<scratch>\`, \`PYTHONDONTWRITEBYTECODE=1\`, \`PYTHONNOUSERSITE=1\`, \`PYTHONIOENCODING\`, \`LANG\` and \`SCULTA_DSL_OUT\`. API keys and tokens from the server environment are never passed in;
- a wall-clock timeout (default 15 s, \`--build-timeout\`), a CPU-time limit, and a file-size limit apply, and the generated \`.sculta\` is capped at 4 MB. A timeout kills the whole process group;
- syntax errors, runtime errors, timeouts, empty output and oversized output become repair feedback: the traceback (paths relative to the scratch directory) goes back to the model, which fixes \`build.py\`.

Fallback: if the model answers with a \`\`\`sculta block (or raw \`.sculta\` text) instead of Python, that script is compiled directly. \`--builder-mode sculta\`, \`--raw-sculta\`, or the API field \`builder_mode=sculta\` asks for raw \`.sculta\` from the start.

## Connectivity check (0.5.0)

After every successful iteration build, \`sculta_gen/connectivity.py\` parses the compiled GLB (pure Python + numpy), walks the node hierarchy with parent/child transforms (so \`group\`/\`pivot\` hierarchies and \`inst\` copies are placed in world space), and builds a contact graph: two parts are connected when their bounding boxes are within \`eps = max(0.008 * model_diagonal, 0.012)\` and the minimum surface distance (point-to-triangle, using vertices, triangle centroids and edge midpoints) is within \`eps\`. The largest component by total bounding volume is the main assembly; parts in other components are floating. Each floating part is reported with \`name\`, \`nearest_part\`, \`gap\`, and \`center\` (glTF Y-up) plus \`center_sculta\` (Sculta Z-up), largest gap first, at most 15 entries.

The summary is logged to \`job.log\` (\`[iter 1] Connectivity: 48 parts, 1 component (0 floating)\`), the floating-part list with Sculta Z-up coordinates is added to the refinement prompt of the next iteration, and \`metrics.json\` stores the final report as \`connectivity\` plus a per-iteration \`connectivity\` summary (\`floating_count\`, \`floating_parts\`). The job page shows a badge: green \`0 floating parts\`, or amber \`N floating parts\` with the list in the tooltip.

## Blender post-processing (0.6.0)

The Docker image ships headless **Blender 4.2 LTS** (\`/opt/blender\`, on \`PATH\` as \`blender\`). After every successful iteration, one headless Blender pass (\`blender --background --factory-startup --python blender_post.py\`) post-processes the compiled GLB and renders a Cycles CPU studio sheet. It is **enabled by default** and can be turned off per job:

- CLI: \`--no-postprocess\` (optional \`--blender-bin\`, or \`SCULTA_BLENDER_BIN\`; timeout \`SCULTA_BLENDER_TIMEOUT\`, default 120 s);
- API: multipart field \`postprocess\` on \`POST /jobs\` (default \`true\`; accepts \`true/1/yes\` or \`false/0/no\`);
- dashboard: the **Blender post-process (bevel, normals, PBR, studio render)** checkbox in **+ New Job**, and a default in **Settings** (saved in \`localStorage\`). The job page shows a **Blender post-process** or **Raw sculta** badge.

What the Blender pass does, per object, without joining meshes:

- keeps every object name, the parent/child hierarchy and the pivots, so the Three.js rig (\`turret\`/\`barrel\`, \`door_l\`, \`wheel_fl\`, ...) works exactly as before. When a group and its mesh child share a name (sculta does this for groups), Blender exports the mesh child as \`name.001\`; the rig and the viewer pick the group node, so nothing changes;
- **geometry:** merge by distance, outward normals, an adaptive angle-limited bevel (30°, overlap clamped, 2 segments, width scaled to the part size and clamped to 0.001–0.015 m; skipped on thin glass panes, tiny parts and meshes over 20,000 faces), smooth shading by angle (37°, sharp edges kept) and a weighted-normal modifier;
- **PBR polish:** glass / transparent materials get IOR 1.48, roughness ≤ 0.08, transmission ≥ 0.65 and alpha blending (\`KHR_materials_transmission\`); \`paint*\` materials get a clearcoat (\`KHR_materials_clearcoat\`, 0.45 / roughness 0.12) and stay recolorable; metals (metallic ≥ 0.7) keep their metallic and get roughness in 0.12–0.55 unless they are mirror chrome; rubber / tire / track / matte materials get metallic 0, roughness ≥ 0.72 and no coat; emissive color and strength are preserved;
- **studio render:** Cycles on the CPU with OpenImageDenoise (16 samples), a neutral light-grey studio, a ground plane and key / fill / rim area lights, from the same four angles as the sculta sheet, stitched into a labelled 2×2 \`vN_sheet.png\`. The refinement iterations therefore compare against the post-processed look.

Afterwards \`rig.py\` injects \`extras.game\` / \`extras.tags\` and writes \`rig.json\` into the post-processed \`model.glb\`, and the sculta \`asset.extras\` are restored. The connectivity check still runs on the raw sculta GLB (original node names, before bevels). When post-processing was applied, the raw sculta GLB is kept as \`model_raw.glb\`.

If Blender is not installed (for example a local install without Blender) or a Blender pass fails or times out, the job logs a warning and falls back to the raw sculta GLB and the sculta renders; it never fails because of Blender. \`GET /health\` reports \`blender_available\` and \`blender_version\`; \`GET /jobs/{id}\` and \`metrics.json\` report \`postprocess\` and \`postprocess_stats\` (applied, Blender version, \`postprocess_elapsed_s\`, \`render_elapsed_s\`, bevel / face counts, polished materials, per-iteration timings, fallback reason).

Concurrency: at most `SCULTA_BLENDER_CONCURRENCY` Blender processes run at the same time inside one server or CLI process (default `1`), so parallel jobs queue for a Blender slot instead of oversubscribing the CPU; a job that waits logs `Blender: waiting for a free Blender slot ...` and `Blender: slot acquired after waiting Ns` to `job.log`, and the wait does not count against the Blender timeout. `SCULTA_BLENDER_THREADS` optionally fixes the Cycles render thread count per Blender process (`threads_mode = FIXED`); when unset, Blender uses `AUTO` (all cores). `GET /health` reports `blender_concurrency` (and `blender_threads`, `null` when automatic).

The dashboard 3D viewer now uses Three.js \`RoomEnvironment\` through \`PMREMGenerator\` as \`scene.environment\` (ACES filmic tone mapping, exposure 1.05), so metals, clearcoat paint and glass show proper reflections.

## Game-ready rig (0.4.0)

Rigging is always on; there is no extra flag. The prompts ask the model to:

- organize naturally movable parts (doors, hood, trunk, hatches, windows, mirrors, wipers, wheels, turret/boom/stick/bucket, drawers, ...) into a clean parent -> child \`group(...)\` hierarchy with \`pivot((x,y,z))\` at the hinge or axle, and to add a simple interior recess behind opening doors/hatches; purely static objects get no invented joints;
- put paintable exterior surfaces on dedicated named materials (\`paint_primary\`, \`paint_accent\`, ...) and lights, beacons and screens on dedicated named emissive materials (\`light_headlight\`, \`light_brake\`, \`beacon_amber\`, ...);
- optionally write a \`\`\`rig\`\`\` JSON block after the \`\`\`sculta\`\`\` block. Its axes are in **Sculta Z-up** coordinates (\`"space": "sculta_z_up"\`), the same system as the \`.sculta\` script.

After the final model compiles, \`sculta_gen/rig.py\` reads that block, drops node/material names that are not in the GLB, converts axes to glTF Y-up (sculta +X -> glTF +X, +Y -> -Z, +Z -> +Y; a sign flip negates and, where needed, swaps the motion limits), stores each entry as \`extras.game\` plus \`extras.tags\` on the matching glTF node or material while keeping the existing \`extras.sculta\`, sets \`asset.extras.sculta_rig_version = 1\`, and writes \`out/rig.json\` in glTF / Three.js Y-up (\`"space": "gltf_y_up"\`) when at least one node or material matched. A missing or malformed rig block never fails the job.

## Cost estimation (0.4.0)

\`metrics.json\` includes \`cost_usd\`, an estimated USD cost of all LLM calls, and \`cost_breakdown\` (\`input_usd\`, \`cached_usd\`, \`output_usd\`, \`total_usd\`, \`pricing_per_1m\`). Each entry in \`calls\` gets \`cost_usd\`, and each entry in \`iterations\` gets \`usage\`, \`cost_usd\`, a per-step \`calls\` list (\`v1\`, \`v1_repair1\`, ...), and \`repairs_usage\` / \`repairs_cost_usd\` when repairs happened. Prices are USD per 1M tokens in \`sculta_gen/pricing.py\` (the OpenAI and Anthropic prices used by the benchmarks, plus Gemini 4 prices implied by the recorded billed cost). A model that is not in the table gets \`null\`, never a guessed price. Override or extend prices with \`SCULTA_PRICING_JSON\` (a JSON file path or inline JSON).

The dashboard shows the estimate on each job card and in the Metrics grid (\`n/a\` when unknown or for older jobs), plus a **Cost & Token Breakdown** table on the job page with one row per call and the input / cached / output cost split.

## Live dashboard updates (0.4.0)

The dashboard does not poll. It opens one WebSocket to \`/ws\` and receives \`{"type": "job_update", "job": ...}\` whenever a job is queued, starts, changes iteration/stage, completes or fails, and \`{"type": "job_log", "job_id": ..., "line": ...}\` for every log line. On connect and after a reconnect it fetches the current state once. If the socket closes it reconnects with exponential backoff (1 s up to 10 s); the top bar shows a green **live** dot or an amber **reconnecting…** dot. \`/ws\` is available to other clients too, and \`/ws?job_id=<id>\` limits events to one job.

## Local install (without Docker)

\`\`\`bash
pip install .
SCULTA_BIN=/path/to/sculta sculta-gen input.png --provider openai --model gpt-6-luna --out out
sculta-gen --serve --port 8000 --jobs-dir ./jobs
sculta-gen --serve --port 8000 --jobs-dir ./jobs --dashboard   # with the web UI at /dashboard
\`\`\`

## Tests

\`\`\`bash
pip install '.[dev]'
pytest -q
\`\`\`

## Notes

- \`--effort\` maps to OpenAI \`reasoning_effort\`, Anthropic \`output_config.effort\` (with adaptive thinking), and Gemini \`thinkingConfig.thinkingLevel\` (or \`thinkingBudget\` if given as an integer). Leave it unset for provider defaults.
- The service has no authentication of its own. Expose it only on a trusted network or put an authenticating proxy in front of it.
