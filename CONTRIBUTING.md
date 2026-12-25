# Contributing to `sculta-gen`

Thanks for helping make parametric image-to-3D CAD better! Whether you're improving `sculta_dsl`, adding a CLI backend, polishing the Three.js dashboard, or tightening docs, PRs are very welcome.

## Local Development Setup

Requirements: Python 3.10+ (3.12 recommended). Docker, Blender, and the `sculta` binary are **not** required to run the unit test suite or work on `sculta-gen connect` / `bridge` / `server`.

```bash
git clone https://github.com/matrunchyk/sculta-gen.git
cd sculta-gen
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
```

To test full CAD compilation and Blender post-processing locally, build the Docker image:

```bash
docker build -t matrunchyk/sculta-gen:dev .
docker run --rm -p 8000:8000 \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  matrunchyk/sculta-gen:dev --serve --dashboard
```

## Codebase Map

| Path | Responsibility |
|---|---|
| `sculta_gen/cli.py` | CLI entry point (`--serve`, `bridge`, `connect`, one-shot generation) |
| `sculta_gen/server.py` | FastAPI HTTP + WebSocket API, optional `SCULTA_GEN_AUTH_TOKEN`, persistent job pool |
| `sculta_gen/worker_pool.py` | Server-side `WorkerRegistry` and 429 failover dispatcher |
| `sculta_gen/worker_client.py` | Outbound `sculta-gen connect` pull-worker client |
| `sculta_gen/bridge.py` | Local OpenAI-compatible HTTP bridge for CLI subscriptions |
| `sculta_gen/cli_backends.py` | Shared `codex`, `claude`, `agent` headless runner & rate-limit detection |
| `sculta_gen/providers/` | Cloud API (`openai`, `anthropic`, `gemini`), `openai-compat`, `cli`, `worker` |
| `sculta_gen/pipeline.py` | Multi-iteration CAD generation, connectivity, lint, Blender, and rigging loop |
| `sculta_gen/assets/dashboard.html` | Single-file Three.js + pure WebSocket dashboard |
| `tests/` | Unit and end-to-end integration tests (`pytest`) |

## Guidelines

1. **Tests first:** add or update tests in `tests/` for any behavior change and verify `pytest -q` passes with 0 failures.
2. **Security invariants:** never log, commit, or persist API keys, auth tokens, or credentials in `request.json` / `job.json`. Use `hmac.compare_digest` for token comparisons and keep `build.py` / `blender_post.py` subprocess environments stripped.
3. **Environment variables:** use the canonical `SCULTA_GEN_*` prefix via `sculta_gen/env.py` `env_get()`.
4. **Keep `dashboard.html` polling-free:** route live updates through `WS /ws`.
5. **Architecture invariants:** read [AGENTS.md](AGENTS.md) before modifying Blender post-processing, rigging, or provider interfaces.

## Commits & Automated Releases

We use [Conventional Commits](https://www.conventionalcommits.org/) on `main`:

- `feat: ...` → minor release (`0.X.0`)
- `fix: ...` / `perf: ...` / `refactor: ...` → patch release (`0.x.Y`)
- `feat!: ...` or `BREAKING CHANGE:` → major release (`X.0.0`)
- `docs:`, `chore:`, `ci:`, `test:`, `style:` or `[skip release]` → no release

Please **do not** manually bump versions in `pyproject.toml` or `sculta_gen/__init__.py` — GitHub Actions handles versioning, `RELEASE_NOTES.md`, multi-arch Docker Hub builds (`linux/amd64` + `linux/arm64`), and GitHub Releases automatically.

## Opening a Pull Request

- Keep PRs focused and small with a clear description of the *why* and how you tested it.
- For UI changes to `dashboard.html`, verify the inline script parses cleanly (`node --check`) and include a screenshot or brief GIF if practical.
- Check `git status` and `git diff` before submitting to ensure no generated artifacts, `.env` files, or secrets slipped in.
