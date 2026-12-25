# Configuration

All `sculta-gen` settings use the canonical **`SCULTA_GEN_*`** prefix. Upstream `sculta` binary settings use `SCULTA_BIN`, `SCULTA_REPO`, and `SCULTA_REF`. Provider credentials use standard upstream environment variable names.

## `sculta-gen` Environment Variables (`SCULTA_GEN_*`)

| Variable | Default | Purpose |
|---|---|---|
| `SCULTA_GEN_AUTH_TOKEN` | unset (open) | Require Bearer / `X-API-Key` / `?token=` auth on `/jobs*`, `/queue*`, `/workers*`, `WS /ws`, and `WS /ws/worker`. Also read as default `--token` for `sculta-gen connect` |
| `SCULTA_GEN_SERVER_URL` | — | Default `--server` URL for `sculta-gen connect` |
| `SCULTA_GEN_DASHBOARD` | off | `1`, `true`, `yes`, or `on` enables `/dashboard` (`--dashboard` CLI flag wins) |
| `SCULTA_GEN_JOBS_DIR` | `/data/jobs` | Persistent job storage directory (`--jobs-dir` overrides) |
| `SCULTA_GEN_WORKERS` | `2` | Maximum concurrent generation jobs on the server (`--workers` overrides) |
| `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT` | `true` | Auto-pause the queue and return the job to `paused` when rate-limited (after worker failover) |
| `SCULTA_GEN_OPENAI_BASE_URL` | — | Base URL for `provider=openai-compat` (e.g. `http://host.docker.internal:8765/v1`); falls back to standard `OPENAI_BASE_URL` |
| `SCULTA_GEN_BRIDGE_TOKEN` | unset (open) | Optional Bearer token checked by `sculta-gen bridge` and sent by `openai-compat` |
| `SCULTA_GEN_CODEX_BIN` | `PATH` | Explicit path to the `codex` executable |
| `SCULTA_GEN_CLAUDE_BIN` | `PATH` | Explicit path to the `claude` executable |
| `SCULTA_GEN_AGENT_BIN` | `PATH` | Explicit path to the `agent` / `cursor-agent` executable |
| `SCULTA_GEN_BLENDER_BIN` | `PATH` | Explicit path to the `blender` executable |
| `SCULTA_GEN_BLENDER_CONCURRENCY` | `1` | Maximum simultaneous headless Blender processes |
| `SCULTA_GEN_BLENDER_THREADS` | auto | Fixed Cycles CPU thread count per Blender process |
| `SCULTA_GEN_BLENDER_TIMEOUT` | `120` | Headless Blender post-process timeout in seconds |
| `SCULTA_GEN_LINT_PROFILE` | `visual` | Default `sculta lint --profile` (`general`, `mechanical`, `print`, `visual`; `prop`/`asset` alias `visual`) |
| `SCULTA_GEN_PRICING_JSON` | built-in | Inline JSON or file path overriding USD token cost estimates |

## Upstream `sculta` Variables

| Variable | Default | Purpose |
|---|---|---|
| `SCULTA_BIN` | `PATH` | Path to the upstream Rust `sculta` binary (`--sculta-bin` overrides) |
| `SCULTA_REPO` | `https://github.com/wrong-nebula/sculta` | Docker build-arg (`ARG`) specifying the upstream `sculta` git repository |
| `SCULTA_REF` | pinned v0.5.1 commit | Docker build-arg (`ARG`) specifying the upstream `sculta` commit/tag |

## Standard Provider Variables

| Variable | Used by |
|---|---|
| `OPENAI_API_KEY` | `provider=openai` (and fallback token for `openai-compat` if `SCULTA_GEN_BRIDGE_TOKEN` is unset) |
| `OPENAI_BASE_URL` | Standard fallback base URL for `provider=openai-compat` when `SCULTA_GEN_OPENAI_BASE_URL` is unset |
| `ANTHROPIC_API_KEY` | `provider=anthropic` |
| `GEMINI_API_KEY` | `provider=gemini` |
| `GOOGLE_API_KEY` | Fallback API key for `provider=gemini` |

## Security Notes

- No tokens or API keys are ever persisted in `request.json`, `job.json`, or `queue_state.json`.
- `build.py` and `blender_post.py` run with stripped environments so generated code cannot read host credentials.
- Token comparisons always use constant-time `hmac.compare_digest`.
