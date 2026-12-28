<div align="center">

<img src="website/public/images/hero.png" alt="sculta-gen: a parametric CAD wireframe of an excavator transitioning into a polished PBR render" width="100%">

# sculta-gen

**Turn one image into a game-ready, rigged 3D `.glb` — powered by API keys, your local CLI subscription, or friends helping over `ngrok`.**

Parametric Python CAD → `sculta` 0.6.0 → lightweight GLB + Cycles preview → Three.js `rig.json`. **100% CPU-only.**

[![Docs](https://img.shields.io/badge/Docs-matrunchyk.github.io-0891b2?logo=nextdotjs&logoColor=white)](https://matrunchyk.github.io/sculta-gen/)
[![Release](https://img.shields.io/github/v/release/matrunchyk/sculta-gen?logo=github)](https://github.com/matrunchyk/sculta-gen/releases)
[![CI](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml)
[![Docker Hub](https://img.shields.io/docker/v/matrunchyk/sculta-gen?label=Docker%20Hub&logo=docker&sort=semver)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![Multi-arch](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-2496ED?logo=linux&logoColor=white)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[**Read the Docs**](https://matrunchyk.github.io/sculta-gen/) · [Quickstart](#30-second-quickstart) · [Recipes & Q&A](https://matrunchyk.github.io/sculta-gen/docs/recipes-and-qa/) · [API Reference](https://matrunchyk.github.io/sculta-gen/docs/api-reference/) · [`llms.txt`](https://matrunchyk.github.io/sculta-gen/llms.txt)

</div>

---

<p align="center">
  <img src="website/public/images/dashboard-demo.gif" alt="Dashboard 3D preview: orbiting the excavator, opening the cab door, toggling headlights, and moving the boom, arm and bucket" width="100%">
</p>

### 3D Inspector: pick a part, fix that part

<p align="center">
  <img src="website/public/images/inspector-demo.gif" alt="3D Inspector: hovering a part shows its name, clicking cab_roof selects it and fills the details card, Solo isolates it, a second part is pinned, and a comment is ready for Send to Refine" width="100%">
</p>

The **Inspector** tab works like the element picker in browser DevTools, but for 3D. Hover to see a part's name, click to select it, hide outer shells or **Solo** a part to reach inner layers, then describe the fix and hit **Send to Refine**. The refinement request carries each selected part's exact node name, material, size, and center, so the model fixes *that* layer instead of guessing.

## Highlights

- **DevTools-style 3D Inspector:** Click any part in the Three.js view or the scene tree, inspect its material, size, and position, isolate layers with hide/Solo, and send one or more selected parts straight to **Refine**.
- **Iterative Refine with comments:** Not happy with a result? Write what to change in plain language (e.g. `steering wheel must be controllable as a separate named part`) and add 1–3 iterations. Finished iterations are restored from checkpoints, so only the new ones run. Refine builds on the previous successful script and keeps existing part names; vague requests such as “10x detailed” add detail within the configured `build.py` timeout and `.sculta` size budget. Ask explicitly for a redesign to replace the whole model. An unchanged result does not count as a new successful iteration.
- **Editable parametric CAD:** Generates clean `build.py` scripts compiled with [sculta](https://github.com/wrong-nebula/sculta) 0.6.0 inside a sandboxed subprocess (`python -I`, zero host secrets, timeout `$SCULTA_GEN_BUILD_TIMEOUT_S` default 15 s, `.sculta` cap `$SCULTA_GEN_MAX_SCULTA_MB` default 4).
- **Self-healing iteration loop:** Runs world-space connectivity analysis and `sculta lint --scene --json` every pass, feeding gaps and floating parts back into the prompt.
- **Lightweight GLB & Cycles:** Preserve mesh instances, edit materials in glTF, and render 2×2 studio preview sheets (`STL`, `STEP`, `3MF`, `USDZ`, `OBJ`, and `SVG` blueprints on demand). Set `SCULTA_GEN_BLENDER_RENDER=false` to keep the post-processed GLB and skip only the Cycles studio render.
- **Three.js rigging & dashboard:** Preserves pivots, hinges, slide/spin axes, emissive lights, and recolorable `paint_*` materials with live WebSocket streaming (no polling).
- **Zero-API-cost subscriptions:** Use your `codex`, `claude`, or `agent` CLI subscription through `sculta-gen bridge` (Docker) or `--provider cli` (native) instead of pay-per-token API keys.
- **Friends help over one tunnel:** `sculta-gen connect` turns friends' subscriptions into distributed workers over `ngrok`. Give each friend a scoped, revocable `sg_*` worker token, and worker/Blender pipelining keeps remote workers busy while jobs render.
- **Persistent job pool with live cancel:** Batch-upload 30+ images as `paused`, survive container restarts, auto-pause on `429`, resume from checkpoints, and cancel queued or running jobs from the dashboard or API.

## 30-second Quickstart

```bash
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:latest --serve --dashboard
```

Open **[http://localhost:8000/dashboard](http://localhost:8000/dashboard)**, drop an image, and watch your 3D `.glb` build live.

## GLB delivery and interactive controls

The direct Sculta scene is the reference for pivots, shared buffers, material slots and surface metadata. A relaxed compile tries repair on a separate file. Selection requires complete topology measurements, improvement without regression, and preserved scene semantics. The current conservative gate permits winding changes on unannotated faces with unchanged coverage. A successful replacement retains the original as `vN.glb.direct`. Inspect `metrics.json → delivery.repair` for rejected changes, remaining defects and warnings. Mechanical and print jobs require validated topology on the relaxed path. A visual fallback may still have pre-existing defects.

| Dashboard / multipart field | CLI switch | Default |
|---|---|---|
| `postprocess` | `--no-postprocess` disables the entire pass | on |
| `cleanup` | `--no-cleanup` | on |
| `polish_materials` | `--no-polish-materials` | on |
| `studio_render` | `--no-studio-render` | on for generation, off for recovery |
| `bevel` | `--bevel` | off |
| `smooth_by_angle` | `--smooth-by-angle` | off |
| `weighted_normals` | `--weighted-normals` | off |

Existing jobs inherit omitted defaults. Settings are persisted in the browser and copied into the job request. A changed variant or mismatched artifact hash invalidates the processed checkpoint. `SCULTA_GEN_BLENDER_RENDER=false` takes precedence. A disabled preview can use native processing without Blender. If a requested studio pass fails, generation reports the raw fallback. Cycles reads a prepared copy. It never exports replacement geometry.

Cleanup fills missing normals on compatible geometry. It keeps existing shading and avoids welding seams. Smooth and weighted shading operate per mesh resource with a 37° hard-edge guard. The optional bevel currently supports closed axis-aligned boxes with flat faces. Plane surface annotations are remapped after the cut; incomplete or non-plane annotations are left unchanged. It skips transparent, small, thin or unsuitable geometry. The minimum effective thickness is 5 cm and the aspect ratio must be at least 0.06. The cut is capped at 2.5% of the shortest local edge or 15 mm. A box gains 32 triangles. Total added triangles including instances are capped at the smaller of 50,000 and 25% of the original scene, with a one-box allowance for tiny scenes. The processing budget allows 1 KiB of JSON overhead, 512 bytes per material and the explicit size of added attributes plus 512 bytes each. Rig injection allows measured extra metadata plus 1 KiB.

Dashboard and `metrics.json` keep sculta **faces** separate from GLB **triangles**. `metrics.glb.faces` and `metrics.glb.tris` come from `sculta inspect` when that inspection succeeds. `scene_triangles` counts every placed instance; `stored_triangles` counts each mesh once. A missing value stays unavailable and is never rewritten as zero. After rig injection the pipeline records `metrics.final_connectivity` on the delivered GLB and rejects a pass that increases disconnected components. `postprocess_stats.triangles_before` / `triangles_after` are instance-weighted scene triangles, and `postprocess_elapsed_s` excludes Cycles time reported in `render_elapsed_s`.

Use unique names or exact paths such as `Cabinet/Left/Handle`. Motion axes are target-local in the authored Sculta frame. Conversion maps (x,y,z) to (x,z,−y) and preserves signed motion. Declare distinct material names for independent paint regions and light groups. An explicit `light.group` shares a switch. If inventory names a group, set the same `light.group` on every member. A single beacon may keep `role: beacon` and `mode: blink` without a group; recovery assigns the inventory group when the working switch already matches. Inventory entries describe role, count, targets, kind, action, side, parent, attachment, group, evidence and uncertainty. Use an explicit empty rig for removal or `complete: true` for a replacement snapshot. Review `delivery.rig` for retained intent, unsupported bindings, unassigned emitters and pose warnings. Ambiguous bare names list every candidate path. A missing declaration is recorded as unknown interaction, not as a static model. Paired leaves baked into one mesh are reported as fused geometry and are not split automatically. Static inventory exclusions stay excluded.

### Recover a previous job locally

```sh
sculta-gen recover /path/to/job/out --out /path/to/new-result
sculta-gen recover /path/to/job/out --out /path/to/new-preview --studio-render
sculta-gen recover /path/to/job/out --out /path/to/new-car --steering
```

Choose a new destination. Keep the original `metrics.json`, `model.sculta` and `iterations/` including selected source, evaluation and responses. Recovery recompiles the selected script without calling a model or executing the archived Python builder. It checks recorded digests when available. Legacy jobs without historical hashes cannot prove their original response bytes. The old DSL sometimes serialized a group and pivot as a tuple string on instances. Recovery corrects that exact syntax and checks the placed geometry against a fresh original compile. Missing declarations, changed targets and ambiguous identities require review. Existing jobs are never rewritten.

For vehicles, declare `steering: true` in the rig JSON, four independent wheel spin groups (`wheel_fl`, `wheel_fr`, `wheel_rl`, `wheel_rr`) and a separate `steering_wheel` with its spokes and hub. The viewer composes local wheel roll with up to 25° of steering on the front axle. The steering angle is a preview setting. It does not certify clearance or simulate vehicle dynamics. The rig stores the measured local rim pivot, axis and linked targets in `motion`. A static steering wheel stays fixed unless recovery explicitly requests `--steering`. Set `steering: false` to disable steering inference on fixed axles.

Each refinement receives the previous raw scene’s triangle count and its eight most expensive meshes, including repeated instances. Use `circle_segments(radius, tolerance)` in Python to bound radial error in scene units. The generator requests additional visible details on every pass. It rejects a cost increase from changing only explicit numeric `segs` values unless the request calls for smoothing. This narrow check cannot judge arbitrary changes in visual quality.

For linked steering, `delivery.rig.steering.clearance` separates sampled surface contact from a conservative rolling envelope over ±25°. Rest hits, sweep blockers and central shaft mounts are named separately. The next iteration receives those part names. A sweep warning can be conservative, so the viewer retains the full steering range for inspection. Hinge travel records sampled contact, conservative bounds overlap, dual-leaf pairs and reset. An off-center bounds warning is kept distinct from an intentional pivot offset such as a clock hand, caster trail or a mount that still lies on the declared axis.

Legacy recovery checks paired door and casement hinges, caster swivel and roll axes, scoped lens and rim ownership, and passive emission candidates. Inspect `delivery.rig` in `metrics.json` before using inferred bindings. A missing declaration does not prove a model is static. A passive candidate keeps its original emission. Decorative emission stays unclassified as a switch unless ownership and role match.

For reproducible playback tests, from the repository root use a directory containing one subdirectory per recovered result. The harness loads both sidecar and embedded-only scenes and drives the dashboard handlers with Three.js.

```sh
work=$(mktemp -d)
npm install --prefix "$work" --ignore-scripts three@0.170.0
cp tests/playback.mjs "$work/"
node "$work/playback.mjs" /path/to/recovered-results
```


## 3 Ways to Power Generation

| Mode | Best for | Setup | Guide |
|---|---|---|---|
| **Cloud API keys** | Fastest start (`openai`, `anthropic`, `gemini`) | Pass `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` | [Getting Started](https://matrunchyk.github.io/sculta-gen/docs/getting-started/) |
| **Local subscription bridge** | Zero API credits on Docker (`codex`, `claude`, `agent`) | Run `sculta-gen bridge` on host + `SCULTA_GEN_OPENAI_BASE_URL` | [Subscriptions & `connect`](https://matrunchyk.github.io/sculta-gen/docs/subscriptions-and-connect/) |
| **Distributed `connect`** | Friends helping drain your queue over `ngrok` | Set `SCULTA_GEN_AUTH_TOKEN`; friends run `sculta-gen connect` | [Recipes & Q&A](https://matrunchyk.github.io/sculta-gen/docs/recipes-and-qa/) |

## Documentation

Full docs (built with Fumadocs) live at **[matrunchyk.github.io/sculta-gen](https://matrunchyk.github.io/sculta-gen/)**:

- **[Getting Started](https://matrunchyk.github.io/sculta-gen/docs/getting-started/)** — Docker, Docker Compose, native install, first job, and output files.
- **[Subscriptions & `connect`](https://matrunchyk.github.io/sculta-gen/docs/subscriptions-and-connect/)** — `sculta-gen bridge`, native `--provider cli`, and distributed workers with 429 failover.
- **[Job Pool & Dashboard](https://matrunchyk.github.io/sculta-gen/docs/job-pool-and-dashboard/)** — Persistent `paused` queue, multi-file upload, restart safety, Three.js rigging UI, 3D Inspector, Refine, and Cancel.
- **[Recipes & Q&A](https://matrunchyk.github.io/sculta-gen/docs/recipes-and-qa/)** — Simple to complex configs (multi-friend, multi-provider, Ollama/LM Studio, security, troubleshooting).
- **[API & WebSocket Reference](https://matrunchyk.github.io/sculta-gen/docs/api-reference/)** — REST endpoints, `POST /jobs` fields, `WS /ws`, `WS /ws/worker`, and bridge routes.
- **[Configuration](https://matrunchyk.github.io/sculta-gen/docs/configuration/)** — Canonical `SCULTA_GEN_*` environment variables.
- **[AI Agents & `llms.txt`](https://matrunchyk.github.io/sculta-gen/docs/agents/)** — Machine-readable index ([`llms.txt`](https://matrunchyk.github.io/sculta-gen/llms.txt)), [AGENTS.md](AGENTS.md), and [SKILL.md](SKILL.md).

## Contributing & License

PRs are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) and [RELEASE_NOTES.md](RELEASE_NOTES.md).

`sculta-gen` is licensed under the **[MIT License](LICENSE)**. The Docker image bundles upstream `sculta` (MIT) and `Blender` (GPL-3.0-or-later).
