# AGENTS.md — `sculta-gen`

This file guides coding agents working on `sculta-gen` (image-to-3D `.glb` generator using parametric Python -> `sculta` -> headless Blender post-processing -> Three.js game-ready rigging).

## Architecture Overview
- `sculta_gen/cli.py` — CLI entry point (`sculta-gen`), supports single-run generation, `--serve` (`--dashboard` optional), `--base-url`, `--provider openai-compat|cli`, and `sculta-gen bridge`.
- `sculta_gen/cli_backends.py` — shared headless CLI subscription runner (`codex` primary, `claude`, `agent`), multimodal data-URL temp-dir unpacking (cleaned up in `finally`), streaming deltas, and `CLIRateLimitError` detection with `retry_after` parsing.
- `sculta_gen/bridge.py` — local OpenAI-compatible HTTP bridge (`GET /health`, `GET /v1/models`, `POST /v1/chat/completions` SSE + non-streaming + HTTP 429 `Retry-After` + optional Bearer token).
- `sculta_gen/providers/cli_provider.py` — native `--provider cli` wrapper around `cli_backends.py` (no HTTP hop).
- `sculta_gen/pipeline.py` — multi-iteration VLM generation & refinement loop (parametric Python builder -> `sculta` compile -> connectivity check + `sculta lint --scene --json --profile visual` -> Blender post-process & Cycles CPU studio render -> Three.js rig extraction). Lint findings (`PART_INTERSECTION`, `SELF_INTERSECTION`, `THIN_WALL`, `FLOATING_SHELL`) are saved per iteration (`iterations/vN_lint.json`, `iterations/vN/lint.json`) and for the final model (`lint.json`), and fed into refinement prompts together with the connectivity report; lint never replaces `connectivity.py`.
- `sculta_gen/builder.py` + `sculta_gen/assets/sculta_dsl.py` — parametric Python (`build.py`) generator and sandboxed subprocess runner (`python -I`, stripped env with **zero** host secrets, timeout, 4 MB output cap). Falls back automatically if a model returns raw `.sculta`.
- `sculta_gen/sculta_runner.py` — invokes the Rust `sculta` binary (`eval --scene --json`) and fallback software renderer (2x supersampling when the camera size stays within sculta's 2048 px limit, optional `--smooth`; `render_preview()` supports `--aa`, `--view` and `--mode`). Also `run_lint()` (`sculta lint --scene --json --profile <profile>`, default `visual` for props/assets, override with `profile=`, `--lint-profile` or `SCULTA_GEN_LINT_PROFILE`; falls back to plain lint on binaries without `--profile`; retries `--no-strict` for self-intersections, degrades to `available: false`), `export_model()` (STL/STEP/3MF/USDZ/OBJ via `sculta eval --scene --out`), `draw_blueprint()` (`sculta draw --scene --callouts`) and the `convert --repair` fallback after `--no-strict`.
- `sculta_gen/connectivity.py` — pure-Python + `numpy` (`float32`, X-axis sweep-and-prune, AABB cropping, cutoff early-exit, transitive Union-Find skip) glTF 2.0 world-space connected-component analyzer that feeds floating-part coordinates (Sculta Z-up) back into refinement iterations.
- `sculta_gen/postprocess.py` + `sculta_gen/assets/blender_post.py` — headless Blender (4.2 LTS tarball on `amd64`, Debian archive `blender` package on `arm64`) per-node geometry cleanup (`Merge by Distance`, adaptive angle-limited `Bevel`, `Smooth by Angle 37°`, `Weighted Normal`), PBR material polish (glass `transmission`/IOR, `paint_*` `clearcoat`, metal/rubber/emissive), and Cycles CPU 2×2 studio render (uses OpenImageDenoise when available, otherwise falls back cleanly without denoising). Guarded by `SCULTA_GEN_BLENDER_CONCURRENCY` semaphore (default `1`) and optional `SCULTA_GEN_BLENDER_THREADS`.
- `sculta_gen/rig.py` — extracts Three.js game-ready rig (`rig.json` + `extras.game` / `extras.tags` in `.glb`, preserving `extras.sculta`), converting Sculta Z-up `(x, y, z)` to glTF Y-up `(x, z, -y)`.
- `sculta_gen/pricing.py` — per-iteration USD cost estimator (`SCULTA_GEN_PRICING_JSON` override).
- `sculta_gen/server.py` + `sculta_gen/assets/dashboard.html` — FastAPI HTTP + pure WebSocket (`WS /ws`, no periodic HTTP polling) 3-page dashboard (`/dashboard`, `/dashboard/jobs/{id}`, `/dashboard/settings`) with Three.js + `RoomEnvironment` + interactive Rig Controls, a matte dark reflective studio floor (planar `Reflector` + charcoal overlay with radial fade, soft contact shadow, fine fading grid at the model's `minY`), a lint badge and export chips (GLB, STL, STEP, 3MF, OBJ, USDZ, SVG Blueprint). Export endpoints: `GET /jobs/{id}/export/{fmt}` and `GET /jobs/{id}/blueprint.svg`. CLI: `--export stl,step,svg`.
- `sculta_gen/providers/` — OpenAI, Anthropic, and Gemini VLM providers.

## Critical Rules & Invariants
1. **Never log or expose API keys or tokens.** All logs (`job.log`, stdout, API error strings) must pass through secret scrubbing. The `build.py` and `blender_post.py` subprocesses must always receive a stripped environment with **zero** provider keys or tokens.
2. **Preserve Three.js node hierarchy and pivots.** Blender post-processing must operate per mesh node and **never** join meshes into a single object. Always re-apply `rig.py` extras after Blender export.
3. **Material definitions in `sculta 0.5.1`:** `mat(...)` is a pipe step; repeating a material name without its full arguments turns the mesh grey. `sculta_dsl.define_mat(...)` stores and re-emits the full material definition on every part.
4. **No HTTP polling in `/dashboard`:** keep live updates on `WS /ws` with automatic reconnect.
5. **Per-job post-processing toggle:** Blender post-processing is enabled by default and disableable per job (`--no-postprocess`, API `postprocess=false`, dashboard checkbox), with graceful fallback when `blender` is unavailable locally.

## Development & Testing
```bash
# Local unit tests (73+ tests)
.venv/bin/pytest -q

# Build Docker image (includes Rust sculta CLI + headless Blender 4.2 LTS)
docker build -t matrunchyk/sculta-gen:dev .

# Run server with dashboard
docker run --rm -p 8000:8000 \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:dev --serve --dashboard
```

## Release Checklist
1. Let the release workflow bump the version (see Commits & Releases); do not edit versions manually.
2. Run `pytest` and verify inside the built Docker container (`/health`, Blender post-process, `postprocess=false`, rig preservation, headless Chrome dashboard check with 0 console errors).
3. Verify `git status` and `git diff` contain zero secrets, `.env` files, build logs, or generated artifacts.

## Commits & Releases
- Use **Conventional Commits**: `feat: ...` (minor), `fix: ...` / `perf: ...` / `refactor: ...` (patch), `feat!: ...` or a `BREAKING CHANGE:` footer (major). `docs`, `chore`, `ci`, `test`, `style`, `build` and non-conventional commits do not trigger a release.
- Every push to `main` runs `.github/workflows/release.yml`. If a releasable commit exists since the latest `v*.*.*` tag, it runs `pytest`, bumps `pyproject.toml` and `sculta_gen/__init__.py`, prepends notes to `RELEASE_NOTES.md`, commits `chore(release): vX.Y.Z [skip release]`, tags, builds native `linux/amd64` + `linux/arm64` Docker images with container smoke tests, pushes the unified multi-arch manifest to Docker Hub, and creates the GitHub Release. **Do not bump versions or tag by hand.**
- To land changes on `main` without a release (docs, CI tweaks, work in progress), put `[skip release]`, `[no-release]` or `[norelease]` in the HEAD commit message. The check is case-insensitive and also skips commits starting with `chore(release):`.
- Before pushing, verify `git status` and `git diff` contain zero secrets, `.env` files, build logs, or generated artifacts.


## Persistent Pool & Rate-Limit Safety
- `server.py` persists non-secret `request.json` per job (NEVER write API keys, tokens, or auth headers) and `<jobs_dir>/queue_state.json` for global queue pause.
- On restart: `paused` stays `paused`, `queued` (with valid `request.json`) re-enqueues in FIFO creation order, interrupted `running` is marked `failed`.
- `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT` (default `true`) pauses the global queue and moves a rate-limited job back to `paused` with `status_note`.
- Environment variables: `sculta-gen` settings use the canonical `SCULTA_GEN_*` prefix, read through `sculta_gen/env.py` `env_get()`; legacy `SCULTA_*` aliases stay supported as fallbacks when the canonical variable is unset or empty. `SCULTA_BIN` / `SCULTA_REPO` / `SCULTA_REF` belong to the upstream `sculta` library and are unchanged.
