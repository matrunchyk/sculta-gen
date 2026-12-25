# API & WebSocket Reference

When `SCULTA_GEN_AUTH_TOKEN` is set on the server, pass the token on every **Protected** route using one of:

- `Authorization: Bearer <token>`
- `X-API-Key: <token>`
- `?token=<token>` (useful for browser downloads and WebSockets)

Public routes (`GET /health`, `GET /dashboard*`) never expose secrets.

## Server HTTP Endpoints

| Endpoint | Auth | Description |
|---|---|---|
| `GET /health` | Public | Versions, configured providers, `auth_required`, `workers_online`, `workers_healthy`, `worker_backends`, queue pause state and counts |
| `GET /workers` | Protected | Connected reverse-bridge workers, backends, active/completed/failed/rate-limit counters, cooldown timers |
| `GET /queue` | Protected | Global queue pause state, reason, pending count, status counts |
| `POST /queue/pause` | Protected | Pause dispatching queued jobs (optional JSON `{"reason": "..."}` or `?reason=...`) |
| `POST /queue/resume` | Protected | Resume dispatching queued jobs |
| `POST /jobs` | Protected | Create a job (`202 Accepted`, multipart form — see below) |
| `GET /jobs` | Protected | List recent jobs |
| `GET /jobs/{id}` | Protected | Status, stage, metrics, connectivity, lint, post-process stats, file URLs |
| `POST /jobs/{id}/pause` | Protected | Pause a `queued` job (`409` if already running/finished) |
| `POST /jobs/{id}/resume` | Protected | Resume a `paused` job into the queue |
| `POST /jobs/resume-all` | Protected | Bulk resume all `paused` jobs in creation order |
| `POST /jobs/pause-all` | Protected | Bulk pause all `queued` jobs |
| `GET /jobs/{id}/files/{filename}` | Protected | `model.glb`, `model_raw.glb`, `rig.json`, `build.py`, `model.sculta`, `preview_sheet.png`, `metrics.json`, `input_normalized.png`, `lint.json` |
| `GET /jobs/{id}/export/{fmt}` | Protected | Cached on-demand export: `stl`, `step`, `3mf`, `usdz`, `obj` |
| `GET /jobs/{id}/blueprint.svg` | Protected | 3-view orthographic SVG blueprint with bore callouts |
| `GET /jobs/{id}/build.py` | Protected | Parametric Python CAD source (`404` for raw `.sculta` jobs) |
| `GET /jobs/{id}/log` | Protected | Plain-text `job.log` tail (last 256 KiB) |
| `GET /jobs/{id}/iterations` | Protected | Per-iteration sheets, heroes, eval stats, repair counts |
| `GET /jobs/{id}/iterations/{filename}` | Protected | `vN_sheet.png`, `vN_hero.png`, `vN_eval.json` |
| `GET /dashboard`, `/dashboard/jobs/{id}`, `/dashboard/settings` | Public HTML | Three.js web UI (prompts for token when `auth_required` is `true`) |

## `POST /jobs` Multipart Fields

| Field | Default | Description |
|---|---|---|
| `image` | *(required)* | Input image file (PNG / JPG / WebP) |
| `provider` | *(required)* | `openai`, `anthropic`, `gemini`, `openai-compat`, `cli`, or `worker` |
| `model` | *(required)* | Model name (e.g. `gpt-5`, `claude-opus-5-6`, `codex`, `auto`, `codex/<model>`) |
| `iters` | `3` | Generation iterations |
| `prompt` | `""` | Optional text hint about the object |
| `input_mode` | `auto` | `auto`, `single`, or `multiview` |
| `effort` | `""` | Reasoning effort (`reasoning_effort`, `output_config.effort`, or `thinkingLevel` / `thinkingBudget`) |
| `max_tokens` | `0` | Max output tokens per call (`0` = provider default) |
| `max_repairs` | `3` | Syntax auto-repair attempts per iteration |
| `max_image_size` | `1600` | Long-edge normalization size in pixels |
| `builder_mode` | `python` | `python` (parametric `build.py`) or `sculta` (raw `.sculta`) |
| `postprocess` | `true` | Enable headless Blender PBR polish & Cycles 2×2 render |
| `lint_profile` | `""` | `general`, `mechanical`, `print`, `visual` (alias: `prop`, `asset`; empty = `$SCULTA_GEN_LINT_PROFILE`) |
| `paused` | `false` | `true` stores the job as `paused` in the pool (also allows `provider=worker` before workers connect) |
| `base_url` | `""` | Optional per-job OpenAI-compatible base URL for `provider=openai-compat` |

## WebSocket Endpoints

### `WS /ws` (Live Dashboard & Clients)

Optional query filter: `?job_id=<id>` (filters events to a single job). When auth is enabled, pass `?token=<token>` or header.

Events emitted:

- `hello` — initial connection snapshot
- `job_update` — status, stage, progress, and metrics changes
- `job_log` — streaming log lines (including live LLM output chunks)
- `queue_update` — pause state and status counts
- `workers_update` — connected worker list, load, and cooldown changes

### `WS /ws/worker` (Outbound Pull-Worker Protocol)

Used by `sculta-gen connect`. Auth token is sent via `Authorization: Bearer <token>` (closes with `1008` or rejects HTTP handshake with `401`/`403` on mismatch).

Message types: `register`, `llm_request`, `llm_chunk`, `llm_result`, `llm_error`, `llm_cancel`, `ping` / `pong`.

## Local Bridge HTTP Endpoints (`sculta-gen bridge`)

When `--token` or `SCULTA_GEN_BRIDGE_TOKEN` is set, `/v1/*` requires `Authorization: Bearer <token>`.

| Endpoint | Auth | Description |
|---|---|---|
| `GET /health` | Public | Bridge status, version, `default_backend`, `concurrency`, `auth_required`, detected backends |
| `GET /v1/models` | Protected | Available CLI backends (`codex`, `claude`, `agent`) in OpenAI model list format |
| `POST /v1/chat/completions` | Protected | OpenAI-compatible chat completions (supports JSON and SSE streaming, multimodal images, returns HTTP `429` with `Retry-After` on quota limits) |
