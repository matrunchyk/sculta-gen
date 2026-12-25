# Recipes & Q&A

Practical, copy-pasteable setups ranging from a single quick render to a multi-friend, multi-subscription pool over `ngrok` — plus answers to the most common configuration and troubleshooting questions.

---

## Simple Setups

??? question "How do I generate one 3D model quickly with an API key?"
    Use the one-shot Docker command (no server or dashboard needed):

    ```bash
    docker run --rm \
      -v "$PWD:/work" \
      -e OPENAI_API_KEY="$OPENAI_API_KEY" \
      matrunchyk/sculta-gen:latest /work/chair.png \
      --provider openai \
      --model gpt-5 \
      --iters 3 \
      --out /work/out
    ```

    Swap `--provider anthropic` (`ANTHROPIC_API_KEY`) or `--provider gemini` (`GEMINI_API_KEY`) as preferred.

??? question "How do I also export STL, STEP, 3MF, OBJ, USDZ, or a 3-view SVG blueprint?"
    Add `--export` with a comma-separated list in CLI mode:

    ```bash
    docker run --rm \
      -v "$PWD:/work" \
      -e OPENAI_API_KEY="$OPENAI_API_KEY" \
      matrunchyk/sculta-gen:latest /work/bracket.png \
      --provider openai --model gpt-5 \
      --export stl,step,3mf,svg \
      --out /work/out
    ```

    In server mode, every completed job exposes cached on-demand downloads at `GET /jobs/{id}/export/{fmt}` (`stl`, `step`, `3mf`, `usdz`, `obj`) and `GET /jobs/{id}/blueprint.svg`.

---

## Local Zero-API-Cost Subscriptions

??? question "How do I run Docker on macOS (e.g. Mac M4) using my Codex or Claude Code subscription instead of API credits?"
    Run `sculta-gen bridge` on your Mac (where the CLI is already logged in) and point the Docker container at `host.docker.internal:8765/v1`. No OAuth tokens or macOS Keychain ever enter Docker.

    ```bash
    # Terminal 1 (on your Mac)
    pip install git+https://github.com/matrunchyk/sculta-gen.git@v0.11.1
    sculta-gen bridge --host 127.0.0.1 --port 8765 --default-backend codex

    # Terminal 2 (Docker server without API keys)
    docker run -d --name sculta-gen -p 8000:8000 \
      -v "$PWD/data:/data" \
      -e SCULTA_GEN_OPENAI_BASE_URL=http://host.docker.internal:8765/v1 \
      -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
      matrunchyk/sculta-gen:latest --serve --dashboard
    ```

    In `/dashboard`, select provider **`openai-compat`** and model **`codex`** (or `claude`, `agent`, `codex/<model>`, `claude/sonnet`).

??? question "Can I skip Docker and call my CLI subscription directly?"
    Yes — if you have `sculta` (and optionally `blender`) installed natively, use `--provider cli`:

    ```bash
    sculta-gen drone.png --provider cli --model codex --iters 3 --out ./out
    ```

    No HTTP bridge is needed in native CLI mode.

??? question "Which CLI subscriptions are supported and what are the aliases?"
    - **OpenAI Codex CLI:** `codex` (override path with `SCULTA_GEN_CODEX_BIN`)
    - **Claude Code CLI:** `claude` or `claude-code` (override path with `SCULTA_GEN_CLAUDE_BIN`)
    - **Cursor Agent CLI:** `agent`, `cursor-agent`, or `grok` (override path with `SCULTA_GEN_AGENT_BIN`)

---

## Batch Pool (30+ Images)

??? question "How do I upload 30+ images at once and process them later (or pause/resume anytime)?"
    Use the built-in persistent `paused` pool — no bash loop needed:

    1. Open `/dashboard` → **+ New Job**.
    2. Select all 30+ images in the file picker.
    3. Check **Add paused (to pool)**.
    4. Start single jobs with **Resume**, or drain the whole pool with **Resume all**.

    Via API, pass `-F paused=true` to `POST /jobs`, then call `POST /jobs/resume-all` when ready:

    ```bash
    for img in ./concepts/*.png; do
      curl -fsS -X POST "http://localhost:8000/jobs" \
        -H "Authorization: Bearer $SCULTA_GEN_AUTH_TOKEN" \
        -F "image=@$img" \
        -F provider=worker \
        -F model=auto \
        -F iters=3 \
        -F paused=true >/dev/null
    done

    curl -X POST -H "Authorization: Bearer $SCULTA_GEN_AUTH_TOKEN" http://localhost:8000/jobs/resume-all
    ```

??? question "Will I lose my queue if I update or restart the Docker container?"
    No — as long as `/data` is mounted as a persistent volume (`-v ./data:/data` or `-v sculta-jobs:/data`).

    Every `paused` and `queued` job persists its image and non-secret parameters in `request.json` under `SCULTA_GEN_JOBS_DIR/<job_id>/`. When the new container boots, the queue reloads automatically.

