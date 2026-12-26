"""Public-endpoint hardening: plain 404 on /, docs disabled with auth, minimal unauthenticated /health."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sculta_gen.server import create_app

ROOT = "hardening-root-secret-for-tests"
DASHBOARD = Path(__file__).resolve().parents[1] / "sculta_gen" / "assets" / "dashboard.html"
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _mk(client: TestClient, name: str, scopes: list[str]) -> str:
    r = client.post("/tokens", json={"name": name, "scopes": scopes}, headers=_bearer(ROOT))
    assert r.status_code == 201, r.text
    return r.json()["token"]


def test_root_returns_plain_404(tmp_path: Path):
    app = create_app(str(tmp_path / "jobs"), api_workers=1, dashboard=True, auth_token=ROOT)
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 404
        assert r.headers["content-type"].startswith("text/plain")
        assert r.text == "Not Found"
        assert "detail" not in r.text
        assert "dashboard" not in r.text.lower()
        assert "location" not in {k.lower() for k in r.headers}


def test_root_plain_404_in_open_mode(tmp_path: Path):
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token="")
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 404
        assert r.headers["content-type"].startswith("text/plain")
        assert "detail" not in r.text and "dashboard" not in r.text.lower()


def test_docs_disabled_when_auth_enabled(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_ENABLE_DOCS", raising=False)
    app = create_app(str(tmp_path / "jobs"), api_workers=1, dashboard=True, auth_token=ROOT)
    with TestClient(app) as client:
        for path in DOCS_PATHS:
            r = client.get(path)
            assert r.status_code == 404, path
            assert "dashboard" not in r.text and "/tokens" not in r.text, path
            # Even with the admin token the schema is not served.
            assert client.get(path, headers=_bearer(ROOT)).status_code == 404, path


def test_docs_disabled_when_auth_from_env(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_ENABLE_DOCS", raising=False)
    monkeypatch.setenv("SCULTA_GEN_AUTH_TOKEN", ROOT)
    app = create_app(str(tmp_path / "jobs"), api_workers=1)
    with TestClient(app) as client:
        for path in DOCS_PATHS:
            assert client.get(path).status_code == 404, path


def test_docs_enabled_with_enable_docs_flag(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_ENABLE_DOCS", "1")
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token=ROOT)
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200


def test_docs_enabled_in_open_mode(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_ENABLE_DOCS", raising=False)
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token="")
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200


def test_health_minimal_without_token_and_full_with_token(tmp_path: Path):
    app = create_app(str(tmp_path / "jobs"), api_workers=1, dashboard=True, auth_token=ROOT)
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}

        bad = client.get("/health", headers=_bearer("sg_invalid-token"))
        assert bad.status_code == 200 and bad.json() == {"status": "ok"}

        for headers in (_bearer(ROOT), {"X-API-Key": ROOT}):
            full = client.get("/health", headers=headers).json()
            assert full["status"] == "ok"
            assert "version" in full and "queue_counts" in full and full["auth_required"] is True
        full_qs = client.get("/health?token=" + ROOT).json()
        assert "version" in full_qs and "queue_counts" in full_qs

        viewer = _mk(client, "viewer", ["viewer"])
        submit = _mk(client, "submit", ["submit"])
        worker = _mk(client, "worker", ["worker"])
        for tok in (viewer, submit):
            full = client.get("/health", headers=_bearer(tok)).json()
            assert "version" in full and "queue_counts" in full
        # A worker-only token cannot read the dashboard, so it gets liveness only.
        assert client.get("/health", headers=_bearer(worker)).json() == {"status": "ok"}


def test_health_full_in_open_mode(tmp_path: Path):
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token="")
    with TestClient(app) as client:
        full = client.get("/health").json()
        assert full["status"] == "ok"
        assert "version" in full and "queue_counts" in full and full["auth_required"] is False


def test_dashboard_detects_auth_without_health_auth_required():
    html = DASHBOARD.read_text(encoding="utf-8")
    # Minimal /health has no auth_required: the dashboard must treat that as auth required
    # and fall back to /auth/me (401 -> login overlay).
    assert '("auth_required" in h) ? !!h.auth_required : true' in html
    assert 'fetch("/auth/me"' in html
    assert 'id="authOverlay"' in html
