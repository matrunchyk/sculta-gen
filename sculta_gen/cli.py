"""sculta-gen command-line entrypoint (CLI generation, --serve, bridge, and connect)."""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, recovery
from .env import env_get


def resolve_dashboard(flag: bool | None) -> bool:
    """--dashboard wins when given; otherwise SCULTA_GEN_DASHBOARD=1/true/yes/on enables the UI."""
    if flag is not None:
        return bool(flag)
    return env_get("SCULTA_GEN_DASHBOARD").strip().lower() in ("1", "true", "yes", "on")


EXPORT_CHOICES = ("stl", "step", "3mf", "usdz", "obj", "svg")


def parse_exports(values: list[str] | None) -> list[str]:
    """Flatten repeated and comma-separated --export values; 'svg' means the 3-view blueprint."""
    out: list[str] = []
    for v in values or []:
        for item in str(v).split(","):
            f = item.strip().lower().lstrip(".")
            if not f:
                continue
            if f == "stp":
                f = "step"
            if f in ("blueprint", "blueprint.svg"):
                f = "svg"
            if f not in EXPORT_CHOICES:
                raise ValueError(f"unsupported --export format {item.strip()!r}; use " + ", ".join(EXPORT_CHOICES))
            if f not in out:
                out.append(f)
    return out