??? question "How should I tune `SCULTA_GEN_WORKERS` vs `SCULTA_GEN_BLENDER_CONCURRENCY`?"
    Keep them decoupled:

    - **`SCULTA_GEN_WORKERS`** controls how many jobs run the **LLM + CAD compile** loop in parallel (set to `3` or `4` when multiple API keys or friends are helping).
    - **`SCULTA_GEN_BLENDER_CONCURRENCY`** caps simultaneous **headless Blender Cycles** processes (default `1`). Keeping it at `1` prevents CPU thrashing and RAM spikes on laptops/mini-PCs even when 4 LLM jobs run concurrently.

---

## Multi-Provider & Multi-Friend Distributed Setups

??? question "One friend has BOTH Codex and Claude subscriptions — `--backends codex,claude` vs two separate processes?"
    Both work, but **two separate processes are strongly recommended**:

    - **Single process (`--backends codex,claude --concurrency 2`):** simpler to start, but registers **one** worker session. If `codex` hits a `429`, that whole worker session goes into cooldown — temporarily pausing its `claude` backend too.
    - **Two separate processes (recommended):** each subscription gets its own worker session and independent cooldown timer. If Codex hits its 5-hour limit, Claude keeps draining jobs immediately.

    ```bash
    # Terminal 1 — Codex quota isolated
    sculta-gen connect --server https://<url> --token <tok> --backend codex --name alice-codex

    # Terminal 2 — Claude quota isolated
    sculta-gen connect --server https://<url> --token <tok> --backend claude --name alice-claude
    ```

??? question "How do multiple friends help drain my queue at the same time over `ngrok`?"
    **You (host)** run the single `sculta-gen` server with `SCULTA_GEN_AUTH_TOKEN`, raise `SCULTA_GEN_WORKERS`, keep `SCULTA_GEN_BLENDER_CONCURRENCY=1`, and expose port `8000` with `ngrok` (or Cloudflare Tunnel / Tailscale):

    ```bash
    export SCULTA_GEN_AUTH_TOKEN="$(openssl rand -hex 24)"

    docker run -d --name sculta-gen -p 8000:8000 \
      -v "$PWD/data:/data" \
      -e SCULTA_GEN_AUTH_TOKEN="$SCULTA_GEN_AUTH_TOKEN" \
      -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
      -e SCULTA_GEN_WORKERS=4 \
      -e SCULTA_GEN_BLENDER_CONCURRENCY=1 \
      matrunchyk/sculta-gen:latest --serve --dashboard

    ngrok http 8000
    ```

    **Each friend** only needs Python 3.10+ and their own logged-in CLI (no Docker, no Blender, no `sculta`), connecting with a unique `--name`:

    ```bash
    # Friend 1
    pip install git+https://github.com/matrunchyk/sculta-gen.git@v0.11.1
    sculta-gen connect --server https://<your-ngrok> --token <tok> --backend codex --name bob-codex

    # Friend 2
    sculta-gen connect --server https://<your-ngrok> --token <tok> --backend claude --name carol-claude

    # Friend 3 (auto-detect installed CLIs)
    sculta-gen connect --server https://<your-ngrok> --token <tok> --backend auto --name dave-auto
    ```

    All friends appear live in the **Workers** strip inside `/dashboard`. Requests are balanced across the least-loaded healthy worker, with automatic failover on `429` or disconnect.

??? question "What `provider` and `model` should I pick when creating jobs for friends?"
    Set **`provider=worker`** and choose `model` based on how strict you want routing:

    | `model` value | Routing behavior |
    |---|---|
    | `auto` (or `worker` / blank) | Any healthy connected worker, regardless of CLI backend |
    | `codex` / `claude` / `agent` | Any healthy worker exposing that backend |
    | `codex/<model>` / `claude/<model>` | Only workers exposing that backend, passing `<model>` to the CLI |
    | `auto/<model>` | Any healthy worker, passing `<model>` through |

??? question "Can I mix my own local subscription (or API key) with friends' workers?"
    Yes! Because `provider` is stored **per job**, you can queue some jobs with `provider=worker` (`model=auto`), some with `provider=openai-compat` (`model=codex`, hitting your local `sculta-gen bridge`), and others with `provider=openai` or `provider=anthropic` — all inside the same `/dashboard` pool.

    You can even run `sculta-gen connect` on your own host machine alongside your friends so **every** `provider=worker` job pools your machine and theirs seamlessly.

??? question "Can I use Cloudflare Tunnel or Tailscale instead of `ngrok`?"
    Yes — `sculta-gen connect` works with any HTTPS or HTTP endpoint that supports WebSockets (`wss://` / `ws://`). Just pass `--server https://sculta.example.com` (Cloudflare Tunnel) or `--server http://100.x.y.z:8000` (Tailscale).

