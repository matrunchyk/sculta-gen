# AI Agents & `llms.txt`

`sculta-gen` ships machine-readable documentation so coding agents and LLM crawlers can discover the architecture, API, and safety invariants quickly.

## Quick Links

- **[`/llms.txt`](llms.txt)** — compact, structured index of the entire documentation site with canonical URLs (`https://matrunchyk.github.io/sculta-gen/llms.txt`).
- **[`AGENTS.md`](https://github.com/matrunchyk/sculta-gen/blob/main/AGENTS.md)** — architecture overview, security invariants, key endpoints, and release rules for coding agents working in the repo.
- **[`SKILL.md`](https://github.com/matrunchyk/sculta-gen/blob/main/SKILL.md)** — agent playbook for driving `sculta-gen` via Docker, HTTP API, CLI bridge, or distributed workers.
- **[`CONTRIBUTING.md`](https://github.com/matrunchyk/sculta-gen/blob/main/CONTRIBUTING.md)** — local setup, test suite, codebase map, and Conventional Commit release workflow.

## Key Rules for Agents Driving `sculta-gen`

1. Check `GET /health` first to see `auth_required`, `providers_configured`, `workers_healthy`, and `queue_paused`.
2. Use **only** canonical `SCULTA_GEN_*` environment variables (plus `SCULTA_BIN`, `SCULTA_REPO`, `SCULTA_REF` for upstream `sculta`, and standard provider API keys).
3. When uploading a batch before workers connect, pass `paused=true` to `POST /jobs`, then call `POST /jobs/resume-all` once workers are online.
4. Never log, print, commit, or write `SCULTA_GEN_AUTH_TOKEN`, `SCULTA_GEN_BRIDGE_TOKEN`, or API keys into job directories.