def build_bridge_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sculta-gen bridge",
        description="Run a local OpenAI-compatible HTTP bridge backed by installed CLI subscriptions "
                    "(codex, claude, agent) so Dockerized sculta-gen can run without API keys.",
    )
    p.add_argument("--host", default="127.0.0.1", help="bridge bind host (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8765, help="bridge bind port (default 8765)")
    p.add_argument("--token", default=None,
                   help="optional bearer token (else $SCULTA_GEN_BRIDGE_TOKEN; default none)")
    p.add_argument("--default-backend", choices=["codex", "claude", "agent"], default="codex",
                   help="default CLI backend when model omits prefix (default codex)")
    p.add_argument("--concurrency", type=int, default=1,
                   help="max concurrent CLI calls (default 1)")
    p.add_argument("--timeout", type=float, default=1800.0,
                   help="per-request CLI timeout in seconds (default 1800)")
    return p


def build_connect_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sculta-gen connect",
        description="Connect outbound to a remote sculta-gen server over WebSocket and contribute "
                    "your local CLI subscription(s) (codex, claude, agent) as a pull LLM worker. "
                    "No Docker, Blender, or sculta binary required on the worker machine.",
    )
    p.add_argument("--server", default=None,
                   help="remote sculta-gen server URL (e.g. https://abc.ngrok-free.app; else $SCULTA_GEN_SERVER_URL)")
    p.add_argument("--token", default=None,
                   help="server auth token (else $SCULTA_GEN_AUTH_TOKEN; sent via Authorization header, never logged)")
    p.add_argument("--backend", default="auto",
                   help="CLI backend to expose: auto, codex, claude, or agent (default auto)")
    p.add_argument("--backends", default=None,
                   help="comma-separated CLI backends to expose (e.g. codex,claude)")
    p.add_argument("--name", default=None, help="friendly worker name shown in /dashboard (default hostname)")
    p.add_argument("--model", default=None, help="optional default model passed to the CLI backend")
    p.add_argument("--concurrency", type=int, default=1, help="max concurrent LLM calls on this worker (default 1)")
    p.add_argument("--timeout", type=float, default=1800.0, help="per-request timeout in seconds (default 1800)")
    p.add_argument("--heartbeat", type=float, default=20.0, help="WebSocket ping interval in seconds (default 20)")
    return p


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sculta-gen",
        description="Generate a 3D .glb model (via a .sculta script written by an LLM) from one image "
                    "(single 3D view or multi-view collage). Use --serve to run the HTTP API, or "
                    "'sculta-gen bridge' to expose local CLI subscriptions over HTTP, or "
                    "'sculta-gen connect' to join a remote server as a pull worker.")
    p.add_argument("image", nargs="?", help="input image (PNG/JPG/WebP)")
    p.add_argument("--provider", choices=["openai", "anthropic", "gemini", "openai-compat", "cli", "worker"],
                   help="LLM provider")
    p.add_argument("--model", help="model name, e.g. gpt-6-luna, claude-opus-5-6, gemini-4-neon, codex")
    p.add_argument("--base-url", default=None,
                   help="OpenAI-compatible base URL (for --provider openai-compat, e.g. http://host.docker.internal:8765/v1)")
    p.add_argument("--out", default=None, help="output directory (default: ./sculta_gen_out/<image-stem>)")
    p.add_argument("--iters", type=int, default=3, help="generation iterations (default 3)")
    p.add_argument("--max-repairs", type=int, default=3, help="syntax auto-repair attempts per iteration (default 3)")
    p.add_argument("--prompt", default="", help="optional text hint about the object")
    p.add_argument("--input-mode", choices=["auto", "single", "multiview"], default="auto",
                   help="tell the model what the input is (default auto)")
    p.add_argument("--effort", default=None,
                   help="reasoning effort: OpenAI reasoning_effort, Anthropic output_config.effort, "
                        "Gemini thinkingLevel (or integer thinkingBudget)")
    p.add_argument("--max-tokens", type=int, default=0, help="max output tokens per call (default 64000)")
    p.add_argument("--max-image-size", type=int, default=1600, help="normalize input long edge to this (default 1600)")
    p.add_argument("--sculta-bin", default=None, help="path to the sculta binary (else $SCULTA_BIN, else PATH)")
    p.add_argument("--builder-mode", choices=["python", "sculta"], default="python",
                   help="how the LLM authors geometry: parametric Python build.py (default) or raw .sculta")
    p.add_argument("--raw-sculta", action="store_true", help="ask the LLM for raw .sculta (same as --builder-mode sculta)")
    p.add_argument("--build-timeout", type=float, default=None,
                   help="timeout in seconds for running the generated build.py "
                        "(default: $SCULTA_GEN_BUILD_TIMEOUT_S or 15)")
    recovery.add_options(p)
    p.add_argument("--no-postprocess", action="store_true",
                   help="skip lightweight processing and the optional Cycles studio "
                        "render); enabled by default, falls back to raw sculta output when Blender is not installed")
    p.add_argument("--blender-bin", default=None, help="path to the Blender binary (else $SCULTA_GEN_BLENDER_BIN, else PATH)")
    p.add_argument("--serve", action="store_true", help="run the FastAPI HTTP service")
    p.add_argument("--host", default="0.0.0.0", help="server host (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=8000, help="server port (default 8000)")
    p.add_argument("--jobs-dir", default=os.environ.get("SCULTA_GEN_JOBS_DIR", "/data/jobs"),
                   help="server jobs directory (default /data/jobs)")
    p.add_argument("--api-workers", type=int, default=None,
                   help="with --serve: concurrent local/API generation jobs (default 2, or $SCULTA_GEN_API_WORKERS). "
                        "Jobs with provider=worker are scheduled separately, up to the live healthy remote-worker capacity")
    p.add_argument("--auth-token", default=None,
                   help="with --serve: require this bearer/API token on API & WebSocket endpoints (else $SCULTA_GEN_AUTH_TOKEN; default open)")
    p.add_argument("--dashboard", action="store_true", default=None,
                   help="with --serve: enable the /dashboard web UI (default off; or set SCULTA_GEN_DASHBOARD=1)")
    p.add_argument("--export", action="append", default=[], metavar="FMT",
                   help="also export the final model.sculta to extra formats in the output directory: "
                        "stl, step, 3mf, usdz, obj, svg (3-view blueprint). Comma-separated or repeated, "
                        "e.g. --export stl,step,svg or --export stl --export svg")
    p.add_argument("--lint-profile", choices=["general", "mechanical", "print", "visual", "prop", "asset"], default=None,
                   help="sculta lint --profile preset (default: $SCULTA_GEN_LINT_PROFILE or visual, which allows small "
                        "seated hardware overlaps typical of props/assets; prop/asset are aliases of visual)")
    p.add_argument("--version", action="version", version=f"sculta-gen {__version__}")
    return p


def _run_bridge(argv: list[str]) -> int:
    args = build_bridge_parser().parse_args(argv)
    import uvicorn
    from .bridge import create_bridge_app
    from .cli_backends import detect_backends

    backends = detect_backends()
    avail = [b for b, info in backends.items() if info["available"]]
    print(
        f"sculta-gen bridge v{__version__} listening on http://{args.host}:{args.port} "
        f"(default={args.default_backend}, available={avail or ['none']}, "
        f"concurrency={max(1, args.concurrency)}, auth={'on' if (args.token or env_get('SCULTA_GEN_BRIDGE_TOKEN')) else 'off'})",
        flush=True,
    )
    app = create_bridge_app(
        default_backend=args.default_backend,
        token=args.token,
        concurrency=args.concurrency,
        timeout=args.timeout,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def _run_connect(argv: list[str]) -> int:
    import asyncio
    from .worker_client import run_worker_client

    args = build_connect_parser().parse_args(argv)
    server = (args.server or env_get("SCULTA_GEN_SERVER_URL")).strip()
    if not server:
        print("error: --server (or $SCULTA_GEN_SERVER_URL) is required", file=sys.stderr)
        return 2
    try:
        return asyncio.run(run_worker_client(
            server,
            token=args.token,
            backend=args.backend,
            backends_csv=args.backends,
            name=args.name,
            default_model=args.model,
            concurrency=args.concurrency,
            timeout=args.timeout,
            heartbeat_s=args.heartbeat,
        ))
    except KeyboardInterrupt:
        print("[worker] stopped", flush=True)
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "recover":
        return recovery.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "bridge":
        return _run_bridge(raw_argv[1:])
    if raw_argv and raw_argv[0] == "connect":
        return _run_connect(raw_argv[1:])

    args = build_parser().parse_args(raw_argv)
    if args.sculta_bin:
        os.environ["SCULTA_BIN"] = args.sculta_bin

    if args.serve:
        import uvicorn
        from .server import create_app
        app = create_app(
            os.path.abspath(args.jobs_dir),
            api_workers=args.api_workers,
            dashboard=resolve_dashboard(args.dashboard),
            auth_token=args.auth_token,
        )
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return 0

    if not args.image:
        build_parser().print_help()
        return 2
    try:
        exports = parse_exports(args.export)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not args.provider or not args.model:
        print("error: --provider and --model are required", file=sys.stderr)
        return 2
    if not os.path.isfile(args.image):
        print(f"error: image not found: {args.image}", file=sys.stderr)
        return 2

    from .pipeline import GenOptions, generate_model
    out = args.out or os.path.join("sculta_gen_out", os.path.splitext(os.path.basename(args.image))[0])
    opts = GenOptions(provider=args.provider, model=args.model, out_dir=out, iters=args.iters,
                      max_repairs=args.max_repairs, prompt=args.prompt, input_mode=args.input_mode,
                      effort=args.effort, max_tokens=args.max_tokens or None,
                      max_image_size=args.max_image_size, sculta_bin=args.sculta_bin,
                      builder_mode="sculta" if args.raw_sculta else args.builder_mode,
                      build_timeout=args.build_timeout, postprocess=not args.no_postprocess, post_options=recovery.cli_options(args),
                      blender_bin=args.blender_bin, lint_profile=args.lint_profile,
                      base_url=args.base_url)
    try:
        from .server import scrub_secrets
        m = generate_model(args.image, opts, log=lambda s: print("  " + scrub_secrets(s), flush=True))
    except Exception as e:  # noqa: BLE001
        from .server import scrub_secrets
        print(scrub_secrets(f"error: {type(e).__name__}: {e}"), file=sys.stderr)
        return 1
    exported: dict = {}
    if exports and m.get("status") == "completed":
        from .sculta_runner import draw_blueprint, export_model
        script = os.path.join(out, "model.sculta")
        for f in exports:
            if f == "svg":
                dst = os.path.join(out, "blueprint.svg")
                ok, err = draw_blueprint(script, dst, callouts=True, binary=args.sculta_bin)
            else:
                dst = os.path.join(out, f"model.{f}")
                ok, err = export_model(script, dst, f, binary=args.sculta_bin)
            exported[f] = os.path.abspath(dst) if ok else None
            if not ok:
                print(f"warning: export {f} failed: {err[:300]}", file=sys.stderr)
    g = m.get("glb") or {}
    summary = {
        "status": m["status"], "out": os.path.abspath(out), "final_iteration": m.get("final_iteration"),
        "wall_seconds": m.get("wall_seconds"), "usage_total": m.get("usage_total"),
        "glb": {k: g.get(k) for k in ("glb_bytes", "faces", "parts", "instances", "watertight")},
    }
    if m.get("lint"):
        summary["lint"] = (m.get("lint") or {}).get("summary")
    if exports:
        summary["exports"] = exported
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
