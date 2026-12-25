# Subscriptions & Distributed `connect`

Instead of spending pay-per-token API credits, you can power `sculta-gen` with your existing **Codex**, **Claude Code**, or **Cursor Agent** CLI subscriptions — either locally or pooled across friends over `ngrok`.

All three modes share `cli_backends.py`: multimodal images are unpacked to a private temp directory and deleted in `finally`, stdout deltas stream live into `job.log` and `/dashboard`, and subscription quota messages are parsed as rate limits with `Retry-After` extraction.

| Supported CLI | Flag / model name | Aliases | Override env var |
|---|---|---|---|
| OpenAI Codex CLI | `codex` | `codex` | `SCULTA_GEN_CODEX_BIN` |
| Claude Code CLI | `claude` | `claude`, `claude-code` | `SCULTA_GEN_CLAUDE_BIN` |
| Cursor Agent CLI | `agent` | `agent`, `cursor-agent`, `grok` | `SCULTA_GEN_AGENT_BIN` |

## Mode A: Local Host Bridge (Docker)

Docker containers cannot read your macOS Keychain or host OAuth session — and you should never mount secrets into a container. Run `sculta-gen bridge` on your host instead:

```bash
# 1) On your host (macOS / Linux) with codex, claude, or agent already logged in
pip install git+https://github.com/matrunchyk/sculta-gen.git@v0.11.1
sculta-gen bridge --host 127.0.0.1 --port 8765 --default-backend codex

# 2) Run the Docker container without API keys
docker run -d --name sculta-gen -p 8000:8000 \
  -v sculta-jobs:/data \
  -e SCULTA_GEN_OPENAI_BASE_URL=http://host.docker.internal:8765/v1 \
  -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
  matrunchyk/sculta-gen:latest --serve --dashboard
```

In `/dashboard` (or `POST /jobs`), select:

- **Provider:** `openai-compat`
- **Model:** `codex`, `claude`, `agent`, or `codex/<model>` (e.g. `claude/sonnet`)

!!! tip "Optional bearer token on the bridge"
    If Docker Desktop cannot reach `127.0.0.1:8765`, bind to `0.0.0.0` **with a token**:

    ```bash
    export SCULTA_GEN_BRIDGE_TOKEN="$(openssl rand -hex 24)"
    sculta-gen bridge --host 0.0.0.0 --port 8765 --token "$SCULTA_GEN_BRIDGE_TOKEN" --default-backend codex
    ```

    Then pass `-e SCULTA_GEN_BRIDGE_TOKEN="$SCULTA_GEN_BRIDGE_TOKEN"` to the Docker container.

### Bridge flags