---

## Local Open-Weight Models

??? question "How do I connect Ollama, LM Studio, or vLLM?"
    Point `SCULTA_GEN_OPENAI_BASE_URL` at any OpenAI-compatible vision endpoint and select **`provider=openai-compat`**:

    ```bash
    docker run -d --name sculta-gen -p 8000:8000 \
      -v "$PWD/data:/data" \
      -e SCULTA_GEN_OPENAI_BASE_URL=http://host.docker.internal:11434/v1 \
      matrunchyk/sculta-gen:latest --serve --dashboard
    ```

    Create a job with `provider=openai-compat` and `model=<your-vision-model>`. You can also override `base_url` per job via `POST /jobs -F base_url=...`.

---

## Security & `ngrok`

??? question "What is protected when I set `SCULTA_GEN_AUTH_TOKEN`?"
    Every mutation, listing, download, and WebSocket endpoint is protected using constant-time `hmac.compare_digest` checks:

    - **Protected:** `/jobs*`, `/queue*`, `/workers*`, `WS /ws`, `WS /ws/worker` (accepts `Authorization: Bearer <token>`, `X-API-Key: <token>`, or `?token=<token>`).
    - **Public (zero secrets exposed):** `GET /health` (reports `auth_required: true`) and `GET /dashboard*` HTML pages.

??? question "How do I log into `/dashboard` when auth is enabled?"
    Open `/dashboard` normally — the UI detects `auth_required: true` and shows a token modal. The token is stored **only in your browser's `localStorage`** and attached automatically to REST calls, downloads, 3D GLB/image loads, and `WS /ws`. You can clear it anytime under **Settings**.

??? question "Are API keys or tokens ever saved in job folders or exposed to generated `build.py` scripts?"
    No. `request.json`, `job.json`, and `queue_state.json` never store API keys, `SCULTA_GEN_AUTH_TOKEN`, `SCULTA_GEN_BRIDGE_TOKEN`, or URL userinfo. Both `build.py` (`python -I`) and `blender_post.py` run with stripped environments containing zero host secrets.

---

## Troubleshooting FAQ

??? question "Docker Desktop cannot reach my local `sculta-gen bridge` at `host.docker.internal:8765`"
    By default, `sculta-gen bridge` binds to `127.0.0.1`. On some Docker Desktop / Linux setups, container traffic arrives on the bridge interface instead of loopback.

    Bind to `0.0.0.0` **with a bearer token** and pass that same token to the container:

    ```bash
    export SCULTA_GEN_BRIDGE_TOKEN="$(openssl rand -hex 24)"
    sculta-gen bridge --host 0.0.0.0 --port 8765 --token "$SCULTA_GEN_BRIDGE_TOKEN" --default-backend codex
    ```

    On native Linux Docker Engine, also add `--add-host=host.docker.internal:host-gateway` to `docker run`.

??? question "`sculta-gen connect` immediately exits with code `2`"
    Exit code `2` means authentication was rejected (HTTP `401`/`403` or WebSocket close `1008`). Verify that `--token` (or `$SCULTA_GEN_AUTH_TOKEN`) matches the server's `SCULTA_GEN_AUTH_TOKEN` exactly, with no extra whitespace or trailing newline.

??? question "`POST /jobs` with `provider=worker` returns `400` before my friends connect"
    If no remote worker is currently online, immediate `provider=worker` jobs are rejected so they do not hang. Either have at least one friend connect first, **or** upload the job with **`paused=true`** (check **Add paused (to pool)** in `/dashboard`) and resume the pool once friends are online.

??? question "My queue paused automatically after a `429` rate limit — what do I do?"
    1. For `provider=worker`, wait for the affected worker's cooldown to expire (default `900 s` / 15 min, or the parsed `Retry-After` interval) — visible live in the **Workers** strip.
    2. The rate-limited job was safely returned to `paused` with its image intact.
    3. Click **Resume all** and **Resume queue** in `/dashboard` (or call `POST /jobs/resume-all` and `POST /queue/resume`).

    To disable automatic pausing, set `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=false`.

??? question "Headless Blender is using too much RAM or timing out on complex meshes"
    Tune the three Blender environment variables:

    - `SCULTA_GEN_BLENDER_CONCURRENCY=1` (keep at `1` so only one Blender process renders at a time).
    - `SCULTA_GEN_BLENDER_THREADS=4` (cap Cycles CPU threads to leave headroom for the OS and parallel workers).
    - `SCULTA_GEN_BLENDER_TIMEOUT=300` (raise from the `120 s` default for high-part-count assemblies).

    To skip Blender entirely for ultra-fast prototyping, pass `--no-postprocess` (CLI) or `postprocess=false` (`POST /jobs`).
