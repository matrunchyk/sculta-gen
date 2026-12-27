# AGENTS.md — `sculta-gen`

Architecture, invariants, and workflow guide for coding agents working on `sculta-gen`.

## Architecture Overview
- `sculta_gen/env.py` — `SCULTA_GEN_*` env lookup (`env_get`). (`SCULTA_BIN`, `SCULTA_REPO`, `SCULTA_REF`, and `SCULTA_MAX_FACES` belong to upstream `sculta`.)
- `sculta_gen/cli.py` — CLI entry point (`sculta-gen`): one-shot generation, `--serve` (`--dashboard`, `--auth-token`), `sculta-gen bridge`, and `sculta-gen connect`.
- `sculta_gen/cli_backends.py` — shared headless CLI subscription runner (`codex`, `claude`, `agent`), temp-dir multimodal image unpacking (cleaned in `finally`), streaming deltas, `cancel_event` subprocess abort, and `CLIRateLimitError` detection with `retry_after` parsing.
- `sculta_gen/bridge.py` — local OpenAI-compatible HTTP bridge (`GET /health`, `GET /v1/models`, `POST /v1/chat/completions` SSE + JSON + HTTP 429 `Retry-After` + optional Bearer token).
- `sculta_gen/worker_pool.py` — thread-safe server-side `WorkerRegistry` for `WS /ws/worker`: tracks connected workers, backends, active/concurrency slots, completed/failed/rate-limit stats, per-worker cooldowns, least-loaded routing, streaming `llm_chunk` callbacks, `llm_cancel`, disconnect failover, and per-worker 429 failover.
- `sculta_gen/worker_client.py` — outbound pull-worker client (`sculta-gen connect`), `build_worker_ws_url`, `resolve_worker_backends`, exponential-backoff reconnect, ping/pong heartbeat, `Authorization: Bearer` header auth (fails fast with exit code `2` on HTTP 401/403 or WS close `1008`), secret scrubbing, and instant shutdown via `stop_event`.
- `sculta_gen/providers/` — core cloud API providers (`PROVIDERS = openai, anthropic, gemini`) and `EXTRA_PROVIDERS = openai-compat, cli, worker`. `WorkerProvider` dispatches via the server's `WorkerRegistry` passed in `GenOptions.extra["worker_registry"]`.
- `sculta_gen/pipeline.py` — multi-iteration VLM loop: parametric `build.py` → `sculta` compile → `connectivity.py` + `sculta lint --scene --json --profile <profile>` → Blender post-process & Cycles 2×2 studio render → `rig.py`.
- `sculta_gen/builder.py` + `sculta_gen/assets/sculta_dsl.py` — sandboxed parametric Python runner (`python -I`, stripped env with zero secrets, timeout `$SCULTA_GEN_BUILD_TIMEOUT_S` default 15 s, `.sculta` output cap `$SCULTA_GEN_MAX_SCULTA_MB` default 4).
- `sculta_gen/sculta_runner.py` — wraps Rust `sculta` binary (`eval`, `lint`, `convert --repair`, `export`, `draw --callouts`).
- `sculta_gen/connectivity.py` — numpy world-space connected-component analyzer (Sculta Z-up) feeding floating-part reports back to the LLM.
- `sculta_gen/postprocess.py` + `sculta_gen/assets/blender_post.py` — native GLB preparation in `delivery.py`, non-destructive recovery in `recovery.py`, Blender Cycles CPU preview (guarded by `SCULTA_GEN_BLENDER_CONCURRENCY`; Cycles studio render can be turned off with `SCULTA_GEN_BLENDER_RENDER`).
- `sculta_gen/rig.py` — Z-up → glTF Y-up `rig.json` + `extras.game` / `extras.tags` (preserving `extras.sculta`).
- `sculta_gen/server.py` + `sculta_gen/assets/dashboard.html` — FastAPI HTTP + pure WebSocket (`WS /ws`, `WS /ws/worker`) service, persistent paused/queued pool, optional `SCULTA_GEN_AUTH_TOKEN` middleware, and 3-page Three.js dashboard with live Workers strip and token prompt.

## Critical Rules & Invariants
1. **Never log, print, persist, or commit secrets/tokens/keys.** Use `hmac.compare_digest` for all token comparisons. Register CLI-supplied secrets (e.g. `--auth-token`) with `register_runtime_secret()`. Never write tokens or URL userinfo into `request.json`, `job.json`, or `queue_state.json`. The `build.py` and `blender_post.py` subprocesses must always receive stripped environments.
2. **Optional auth semantics:** when `SCULTA_GEN_AUTH_TOKEN` is unset/empty, keep open localhost behavior. When set, protect `/jobs*`, `/queue*`, `/workers*`, `/ws`, and `/ws/worker` (accept `Authorization: Bearer`, `X-API-Key`, or `?token=`), while keeping `GET /health` (`auth_required: true`) and `GET /dashboard*` HTML public.
3. **Preserve `PROVIDERS` backwards compatibility:** keep `PROVIDERS = ["openai", "anthropic", "gemini"]`; register `openai-compat`, `cli`, and `worker` in `EXTRA_PROVIDERS`.
4. **Per-worker 429 failover:** a rate limit on Worker A places **only** Worker A into cooldown and retries on another healthy matching worker. Raise `RateLimitError` (triggering `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT`) only when no healthy matching worker remains.
5. **Preserve Three.js node hierarchy and pivots.** Blender post-processing operates per mesh node and must never join meshes. Always re-apply `rig.py` extras after Blender export.
6. **No HTTP polling in `/dashboard`:** keep all live updates on `WS /ws` with automatic reconnect.
7. **Material definitions in `sculta 0.5.1`:** `sculta_dsl.define_mat(...)` stores and re-emits full material definitions on every part.

## Key Endpoints
- Public: `GET /health`, `GET /dashboard`, `GET /dashboard/jobs/{id}`, `GET /dashboard/settings`
- Protected (when auth enabled): `GET /workers`, `GET /queue`, `POST /queue/pause`, `POST /queue/resume`, `POST /jobs`, `GET /jobs`, `GET /jobs/{id}`, `POST /jobs/{id}/pause`, `POST /jobs/{id}/resume`, `POST /jobs/resume-all`, `POST /jobs/pause-all`, `GET /jobs/{id}/files/{name}`, `GET /jobs/{id}/export/{fmt}`, `GET /jobs/{id}/blueprint.svg`, `GET /jobs/{id}/build.py`, `GET /jobs/{id}/log`, `GET /jobs/{id}/iterations`, `GET /jobs/{id}/iterations/{name}`, `WS /ws`, `WS /ws/worker`

## Development, Testing & Releases
```bash
# Run unit & integration tests
pytest -q

# Build local Docker image
docker build -t matrunchyk/sculta-gen:dev .
```

- **Conventional Commits** drive automated SemVer releases on push to `main` via `.github/workflows/release.yml` (`feat:` → minor, `fix:`/`perf:`/`refactor:` → patch, `feat!:` → major; `docs:`/`chore:`/`ci:`/`test:` or `[skip release]` skip release).
- **Never bump versions in `pyproject.toml` / `__init__.py` or create git tags by hand.**
- Before pushing, inspect `git status` and `git diff` for zero secrets, `.env` files, or generated artifacts.
