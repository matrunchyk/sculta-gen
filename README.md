<div align="center">

<img src="website/public/images/hero.png" alt="sculta-gen: a parametric CAD wireframe of an excavator transitioning into a polished PBR render" width="100%">

# sculta-gen

**Turn one image into a game-ready, rigged 3D `.glb` — powered by API keys, your local CLI subscription, or friends helping over `ngrok`.**

Parametric Python CAD → `sculta` 0.5.1 → headless Blender PBR → Three.js `rig.json`. **100% CPU-only.**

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
- **Editable parametric CAD:** Generates clean `build.py` scripts compiled with [sculta](https://github.com/wrong-nebula/sculta) 0.5.1 inside a sandboxed subprocess (`python -I`, zero host secrets, timeout `$SCULTA_GEN_BUILD_TIMEOUT_S` default 15 s, `.sculta` cap `$SCULTA_GEN_MAX_SCULTA_MB` default 4).
- **Self-healing iteration loop:** Runs world-space connectivity analysis and `sculta lint --scene --json` every pass, feeding gaps and floating parts back into the prompt.
- **Headless Blender PBR & Cycles:** Per-node bevel, smooth normals, PBR polish, and 2×2 studio render sheets (`STL`, `STEP`, `3MF`, `USDZ`, `OBJ`, and `SVG` blueprints on demand). Set `SCULTA_GEN_BLENDER_RENDER=false` to keep the post-processed GLB and skip only the Cycles studio render.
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

`sculta-gen` is licensed under the **[MIT License](LICENSE)**. The Docker image bundles upstream `sculta` and `Blender` (GPL-3.0-or-later).
