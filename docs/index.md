# sculta-gen

![sculta-gen: a parametric CAD wireframe of an excavator transitioning into a polished PBR render](hero.png)

**Turn one image into a game-ready, rigged 3D `.glb` — powered by API keys, your local CLI subscription, or friends helping over `ngrok`.**

[![Release](https://img.shields.io/github/v/release/matrunchyk/sculta-gen?logo=github)](https://github.com/matrunchyk/sculta-gen/releases)
[![CI](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/matrunchyk/sculta-gen/actions/workflows/ci.yml)
[![Docker Hub](https://img.shields.io/docker/v/matrunchyk/sculta-gen?label=Docker%20Hub&logo=docker&sort=semver)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![Multi-arch](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-2496ED?logo=linux&logoColor=white)](https://hub.docker.com/r/matrunchyk/sculta-gen)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://github.com/matrunchyk/sculta-gen/blob/main/LICENSE)

`sculta-gen` takes **one reference image** (a single 3D view or a multi-view collage) and iteratively builds a clean, watertight, articulated `model.glb` plus `rig.json`. Instead of black-box mesh diffusion, the vision LLM writes **editable, parametric Python CAD** (`build.py`) compiled with [sculta](https://github.com/wrong-nebula/sculta) 0.5.1, verifies world-space connectivity and lint findings every iteration, polishes geometry and PBR materials in headless Blender, and renders studio 2×2 Cycles sheets — all **100% CPU-only** with live WebSocket streaming in a Three.js dashboard.

![Dashboard 3D preview: orbiting the excavator, opening the cab door, toggling headlights, and moving the boom, arm and bucket](dashboard-demo.gif)

## Architecture: 3 Ways to Power Generation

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

## Explore the Documentation

<div class="grid cards" markdown>

-   :material-rocket-launch:{ .lg .middle } **Getting Started**

    ---

    30-second Docker Quickstart, native install, first generation, and output files (`model.glb`, `rig.json`, CAD exports).

    [:octicons-arrow-right-24: Quickstart](getting-started.md)

-   :material-connection:{ .lg .middle } **Subscriptions & `connect`**

    ---

    Run with zero API credits using `codex`, `claude`, or `agent` locally, or let friends help drain your queue over `ngrok`.

    [:octicons-arrow-right-24: Subscription & Worker Guide](subscriptions-and-connect.md)

-   :material-view-dashboard:{ .lg .middle } **Job Pool & Dashboard**

    ---

    Upload 30+ images as `paused`, survive container restarts, auto-pause on `429`, and rig models live in Three.js.

    [:octicons-arrow-right-24: Pool & Dashboard Guide](job-pool-and-dashboard.md)

-   :material-lightbulb-on:{ .lg .middle } **Recipes & Q&A**

    ---

    Copy-pasteable configurations from simple single-image runs to multi-friend, multi-provider setups and troubleshooting.

    [:octicons-arrow-right-24: Recipes & Q&A](recipes-and-qa.md)

-   :material-api:{ .lg .middle } **API & WebSocket Reference**

    ---

    Every HTTP endpoint, `POST /jobs` form field, `WS /ws` event, `WS /ws/worker` protocol message, and bridge route.

    [:octicons-arrow-right-24: API Reference](api-reference.md)

-   :material-cog:{ .lg .middle } **Configuration & AI Agents**

    ---

    Canonical `SCULTA_GEN_*` environment variables, plus machine-readable guides and [`llms.txt`](llms.txt) for coding agents.

    [:octicons-arrow-right-24: Configuration](configuration.md) · [:octicons-arrow-right-24: AI Agents](agents.md)

</div>
