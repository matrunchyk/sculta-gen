<div align="center">

<img src="docs/hero.png" alt="sculta-gen: a parametric CAD wireframe of an excavator transitioning into a polished PBR render" width="100%">

# sculta-gen

**Turn one image into a game-ready, rigged 3D `.glb` — powered by API keys, your local CLI subscription, or friends helping over `ngrok`.**

Parametric Python CAD → `sculta` 0.5.1 → headless Blender PBR post-processing → Three.js `rig.json`. **100% CPU-only.**

[![Release](https://img.shields.io/github/v/release/matrunchyk/sculta-gen?logo=github)](https://github.com/matrunchyk/sculta-gen/releases)
[![CI](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml)
[![Docker Hub](https://img.shields.io/docker/v/matrunchyk/sculta-gen?label=Docker%20Hub&logo=docker&sort=semver)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![Docker Pulls](https://img.shields.io/docker/pulls/matrunchyk/sculta-gen?logo=docker)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![Multi-arch](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-2496ED?logo=linux&logoColor=white)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[Quickstart](#-30-second-quickstart) · [Architecture](#-how-it-works) · [Zero-API Subscriptions](#-zero-api-cost-local-subscriptions) · [Distributed Pool](#-friend-assisted-distributed-processing) · [Dashboard](#-dashboard--renders) · [API Reference](#-http-api-reference)

</div>

---

`sculta-gen` takes **one reference image** (a single 3D view or a multi-view collage) and iteratively builds a clean, watertight, articulated `model.glb` plus `rig.json`. Instead of black-box mesh diffusion, the vision LLM writes **editable, parametric Python CAD** (`build.py`) compiled with [sculta](https://github.com/wrong-nebula/sculta) 0.5.1, checks world-space connectivity and lint findings every iteration, polishes geometry and PBR materials in headless Blender, and renders studio 2×2 Cycles sheets — all with live WebSocket streaming in a Three.js dashboard.

<p align="center">
  <img src="docs/dashboard-demo.gif" alt="Dashboard 3D preview: orbiting the excavator, opening the cab door, toggling headlights, and moving the boom, arm and bucket" width="100%">
</p>

## Why `sculta-gen`?

- **Editable parametric CAD.** Generates clean `build.py` scripts via `sculta_dsl` (`box`, `cyl`, `rivets`, `gear`, `thread`, `track_loop`, `map_surface`, `pivot`, `mirror_x`, ...) inside a sandboxed subprocess (`python -I`, zero host secrets, 15 s timeout).
- **Self-healing multi-iteration loop.** Every iteration runs world-space glTF connectivity analysis (`connectivity.py`) and `sculta lint --scene --json --profile visual`, feeding floating parts, gaps, and intersections back into the next prompt.
- **Game-ready Three.js rigging (`rig.json`).** Preserves node hierarchy, hinges, slide/spin axes (Z-up → glTF Y-up), emissive lights/beacons, and recolorable `paint_*` materials straight through Blender post-processing.
- **Three ways to power the LLM.** Use **Cloud API keys** (OpenAI, Anthropic, Gemini), **your own CLI subscription** (`codex`, `claude`, `agent`) via `sculta-gen bridge`, or **invite friends to help drain your queue** with one command (`sculta-gen connect`) over `ngrok`.
- **CAD & 3D-print exports.** On-demand `STL`, `STEP`, `3MF`, `USDZ`, `OBJ`, and 3-view orthographic `SVG` blueprints with bore callouts.
- **Persistent job pool & rate-limit safety.** Upload a whole batch as `paused`, survive restarts cleanly, and auto-pause the queue on `429` without losing a single image.
- **Optional server auth.** Set `SCULTA_GEN_AUTH_TOKEN` to lock down API & WebSockets with constant-time Bearer/API-key checks before exposing your server via `ngrok` or a reverse proxy.

## How it works

```mermaid
flowchart LR
  subgraph Client["Your Machine / Browser"]
    UI["/dashboard (Three.js + WS)"]
    CLI["HTTP API / CLI"]
  end

  subgraph Server["sculta-gen --serve (Docker or Native)"]
    Pool["Persistent Job Pool\npaused / queued / auto-pause"]
    Pipe["CAD Pipeline\nbuild.py → sculta 0.5.1 → lint → Blender → rig.json"]
    Reg["WorkerRegistry\n/ws/worker + 429 failover"]
  end

  subgraph Modes["3 Ways to Power Generation"]
    API["1. Cloud API Keys\nOpenAI · Anthropic · Gemini"]
    Bridge["2. Local Subscription Bridge\nsculta-gen bridge\ncodex · claude · agent"]
    Remote["3. Distributed Friends\nsculta-gen connect (wss://ngrok)\nNo Docker / Blender / sculta needed"]
  end

  UI --> Pool
  CLI --> Pool
  Pool --> Pipe
  Pipe -->|"provider=openai/anthropic/gemini"| API
  Pipe -->|"provider=openai-compat / cli"| Bridge
  Pipe -->|"provider=worker"| Reg
  Remote -.->|"outbound WebSocket\nAuthorization: Bearer"| Reg
```

## 30-second Quickstart

### 1. Docker + API keys

```bash
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:latest --serve --dashboard
```

Open **`http://localhost:8000/dashboard`**, drop an image, and watch it iterate live.

Or submit directly via `curl`:

```bash
curl -s -X POST http://localhost:8000/jobs \
  -F "image=@excavator.png" \
  -F "provider=openai" \
  -F "model=gpt-6.2-sol" \
  -F "iters=3"
```

One-shot CLI (no server):

```bash
docker run --rm -v "$PWD:/work" -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:latest /work/ref.png --out /work/out \
  --provider openai --model gpt-6.2-sol --export stl,step,svg
```

With Docker Compose: `SCULTA_GEN_DASHBOARD=1 docker compose up -d`.

## Zero-API-cost local subscriptions

Use your existing **Codex**, **Claude Code**, or **agent** CLI subscription without paying per-token API bills or copying OAuth tokens into Docker.

### Option A: Local host bridge + Docker `sculta-gen` (recommended)

```bash
# 1) On your host (where codex / claude / agent is already signed in)
pip install git+https://github.com/matrunchyk/sculta-gen.git
SCULTA_GEN_BRIDGE_TOKEN=secret sculta-gen bridge --host 127.0.0.1 --port 8765 --default-backend codex

# 2) Run sculta-gen in Docker with zero API keys
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e SCULTA_GEN_OPENAI_BASE_URL=http://host.docker.internal:8765/v1 \
  -e SCULTA_GEN_BRIDGE_TOKEN=secret \
  -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
  matrunchyk/sculta-gen:latest --serve --dashboard
```

In `/dashboard`, pick provider **`openai-compat`** and model **`codex`** (or `codex/<model>`, `claude`, `agent`).

> **Tip:** If Docker Desktop cannot reach `127.0.0.1:8765`, bind the bridge with `--host 0.0.0.0` and keep `SCULTA_GEN_BRIDGE_TOKEN` set.

### Option B: Native `--provider cli` (no Docker, no HTTP hop)

```bash
sculta-gen ref.png --out ./out --provider cli --model codex --iters 3
```

## Friend-assisted distributed processing

Have a big paused queue? Expose **your** `sculta-gen` port with `ngrok` (or any TLS tunnel) and let friends contribute their own `codex` / `claude` / `agent` subscriptions. **Friends need zero Docker, zero Blender, and zero `sculta` binary** — all builds, renders, and outputs stay on **your** machine!

**Step 1 — Host (you): start server with auth token + expose via `ngrok`**

```bash
export SCULTA_GEN_AUTH_TOKEN="$(openssl rand -hex 24)"

docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e SCULTA_GEN_AUTH_TOKEN="$SCULTA_GEN_AUTH_TOKEN" \
  -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
  matrunchyk/sculta-gen:latest --serve --dashboard

ngrok http 8000
```

Upload your batch in `/dashboard` with **provider = `worker`**, **model = `auto`** (or `codex`, `claude`, `agent`), and **Add paused (to pool)** checked. You can upload paused jobs even before any worker connects.

**Step 2 — Friend: run one command**

```bash
pip install git+https://github.com/matrunchyk/sculta-gen.git
sculta-gen connect --server https://<your-ngrok-url> --token <your-auth-token> --backend codex --name friend-mac
```

- Pass `--backends codex,claude` or `--backend auto` to advertise multiple local CLIs.
- Workers connect **outbound** over `wss://<your-ngrok-url>/ws/worker` with `Authorization: Bearer` (tokens are never logged).
- **Automatic reconnection & heartbeats** with exponential backoff; **`llm_cancel`** aborts hung subprocesses cleanly.
- **Per-worker 429 failover:** if Worker A hits a subscription limit, only Worker A goes on cooldown and the server seamlessly retries on Worker B. The global queue only auto-pauses if **no** healthy matching worker remains.
- Live worker health, active slots, and cooldown timers appear in `/dashboard` and `GET /workers`.

## Persistent job pool & `paused` status

- **Batch upload paused:** `POST /jobs` with `paused=true`, or select multiple files + **Add paused (to pool)** in `/dashboard`.
- **Per-job & queue controls:** `POST /jobs/{id}/pause`, `POST /jobs/{id}/resume`, `POST /jobs/resume-all`, `POST /jobs/pause-all`, `POST /queue/pause`, `POST /queue/resume`.
- **Crash-safe persistence:** non-secret `request.json` and `queue_state.json` persist on disk. On restart, `paused` stays `paused`, `queued` re-enqueues in FIFO order, and interrupted `running` jobs are marked `failed`.
- **Zero-secret guarantee:** API keys, auth tokens, and URL credentials are **never** written to `request.json`, `job.json`, or logs.

## Dashboard & renders

<table>
  <tr>
    <td width="60%"><img src="docs/dashboard-3d.png" alt="Dashboard job page: Three.js 3D preview with Rig Controls"></td>
    <td width="40%"><img src="docs/cycles-render.png" alt="Blender Cycles CPU 2x2 studio render sheet"></td>
  </tr>
</table>

Enable with `--dashboard` or `SCULTA_GEN_DASHBOARD=1`. All live updates flow over a single WebSocket (`WS /ws`) — no HTTP polling.

- **Jobs** (`/dashboard`): live queue bar, **Workers** status strip, thumbnails, cost, lint/connectivity badges, multi-file **+ New Job** modal.
- **Job detail** (`/dashboard/jobs/{id}`): **Input vs Render**, **3D Preview** (orbit, wireframe, reflective studio floor, interactive Rig Controls), **Iterations**, downloads/export chips, and live log tail.
- **Settings** (`/dashboard/settings`): browser-saved defaults, server health summary (never secrets), and token sign-out when auth is enabled.
- **Token prompt:** when `SCULTA_GEN_AUTH_TOKEN` is set, `/dashboard` stays reachable and shows a clean token dialog (stored only in `localStorage`), attaching the token to REST calls, downloads, GLB/image loads, and `WS /ws`.

## Environment variables (`SCULTA_GEN_*`)

All `sculta-gen` settings use the canonical **`SCULTA_GEN_*`** prefix. Legacy `SCULTA_*` aliases remain supported as fallbacks when the canonical variable is unset or empty. (`SCULTA_BIN`, `SCULTA_REPO`, and `SCULTA_REF` belong to the upstream `sculta` binary.)

| Variable | Default | Purpose | Legacy fallback |
|---|---|---|---|
| `SCULTA_GEN_AUTH_TOKEN` | unset (open) | Require bearer / `X-API-Key` / `?token=` auth on `/jobs*`, `/queue*`, `/workers*`, `/ws`, `/ws/worker` | — |
| `SCULTA_GEN_SERVER_URL` | — | Default `--server` URL for `sculta-gen connect` | — |
| `SCULTA_GEN_DASHBOARD` | off | `1` / `true` / `yes` enables `/dashboard` (`--dashboard` wins) | `SCULTA_DASHBOARD` |
| `SCULTA_GEN_JOBS_DIR` | `/data/jobs` | Persistent job storage directory (also `--jobs-dir`) | — |
| `SCULTA_GEN_WORKERS` | `2` | Concurrent generation jobs on the server (`--workers` overrides) | — |
| `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT` | `true` | Auto-pause queue & return job to `paused` when rate-limited (after worker failover) | `SCULTA_AUTO_PAUSE_ON_RATE_LIMIT` |
| `SCULTA_GEN_OPENAI_BASE_URL` | — | Base URL for `openai-compat` (e.g. `http://host.docker.internal:8765/v1`) | `SCULTA_OPENAI_BASE_URL`, `OPENAI_BASE_URL` |
| `SCULTA_GEN_BRIDGE_TOKEN` | unset (open) | Optional bearer token for `sculta-gen bridge` and `openai-compat` client | `SCULTA_BRIDGE_TOKEN` |
| `SCULTA_GEN_CODEX_BIN` / `_CLAUDE_BIN` / `_AGENT_BIN` | `PATH` | Explicit CLI backend executable paths | `SCULTA_CODEX_BIN` / `_CLAUDE_BIN` / `_AGENT_BIN` |
| `SCULTA_GEN_BLENDER_BIN` | `PATH` | Path to the `blender` binary | `SCULTA_BLENDER_BIN` |
| `SCULTA_GEN_BLENDER_CONCURRENCY` | `1` | Max simultaneous headless Blender processes | `SCULTA_BLENDER_CONCURRENCY` |
| `SCULTA_GEN_BLENDER_THREADS` | auto | Fixed Cycles render thread count per Blender process | `SCULTA_BLENDER_THREADS` |
| `SCULTA_GEN_BLENDER_TIMEOUT` | `120` | Blender post-process timeout in seconds | `SCULTA_BLENDER_TIMEOUT` |
| `SCULTA_GEN_LINT_PROFILE` | `visual` | Default `sculta lint --profile` (`general`, `mechanical`, `print`, `visual`) | `SCULTA_LINT_PROFILE` |
| `SCULTA_GEN_PRICING_JSON` | built-in | Inline JSON or file path overriding USD cost estimates | `SCULTA_PRICING_JSON` |
| `SCULTA_BIN` | `PATH` | Path to the upstream Rust `sculta` binary | — |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` | — | Cloud API keys (also `GOOGLE_API_KEY`) | — |

## HTTP API reference

When `SCULTA_GEN_AUTH_TOKEN` is set, pass `Authorization: Bearer <token>`, `X-API-Key: <token>`, or `?token=<token>` on protected routes. `GET /health` and `GET /dashboard*` stay public (no secrets exposed).

| Endpoint | Auth | Description |
|---|---|---|
| `GET /health` | Public | Versions, configured providers, `auth_required`, `workers_online`, `workers_healthy`, `worker_backends`, queue status |
| `GET /workers` | Protected | Connected reverse-bridge workers, backends, active/completed counts, cooldown status |
| `GET /queue` | Protected | Global queue pause state, reason, pending count, status counts |
| `POST /queue/pause` · `/queue/resume` | Protected | Pause or resume dispatching queued jobs |
| `POST /jobs` | Protected | Multipart: `image`, `provider` (`openai`|`anthropic`|`gemini`|`openai-compat`|`cli`|`worker`), `model`, optional `iters`, `paused`, `prompt`, `input_mode`, `effort`, `max_tokens`, `max_repairs`, `max_image_size`, `builder_mode`, `postprocess`, `lint_profile`, `base_url` |
| `GET /jobs` | Protected | Recent jobs |
| `GET /jobs/{id}` | Protected | Status, stage, metrics, connectivity, lint, post-process stats, file URLs |
| `POST /jobs/{id}/pause` · `/resume` | Protected | Pause a queued job or resume a paused job |
| `POST /jobs/resume-all` · `/pause-all` | Protected | Bulk resume paused jobs or pause queued jobs |
| `GET /jobs/{id}/files/{filename}` | Protected | `model.glb`, `model_raw.glb`, `rig.json`, `build.py`, `model.sculta`, `preview_sheet.png`, `metrics.json`, `input_normalized.png`, `lint.json` |
| `GET /jobs/{id}/export/{fmt}` | Protected | Cached on-demand export: `stl`, `step`, `3mf`, `usdz`, `obj` |
| `GET /jobs/{id}/blueprint.svg` | Protected | 3-view orthographic SVG blueprint with callouts |
| `GET /jobs/{id}/build.py` | Protected | Parametric Python source (`404` for raw `.sculta` jobs) |
| `GET /jobs/{id}/log` | Protected | Plain-text `job.log` tail (last 256 KiB) |
| `GET /jobs/{id}/iterations` | Protected | Per-iteration sheets, heroes, eval stats, repair counts |
| `GET /jobs/{id}/iterations/{filename}` | Protected | `vN_sheet.png`, `vN_hero.png`, `vN_eval.json` |
| `WS /ws` | Protected | Live `hello`, `job_update`, `job_log`, `queue_update`, `workers_update` events (`?job_id=<id>` filters to one job) |
| `WS /ws/worker` | Protected | Outbound pull-worker protocol (`register`, `llm_request`, `llm_chunk`, `llm_result`, `llm_error`, `llm_cancel`, `ping`/`pong`) |
| `GET /dashboard`, `/dashboard/jobs/{id}`, `/dashboard/settings` | Public HTML | Web UI (prompts for token when `auth_required` is `true`) |

## Docs for humans & AI agents

- **[CONTRIBUTING.md](CONTRIBUTING.md)** — local setup, tests, architecture map, PR workflow, and automated Conventional Commit releases.
- **[AGENTS.md](AGENTS.md)** — architecture invariants, security rules, and release checklist for coding agents.
- **[SKILL.md](SKILL.md)** — machine-friendly playbook for agents driving `sculta-gen` via Docker, HTTP API, CLI bridge, or distributed workers.
- **[RELEASE_NOTES.md](RELEASE_NOTES.md)** — full changelog.

## License

`sculta-gen` is licensed under the **MIT License** ([LICENSE](LICENSE)). The Docker image bundles upstream `sculta` and `Blender`, which are licensed under GPL-3.0-or-later.