| Flag | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8765` | Bind port |
| `--token` | `$SCULTA_GEN_BRIDGE_TOKEN` | Optional Bearer token for `/v1/*` |
| `--default-backend` | `codex` | Backend used when `model` omits a prefix |
| `--concurrency` | `1` | Max concurrent CLI calls |
| `--timeout` | `1800` | Per-request timeout in seconds |

## Mode B: Native `--provider cli`

When running `sculta-gen` directly on your host (no Docker), skip the HTTP bridge and invoke the CLI directly:

```bash
sculta-gen photo.png --provider cli --model codex --iters 3 --out ./out
```

You can also use `--provider cli --model claude` or `--provider cli --model agent`, or pass `provider=cli` in `--serve` mode when running the server natively.

## Mode C: Friend-Assisted Distributed Workers (`sculta-gen connect`)

Want friends to help drain your queue using their subscriptions? **You** expose only your `sculta-gen` server (via `ngrok`, Cloudflare Tunnel, or Tailscale) protected by `SCULTA_GEN_AUTH_TOKEN`. Friends run **one outbound command** — they do **not** need Docker, Blender, or `sculta`.

All CAD compilation, lint checks, Blender rendering, and output storage stay **on your machine**.

```mermaid
sequenceDiagram
  participant S as Your sculta-gen Server
  participant F1 as Friend 1 (codex)
  participant F2 as Friend 2 (claude)

  F1->>S: WS /ws/worker (Authorization: Bearer ...)
  F2->>S: WS /ws/worker (Authorization: Bearer ...)
  S->>F1: llm_request (images + CAD prompt)
  F1-->>S: llm_chunk (live stream to /dashboard)
  F1-->>S: llm_error (429 rate limit, Retry-After)
  Note over S,F1: ONLY Friend 1 enters cooldown (default 900s)
  S->>F2: failover llm_request
  F2-->>S: llm_chunk ... llm_result
  Note over S: Local sculta compile + lint + Blender + rig.json
```

### 1. Host setup (you)

```bash
export SCULTA_GEN_AUTH_TOKEN="$(openssl rand -hex 24)"
echo "Share this token privately with friends: $SCULTA_GEN_AUTH_TOKEN"

docker run -d --name sculta-gen -p 8000:8000 \
  -v "$PWD/data:/data" \
  -e SCULTA_GEN_AUTH_TOKEN="$SCULTA_GEN_AUTH_TOKEN" \
  -e SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true \
  -e SCULTA_GEN_WORKERS=3 \
  -e SCULTA_GEN_BLENDER_CONCURRENCY=1 \
  matrunchyk/sculta-gen:latest --serve --dashboard

ngrok http 8000
```

### 2. Friend setup (no Docker, no Blender, no `sculta`)

```bash
pip install git+https://github.com/matrunchyk/sculta-gen.git@v0.11.1

sculta-gen connect \
  --server https://<your-tunnel-url> \
  --token <SCULTA_GEN_AUTH_TOKEN> \
  --backend codex \
  --name friend-mac
```

### 3. Queue jobs for connected workers

In `/dashboard` (or `POST /jobs`):

- **Provider:** `worker`
- **Model:** `auto` (any healthy worker), or pin a backend such as `codex`, `claude`, `agent`, or `codex/<model>`.

If you want to upload images **before** friends connect, check **Add paused (to pool)** (or pass `paused=true`).

## Routing, Failover & Quota Isolation

### Least-loaded routing

When multiple workers match the requested backend (or `model=auto`), `WorkerRegistry` picks the healthy worker with the lowest active load (tie-breaking on longest idle time).

### Per-worker `429` cooldown isolation

When Worker A hits a subscription rate limit (`429`, `5-hour limit`, `weekly limit`, etc.):

1. **Only Worker A** enters cooldown (for `Retry-After` seconds, or default **900 s / 15 min**).
2. The server immediately retries the request on another healthy matching worker (failover).
3. If a worker disconnects mid-request, the server also fails over automatically.
4. Only when **zero** healthy matching workers remain does the server raise `RateLimitError`, which triggers `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT` to pause the queue and return the job to `paused` without losing its image.

### One friend with multiple subscriptions: separate processes win

!!! important "Best practice for independent quotas"
    `sculta-gen connect` tracks cooldown **per connected worker session**.

    - `--backends codex,claude --concurrency 2` creates **one** worker session. If `codex` returns `429`, that entire worker session goes into cooldown — temporarily pausing its `claude` backend too.
    - Running **two separate processes** gives each subscription its own isolated session and cooldown timer:

    ```bash
    # Terminal 1
    sculta-gen connect --server https://<url> --token <tok> --backend codex --name alice-codex

    # Terminal 2
    sculta-gen connect --server https://<url> --token <tok> --backend claude --name alice-claude
    ```

### `connect` flags

| Flag | Default | Description |
|---|---|---|
| `--server` | `$SCULTA_GEN_SERVER_URL` | Remote `sculta-gen` HTTP(S) URL (converted to `ws://` / `wss://`) |
| `--token` | `$SCULTA_GEN_AUTH_TOKEN` | Server auth token (sent via `Authorization: Bearer`, never logged) |
| `--backend` | `auto` | `auto` (detect all installed CLIs), `codex`, `claude`, or `agent` |
| `--backends` | — | Comma-separated list, e.g. `codex,claude` |
| `--name` | hostname | Friendly worker label shown in `/dashboard` |
| `--model` | — | Optional default model passed to the CLI backend |
| `--concurrency` | `1` | Max concurrent LLM calls on this worker |
| `--timeout` | `1800` | Per-request CLI timeout in seconds |
| `--heartbeat` | `20` | WebSocket ping interval in seconds |

If authentication fails (HTTP `401`/`403` or WebSocket close `1008`), `sculta-gen connect` fails fast with **exit code `2`** instead of looping forever.
