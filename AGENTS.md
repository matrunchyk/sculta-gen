# AGENTS.md — `sculta-gen`

This file guides coding agents working on `sculta-gen` (image-to-3D `.glb` generator using parametric Python -> `sculta` -> headless Blender post-processing -> Three.js game-ready rigging).

## Architecture Overview
- `sculta_gen/cli.py` — CLI entry point (`sculta-gen`), supports single-run generation and `--serve` (`--dashboard` optional).
- `sculta_gen/pipeline.py` — multi-iteration VLM generation & refinement loop (parametric Python builder -> `sculta` compile -> connectivity check -> Blender post-process & Cycles CPU studio render -> Three.js rig extraction).
- `sculta_gen/builder.py` + `sculta_gen/assets/sculta_dsl.py` — parametric Python (`build.py`) generator and sandboxed subprocess runner (`python -I`, stripped env with **zero** host secrets, timeout, 4 MB output cap). Falls back automatically if a model returns raw `.sculta`.
- `sculta_gen/sculta_runner.py` — invokes the Rust `sculta` binary (`eval --scene --json`) and fallback software renderer.
- `sculta_gen/connectivity.py` — pure-Python + `numpy` glTF 2.0 world-space connected-component analyzer (point-to-triangle surface distance + Union-Find) that feeds floating-part coordinates (Sculta Z-up) back into refinement iterations.
- `sculta_gen/postprocess.py` + `sculta_gen/assets/blender_post.py` — headless Blender 4.2 LTS per-node geometry cleanup (`Merge by Distance`, adaptive angle-limited `Bevel`, `Smooth by Angle 37°`, `Weighted Normal`), PBR material polish (glass `transmission`/IOR, `paint_*` `clearcoat`, metal/rubber/emissive), and Cycles CPU + OpenImageDenoise 2×2 studio render. Guarded by `SCULTA_BLENDER_CONCURRENCY` semaphore (default `1`) and optional `SCULTA_BLENDER_THREADS`.
- `sculta_gen/rig.py` — extracts Three.js game-ready rig (`rig.json` + `extras.game` / `extras.tags` in `.glb`, preserving `extras.sculta`), converting Sculta Z-up `(x, y, z)` to glTF Y-up `(x, z, -y)`.
- `sculta_gen/pricing.py` — per-iteration USD cost estimator (`SCULTA_PRICING_JSON` override).
- `sculta_gen/server.py` + `sculta_gen/assets/dashboard.html` — FastAPI HTTP + pure WebSocket (`WS /ws`, no periodic HTTP polling) 3-page dashboard (`/dashboard`, `/dashboard/jobs/{id}`, `/dashboard/settings`) with Three.js + `RoomEnvironment` + interactive Rig Controls.
- `sculta_gen/providers/` — OpenAI, Anthropic, and Gemini VLM providers.

## Critical Rules & Invariants
1. **Never log or expose API keys or tokens.** All logs (`job.log`, stdout, API error strings) must pass through secret scrubbing. The `build.py` and `blender_post.py` subprocesses must always receive a stripped environment with **zero** provider keys or tokens.
2. **Preserve Three.js node hierarchy and pivots.** Blender post-processing must operate per mesh node and **never** join meshes into a single object. Always re-apply `rig.py` extras after Blender export.
3. **Material definitions in `sculta 0.5.0`:** `mat(...)` is a pipe step; repeating a material name without its full arguments turns the mesh grey. `sculta_dsl.define_mat(...)` stores and re-emits the full material definition on every part.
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
- Every push to `main` runs `.github/workflows/release.yml`. If a releasable commit exists since the latest `v*.*.*` tag, it runs `pytest`, bumps `pyproject.toml` and `sculta_gen/__init__.py`, prepends notes to `RELEASE_NOTES.md`, commits `chore(release): vX.Y.Z [skip release]`, tags, pushes the Docker Hub image and creates the GitHub Release. **Do not bump versions or tag by hand.**
- To land changes on `main` without a release (docs, CI tweaks, work in progress), put `[skip release]`, `[no-release]` or `[norelease]` in the HEAD commit message. The check is case-insensitive and also skips commits starting with `chore(release):`.
- Before pushing, verify `git status` and `git diff` contain zero secrets, `.env` files, build logs, or generated artifacts.
