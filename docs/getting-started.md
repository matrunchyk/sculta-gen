# Getting Started

Run `sculta-gen` with Docker (everything pre-installed, multi-arch `amd64` + `arm64`) or install it natively on macOS/Linux.

## 30-Second Docker Quickstart

Start the server with the Three.js web dashboard enabled:

```bash
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:latest --serve --dashboard
```

Open **[http://localhost:8000/dashboard](http://localhost:8000/dashboard)**, drop a reference image, and click **Create**.

!!! tip "Use another provider or no API key at all"
    Pass `-e ANTHROPIC_API_KEY="..."` or `-e GEMINI_API_KEY="..."` for other cloud APIs — or skip API keys completely with your own CLI subscription via [`sculta-gen bridge`](subscriptions-and-connect.md#mode-a-local-host-bridge-docker).

### Docker Compose

```yaml
services:
  sculta-gen:
    image: matrunchyk/sculta-gen:latest
    command: ["--serve", "--host", "0.0.0.0", "--port", "8000", "--jobs-dir", "/data/jobs"]
    ports:
      - "8000:8000"
    volumes:
      - ./data:/data
    environment:
      OPENAI_API_KEY: ${OPENAI_API_KEY:-}
      ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY:-}
      GEMINI_API_KEY: ${GEMINI_API_KEY:-}
      SCULTA_GEN_DASHBOARD: "1"
    restart: unless-stopped
```

## Native Installation (macOS / Linux)

Python 3.10+ (3.12 recommended):

```bash
pip install git+https://github.com/matrunchyk/sculta-gen.git@v0.11.1
```

Requirements depend on what you want to do on that machine:

| Role | Required on host |
|---|---|
| Remote worker (`sculta-gen connect`) | Python 3.10+ and an authenticated CLI (`codex`, `claude`, or `agent`) |
| Local HTTP bridge (`sculta-gen bridge`) | Python 3.10+ and an authenticated CLI (`codex`, `claude`, or `agent`) |
| Full local CAD generation / server | Python 3.10+, `sculta` CLI (`0.5.1`), and optional `blender` (`4.2+`) for PBR polish & Cycles renders |

Check what is available:

```bash
sculta-gen --version
sculta-gen --help
```

## Your First Generation

=== "Web Dashboard"

    1. Open [http://localhost:8000/dashboard](http://localhost:8000/dashboard).
    2. Click **+ New Job**.
    3. Upload one image (single 3D view or multi-view collage).
    4. Choose a provider and model (for example `openai` / `gpt-5` or `openai-compat` / `codex`).
    5. Watch iterations stream live over WebSocket, then inspect **Input vs Render**, **3D Preview**, and **Iterations**.

=== "HTTP API (curl)"

    ```bash
    curl -X POST http://localhost:8000/jobs \
      -F image=@excavator.png \
      -F provider=openai \
      -F model=gpt-5 \
      -F iters=3 \
      -F prompt="yellow tracked excavator with hinged cab door"
    ```

    Poll `GET /jobs/{id}` or subscribe to `WS /ws?job_id={id}` for real-time progress.

=== "One-Shot CLI (Docker)"

    ```bash
    docker run --rm \
      -v "$PWD:/work" \
      -e OPENAI_API_KEY="$OPENAI_API_KEY" \
      matrunchyk/sculta-gen:latest /work/excavator.png \
      --provider openai \
      --model gpt-5 \
      --iters 3 \
      --export stl,step,svg \
      --out /work/out
    ```

=== "One-Shot CLI (Native)"

    ```bash
    sculta-gen excavator.png \
      --provider cli \
      --model codex \
      --iters 3 \
      --export stl,step,svg \
      --out ./out
    ```

## Output Files

Every completed job writes a self-contained folder under `SCULTA_GEN_JOBS_DIR/<job_id>/` (or `--out` in CLI mode):

| File | Description |
|---|---|
| `model.glb` | Final PBR-polished, rigged glTF binary (or raw `sculta` export if `--no-postprocess` / no Blender) |
| `model_raw.glb` | Pre-Blender glTF straight from `sculta convert --repair` |
| `rig.json` | Three.js articulation manifest (pivots, hinge/slide/spin axes in Y-up, emissive lights, `paint_*` materials) |
| `build.py` | Editable parametric Python CAD source generated via `sculta_dsl` |
| `model.sculta` | Compiled CSG/parametric script fed to `sculta 0.5.1` |
| `preview_sheet.png` | Studio 2×2 Cycles render sheet (or raw `sculta` preview when Blender is skipped) |
| `metrics.json` | Token usage, USD cost estimate, timing, connectivity, and lint summary |
| `lint.json` | Structured `sculta lint --scene --json` output |
| `input_normalized.png` | Normalized reference image used in VLM prompts |
| `iterations/vN_sheet.png`, `vN_hero.png`, `vN_eval.json` | Per-iteration visual sheets and stats |

On-demand CAD & 3D-print exports are available via `--export stl,step,3mf,usdz,obj,svg` (CLI) or `GET /jobs/{id}/export/{fmt}` and `GET /jobs/{id}/blueprint.svg` (HTTP API).
