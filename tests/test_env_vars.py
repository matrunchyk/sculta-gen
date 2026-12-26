"""sculta-gen reads only SCULTA_GEN_* environment variables; old SCULTA_* names are ignored."""
from __future__ import annotations

import importlib
import json
import os
import stat

import pytest

from sculta_gen.env import env_get

PAIRS = [
    ("SCULTA_GEN_DASHBOARD", "SCULTA_DASHBOARD"),
    ("SCULTA_GEN_LINT_PROFILE", "SCULTA_LINT_PROFILE"),
    ("SCULTA_GEN_BLENDER_BIN", "SCULTA_BLENDER_BIN"),
    ("SCULTA_GEN_BLENDER_CONCURRENCY", "SCULTA_BLENDER_CONCURRENCY"),
    ("SCULTA_GEN_BLENDER_THREADS", "SCULTA_BLENDER_THREADS"),
    ("SCULTA_GEN_BLENDER_TIMEOUT", "SCULTA_BLENDER_TIMEOUT"),
    ("SCULTA_GEN_PRICING_JSON", "SCULTA_PRICING_JSON"),
    ("SCULTA_GEN_OPENAI_BASE_URL", "SCULTA_OPENAI_BASE_URL"),
    ("SCULTA_GEN_BRIDGE_TOKEN", "SCULTA_BRIDGE_TOKEN"),
    ("SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT", "SCULTA_AUTO_PAUSE_ON_RATE_LIMIT"),
    ("SCULTA_GEN_CODEX_BIN", "SCULTA_CODEX_BIN"),
    ("SCULTA_GEN_CLAUDE_BIN", "SCULTA_CLAUDE_BIN"),
    ("SCULTA_GEN_AGENT_BIN", "SCULTA_AGENT_BIN"),
]
ALL_NAMES = [n for pair in PAIRS for n in pair] + ["OPENAI_BASE_URL", "OPENAI_API_KEY"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for n in ALL_NAMES:
        monkeypatch.delenv(n, raising=False)


def _exe(path):
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


# ---------------------------------------------------------------- env_get
def test_env_get_strip_blank_and_default(monkeypatch):
    assert env_get("SCULTA_GEN_DASHBOARD", default="d") == "d"
    monkeypatch.setenv("SCULTA_GEN_DASHBOARD", "   ")  # blank -> default
    assert env_get("SCULTA_GEN_DASHBOARD", default="d") == "d"
    monkeypatch.setenv("SCULTA_GEN_DASHBOARD", "  new ")
    assert env_get("SCULTA_GEN_DASHBOARD") == "new"


# ------------------------------------------------ per-variable readers
def _dashboard():
    from sculta_gen.cli import resolve_dashboard
    return resolve_dashboard(None)


def _lint():
    from sculta_gen.sculta_runner import normalize_lint_profile
    return normalize_lint_profile(None)


def _concurrency():
    from sculta_gen.postprocess import blender_concurrency
    return blender_concurrency()


def _threads():
    from sculta_gen.postprocess import blender_threads
    return blender_threads()


def _timeout():
    import sculta_gen.postprocess as pp
    return float(pp.env_get("SCULTA_GEN_BLENDER_TIMEOUT", default="120"))


def _pricing():
    from sculta_gen import pricing
    return pricing._overrides()


def _auto_pause():
    from sculta_gen.server import _auto_pause_enabled
    return _auto_pause_enabled()


def _compat_base():
    from sculta_gen.providers.openai_provider import OpenAICompatProvider
    return OpenAICompatProvider().base_url


def _compat_key():
    from sculta_gen.providers.openai_provider import OpenAICompatProvider
    return OpenAICompatProvider().api_key


def _bridge_status():
    from fastapi.testclient import TestClient
    from sculta_gen.bridge import create_bridge_app
    app = create_bridge_app(backend_runner=lambda *a, **k: None,
                            backend_detector=lambda: {})
    # /v1/models requires auth when a token is configured
    return TestClient(app).get("/v1/models").status_code


# canon -> (reader, canonical value, expected with canonical set, expected when unset)
READERS = {
    "SCULTA_GEN_DASHBOARD": (_dashboard, "1", True, False),
    "SCULTA_GEN_LINT_PROFILE": (_lint, "general", "general", "visual"),
    "SCULTA_GEN_BLENDER_CONCURRENCY": (_concurrency, "3", 3, 1),
    "SCULTA_GEN_BLENDER_THREADS": (_threads, "3", 3, None),
    "SCULTA_GEN_BLENDER_TIMEOUT": (_timeout, "45", 45.0, 120.0),
    "SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT": (_auto_pause, "false", False, True),
    "SCULTA_GEN_OPENAI_BASE_URL": (_compat_base, "http://canon.local/v1",
                                   "http://canon.local/v1", None),
}


@pytest.mark.parametrize("canon,legacy", [p for p in PAIRS if p[0] in READERS])
def test_scalar_vars_canonical_works_and_legacy_ignored(monkeypatch, canon, legacy):
    read, cval, cexp, default = READERS[canon]
    assert read() == default, "default"
    monkeypatch.setenv(legacy, cval)
    assert read() == default, "legacy name must be ignored"
    monkeypatch.setenv(canon, cval)
    assert read() == cexp, "canonical"


def test_pricing_json_canonical_works_and_legacy_ignored(monkeypatch):
    canon_json = json.dumps({"openai": {"m-canon": {"input": 1, "output": 2}}})
    legacy_json = json.dumps({"openai": {"m-legacy": {"input": 3, "output": 4}}})
    monkeypatch.setenv("SCULTA_PRICING_JSON", legacy_json)
    assert "m-legacy" not in json.dumps(_pricing())
    monkeypatch.setenv("SCULTA_GEN_PRICING_JSON", canon_json)
    out = json.dumps(_pricing())
    assert "m-canon" in out and "m-legacy" not in out


def test_blender_bin_canonical_works_and_legacy_ignored(monkeypatch, tmp_path):
    from sculta_gen.postprocess import resolve_blender
    a = _exe(tmp_path / "blender-canon")
    b = _exe(tmp_path / "blender-legacy")
    monkeypatch.setenv("SCULTA_BLENDER_BIN", b)
    assert resolve_blender(None) != os.path.abspath(b)
    monkeypatch.setenv("SCULTA_GEN_BLENDER_BIN", a)
    assert resolve_blender(None) == os.path.abspath(a)


@pytest.mark.parametrize("backend,canon,legacy", [
    ("codex", "SCULTA_GEN_CODEX_BIN", "SCULTA_CODEX_BIN"),
    ("claude", "SCULTA_GEN_CLAUDE_BIN", "SCULTA_CLAUDE_BIN"),
    ("agent", "SCULTA_GEN_AGENT_BIN", "SCULTA_AGENT_BIN"),
])
def test_cli_backend_bin_canonical_works_and_legacy_ignored(monkeypatch, tmp_path, backend, canon, legacy):
    from sculta_gen.cli_backends import resolve_backend_bin
    a = _exe(tmp_path / f"{backend}-canon")
    b = _exe(tmp_path / f"{backend}-legacy")
    monkeypatch.setenv(legacy, b)
    assert resolve_backend_bin(backend) != b
    monkeypatch.setenv(canon, a)
    assert resolve_backend_bin(backend) == a


def test_openai_base_url_falls_back_to_standard_openai_base_url(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://openai-env.local/v1")
    assert _compat_base() == "http://openai-env.local/v1"
    monkeypatch.setenv("SCULTA_OPENAI_BASE_URL", "http://legacy.local/v1")
    assert _compat_base() == "http://openai-env.local/v1"
    monkeypatch.setenv("SCULTA_GEN_OPENAI_BASE_URL", "http://canon.local/v1")
    assert _compat_base() == "http://canon.local/v1"


def test_bridge_token_used_by_openai_compat_provider(monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_OPENAI_BASE_URL", "http://canon.local/v1")
    monkeypatch.setenv("SCULTA_BRIDGE_TOKEN", "legacy-token")
    assert _compat_key() != "legacy-token"
    monkeypatch.setenv("SCULTA_GEN_BRIDGE_TOKEN", "canon-token")
    assert _compat_key() == "canon-token"


def test_bridge_token_env_enables_auth_and_legacy_ignored(monkeypatch):
    assert _bridge_status() == 200
    monkeypatch.setenv("SCULTA_BRIDGE_TOKEN", "secret")
    assert _bridge_status() == 200, "legacy name must be ignored"
    monkeypatch.setenv("SCULTA_GEN_BRIDGE_TOKEN", "secret")
    assert _bridge_status() == 401


def test_server_health_detects_canonical_openai_base_url(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from sculta_gen.server import create_app
    monkeypatch.setenv("SCULTA_OPENAI_BASE_URL", "http://legacy.local/v1")
    c = TestClient(create_app(str(tmp_path / "jobs0"), api_workers=1))
    assert c.get("/health").json()["providers_configured"].get("openai-compat") is not True
    monkeypatch.setenv("SCULTA_GEN_OPENAI_BASE_URL", "http://canon.local/v1")
    c = TestClient(create_app(str(tmp_path / "jobs"), api_workers=1))
    assert c.get("/health").json()["providers_configured"].get("openai-compat") is True


def test_blender_timeout_default_constant_reads_canonical_only(monkeypatch):
    import sculta_gen.postprocess as pp
    monkeypatch.setenv("SCULTA_BLENDER_TIMEOUT", "77")
    try:
        assert importlib.reload(pp).DEFAULT_TIMEOUT_S == 120.0
        monkeypatch.setenv("SCULTA_GEN_BLENDER_TIMEOUT", "45")
        assert importlib.reload(pp).DEFAULT_TIMEOUT_S == 45.0
    finally:
        monkeypatch.undo()
        importlib.reload(pp)
