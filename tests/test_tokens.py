"""Tests for scoped, revocable API / worker tokens."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen.cli_backends import CLIResult
from sculta_gen.server import create_app
from sculta_gen.tokens import TokenStore, hash_token
from sculta_gen.worker_client import run_worker_client

ROOT = "root-admin-secret-for-tests"
DASHBOARD = Path(__file__).resolve().parents[1] / "sculta_gen" / "assets" / "dashboard.html"


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _mk(client: TestClient, name: str, scopes: list[str], ttl=None, admin: str = ROOT) -> tuple[dict, str]:
    r = client.post("/tokens", json={"name": name, "scopes": scopes, "ttl_hours": ttl}, headers=_bearer(admin))
    assert r.status_code == 201, r.status_code
    data = r.json()
    return data["record"], data["token"]


# ---------------- Token store ----------------

def test_store_create_hashes_and_never_persists_raw(tmp_path: Path):
    path = tmp_path / "tokens.json"
    store = TokenStore(str(path))
    rec, raw = store.create("friend-oleg", ["worker"])
    assert raw.startswith("sg_") and len(raw) >= 40
    assert rec["prefix"] == raw[:10]
    assert len(rec["id"]) == 12
    assert "token_hash" not in rec
    text = path.read_text()
    assert raw not in text
    data = json.loads(text)
    stored = data["tokens"][0]
    assert stored["token_hash"] == hashlib.sha256(raw.encode()).hexdigest() == hash_token(raw)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".tokens-*")), "temp file left behind"
    assert all("token_hash" not in t for t in store.list_tokens())


def test_store_verify_scopes_and_reload(tmp_path: Path):
    path = tmp_path / "tokens.json"
    store = TokenStore(str(path))
    rec, raw = store.create("v", ["viewer", "worker", "viewer"])
    assert rec["scopes"] == ["viewer", "worker"]
    p = store.verify(raw)
    assert p is not None and p.id == rec["id"] and p.name == "v"
    assert p.can("viewer") and p.can("worker") and not p.can("submit") and not p.can("admin")
    assert store.verify(raw + "x") is None
    assert store.verify("") is None
    again = TokenStore(str(path))
    assert again.verify(raw) is not None
    assert again.list_tokens()[0]["last_used_at"] is not None


def test_store_scope_hierarchy_and_validation(tmp_path: Path):
    store = TokenStore(str(tmp_path / "t.json"))
    _r, sub = store.create("s", ["submit"])
    p = store.verify(sub)
    assert p.can("submit") and p.can("viewer") and not p.can("worker") and not p.can("admin")
    _r, adm = store.create("a", ["admin"])
    p = store.verify(adm)
    assert all(p.can(s) for s in ("worker", "viewer", "submit", "admin"))
    with pytest.raises(ValueError):
        store.create("bad", ["root"])
    with pytest.raises(ValueError):
        store.create("bad", [])
    with pytest.raises(ValueError):
        store.create("", ["viewer"])
    with pytest.raises(ValueError):
        store.create("bad", ["viewer"], ttl_hours=-1)


def test_store_expiry_and_revoke(tmp_path: Path):
    path = tmp_path / "t.json"
    store = TokenStore(str(path))
    rec, raw = store.create("short", ["worker"], ttl_hours=1)
    assert rec["expires_at"] is not None
    assert store.verify(raw) is not None
    # Force expiry on disk and reload.
    data = json.loads(path.read_text())
    data["tokens"][0]["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    path.write_text(json.dumps(data))
    store2 = TokenStore(str(path))
    assert store2.verify(raw) is None
    assert store2.status_of(raw) == "expired"
    assert store2.list_tokens()[0]["status"] == "expired"

    rec2, raw2 = store2.create("rev", ["worker"])
    assert store2.verify(raw2) is not None
    out = store2.revoke(rec2["id"])
    assert out["status"] == "revoked" and out["revoked_at"]
    assert store2.verify(raw2) is None
    assert store2.status_of(raw2) == "revoked"
    assert store2.revoke("nope") is None
    assert TokenStore(str(path)).verify(raw2) is None


def test_store_last_used_is_throttled(tmp_path: Path):
    path = tmp_path / "t.json"
    store = TokenStore(str(path))
    _rec, raw = store.create("x", ["viewer"])
    store.verify(raw)
    m1 = path.stat().st_mtime_ns
    first = store.list_tokens()[0]["last_used_at"]
    time.sleep(0.01)
    store.verify(raw)
    assert path.stat().st_mtime_ns == m1
    assert store.list_tokens()[0]["last_used_at"] == first


def test_jobs_dir_scan_ignores_tokens_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_TOKENS_FILE", raising=False)
    jobs = tmp_path / "jobs"
    app = create_app(str(jobs), api_workers=1, auth_token=ROOT)
    with TestClient(app) as client:
        _mk(client, "w", ["worker"])
        assert (jobs / "tokens.json").is_file()
        assert client.get("/jobs", headers=_bearer(ROOT)).json() == []
        assert client.get("/health", headers=_bearer(ROOT)).json()["queue_counts"]["paused"] == 0
        assert client.post("/jobs/pause-all", headers=_bearer(ROOT)).status_code == 200
        assert client.post("/jobs/resume-all", headers=_bearer(ROOT)).status_code == 200


def test_tokens_file_override_env(tmp_path: Path, monkeypatch):
    custom = tmp_path / "elsewhere" / "tok.json"
    monkeypatch.setenv("SCULTA_GEN_TOKENS_FILE", str(custom))
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token=ROOT)
    with TestClient(app) as client:
        _mk(client, "w", ["worker"])
    assert custom.is_file()
    assert not (tmp_path / "jobs" / "tokens.json").exists()


# ---------------- HTTP scope matrix ----------------

@pytest.fixture()
def secured(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_TOKENS_FILE", raising=False)
    app = create_app(str(tmp_path / "jobs"), api_workers=1, dashboard=True, auth_token=ROOT)
    with TestClient(app) as client:
        toks = {}
        for scope in ("worker", "viewer", "submit", "admin"):
            rec, raw = _mk(client, f"t-{scope}", [scope])
            toks[scope] = (rec, raw)
        yield client, toks


def test_worker_token_scope_matrix(secured):
    client, toks = secured
    _rec, wk = toks["worker"]
    assert client.get("/health").status_code == 200
    me = client.get("/auth/me", headers=_bearer(wk))
    assert me.status_code == 200
    body = me.json()
    assert body["scopes"] == ["worker"] and body["is_root"] is False and body["name"] == "t-worker"
    for path in ("/jobs", "/workers", "/queue", "/tokens"):
        assert client.get(path, headers=_bearer(wk)).status_code == 403, path
    assert client.post("/jobs/pause-all", headers=_bearer(wk)).status_code == 403
    assert client.post("/tokens", json={"name": "x", "scopes": ["admin"]}, headers=_bearer(wk)).status_code == 403
    assert wk not in me.text


def test_unauthenticated_and_invalid_are_401(secured):
    client, _toks = secured
    for path in ("/jobs", "/workers", "/tokens", "/auth/me"):
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers=_bearer("sg_not-a-real-token")).status_code == 401, path
    h = client.get("/health")
    assert h.status_code == 200 and h.json() == {"status": "ok"}
    assert client.get("/health", headers=_bearer(ROOT)).json()["auth_required"] is True
    assert ROOT not in h.text


def test_viewer_token_scope_matrix(secured):
    client, toks = secured
    _rec, vw = toks["viewer"]
    assert client.get("/jobs", headers=_bearer(vw)).status_code == 200
    assert client.get("/workers", headers=_bearer(vw)).status_code == 200
    assert client.get("/queue", headers=_bearer(vw)).status_code == 200
    assert client.get("/jobs?x=1", headers=_bearer(vw)).status_code == 200
    r = client.post("/jobs", data={"provider": "openai", "model": "m"},
                    files={"image": ("a.png", _png(), "image/png")}, headers=_bearer(vw))
    assert r.status_code == 403
    assert client.post("/queue/pause", headers=_bearer(vw)).status_code == 403
    assert client.post("/jobs/resume-all", headers=_bearer(vw)).status_code == 403
    assert client.get("/tokens", headers=_bearer(vw)).status_code == 403
    assert client.get("/auth/me", headers=_bearer(vw)).json()["scopes"] == ["viewer"]


def _submit_paused_job(client: TestClient, tok: str) -> str:
    r = client.post("/jobs", data={"provider": "openai", "model": "m", "paused": "true"},
                    files={"image": ("a.png", _png(), "image/png")}, headers=_bearer(tok))
    assert r.status_code == 202, r.status_code
    return r.json()["job_id"]


def test_submit_token_scope_matrix(secured, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-real")
    client, toks = secured
    _rec, sb = toks["submit"]
    jid = _submit_paused_job(client, sb)
    assert client.get(f"/jobs/{jid}", headers=_bearer(sb)).status_code == 200
    assert client.get(f"/jobs/{jid}/input", headers=_bearer(sb)).status_code == 200
    assert client.post("/queue/pause", headers=_bearer(sb)).status_code == 200
    assert client.post(f"/jobs/{jid}/resume", headers=_bearer(sb)).status_code == 200
    assert client.post(f"/jobs/{jid}/pause", headers=_bearer(sb)).status_code == 200
    assert client.post("/queue/pause", headers=_bearer(sb)).status_code == 200
    assert client.post("/queue/resume", headers=_bearer(sb)).status_code == 200
    assert client.get("/tokens", headers=_bearer(sb)).status_code == 403
    assert client.delete("/tokens/abc", headers=_bearer(sb)).status_code == 403


def test_admin_and_root_can_manage_tokens(secured):
    client, toks = secured
    _rec, adm = toks["admin"]
    for who in (ROOT, adm):
        r = client.get("/tokens", headers=_bearer(who))
        assert r.status_code == 200
        assert "token_hash" not in r.text
        for _scope, (_rec2, raw) in toks.items():
            assert raw not in r.text
        me = client.get("/auth/me", headers=_bearer(who)).json()
        assert "admin" in me["scopes"]
    assert client.get("/auth/me", headers=_bearer(ROOT)).json()["is_root"] is True
    rec, raw = _mk(client, "by-admin", ["viewer"], admin=adm)
    assert client.get("/jobs", headers=_bearer(raw)).status_code == 200
    d = client.delete(f"/tokens/{rec['id']}", headers=_bearer(adm))
    assert d.status_code == 200 and d.json()["revoked"] is True
    assert client.get("/jobs", headers=_bearer(raw)).status_code == 401
    assert client.delete("/tokens/doesnotexist", headers=_bearer(ROOT)).status_code == 404


def test_create_token_validation(secured):
    client, _ = secured
    assert client.post("/tokens", json={"name": "x", "scopes": ["nope"]}, headers=_bearer(ROOT)).status_code == 422
    assert client.post("/tokens", json={"name": "", "scopes": ["viewer"]}, headers=_bearer(ROOT)).status_code == 422
    assert client.post("/tokens", json={"name": "x"}, headers=_bearer(ROOT)).status_code == 422


def test_expired_token_is_401(secured, tmp_path: Path):
    client, _ = secured
    rec, raw = _mk(client, "ttl", ["viewer"], ttl=1)
    assert client.get("/jobs", headers=_bearer(raw)).status_code == 200
    store: TokenStore = client.app.state.token_store
    with store._lock:
        for r in store._records:
            if r["id"] == rec["id"]:
                r["expires_at"] = "2000-01-01T00:00:00Z"
    assert client.get("/jobs", headers=_bearer(raw)).status_code == 401


def test_open_mode_keeps_implicit_admin_but_honours_scoped_tokens(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_TOKENS_FILE", raising=False)
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token="")
    with TestClient(app) as client:
        assert client.get("/jobs").status_code == 200
        me = client.get("/auth/me").json()
        assert me["auth_required"] is False and "admin" in me["scopes"]
        r = client.post("/tokens", json={"name": "dev-worker", "scopes": ["worker"]})
        assert r.status_code == 201
        wk = r.json()["token"]
        assert client.get("/jobs", headers=_bearer(wk)).status_code == 403
        assert client.get("/auth/me", headers=_bearer(wk)).json()["scopes"] == ["worker"]
        assert client.get("/jobs", headers=_bearer("sg_bogus")).status_code == 401
        # No token -> still open
        assert client.get("/jobs").status_code == 200


def test_query_token_works_for_scoped_tokens(secured):
    client, toks = secured
    _rec, vw = toks["viewer"]
    assert client.get(f"/jobs?token={vw}").status_code == 200


def test_dashboard_contains_tokens_ui():
    html = DASHBOARD.read_text(encoding="utf-8")
    for needle in ("id=\"tokensBtn\"", "id=\"tokensOverlay\"", "id=\"tokenForm\"", "id=\"tokInvite\"",
                   "Copy invite", "Worker only (for a friend)", "/auth/me", "worker-only token"):
        assert needle in html, needle
    assert html.index('id="authOverlay"') < html.index("<script>")
    assert html.index('id="tokensOverlay"') < html.index("<script>")


# ---------------- WebSocket workers ----------------

class _LiveServer:
    def __init__(self, app):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = int(s.getsockname()[1])
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 5.0
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        assert self.server.started
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


def _detector():
    return {b: {"available": b == "codex", "path": "/bin/codex" if b == "codex" else None}
            for b in ("codex", "claude", "agent")}


def _runner(model, messages, *, system=None, effort=None, timeout=1800.0,
            default_backend="codex", on_chunk=None, cancel_event=None):
    if on_chunk:
        on_chunk("ok")
    return CLIResult(text="ok-result", backend="codex", model="codex", usage=None)


def _wait(pred, timeout=5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.03)
    return pred()


def _start_client(url: str, token: str, logs: list[str], name: str = "friend"):
    holder: dict = {}

    def _run():
        holder["rc"] = asyncio.run(run_worker_client(
            url, token=token, backend="codex", name=name, worker_id=name,
            backend_runner=_runner, backend_detector=_detector, log=logs.append,
        ))

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t, holder


def test_ws_worker_scoped_tokens_and_revocation_disconnects(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCULTA_GEN_TOKENS_FILE", raising=False)
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token=ROOT, worker_slot_wait_s=5.0)
    registry = app.state.worker_registry
    with TestClient(app) as client:
        wrec, wtok = _mk(client, "friend-oleg", ["worker"])
        _vrec, vtok = _mk(client, "viewer", ["viewer"])

        # viewer token cannot connect as a worker
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/worker", headers=_bearer(vtok)) as ws:
                ws.receive_text()
        # worker token cannot subscribe to dashboard events
        with pytest.raises(Exception):
            with client.websocket_connect("/ws", headers=_bearer(wtok)) as ws:
                ws.receive_json()
        # viewer token can subscribe to dashboard events
        with client.websocket_connect("/ws", headers=_bearer(vtok)) as ws:
            assert ws.receive_json()["type"] == "hello"

    logs: list[str] = []
    with _LiveServer(app) as srv:
        import httpx
        t, holder = _start_client(srv.url, wtok, logs, name="friend-oleg")
        assert _wait(lambda: registry.summary()["workers_online"] == 1)
        info = registry.list_workers()[0]
        assert info["token_id"] == wrec["id"] and info["token_name"] == "friend-oleg"
        res = registry.dispatch("codex", [{"role": "user", "content": "hi"}], heartbeat_s=0.1)
        assert res.text == "ok-result"
        listed = httpx.get(srv.url + "/workers", headers=_bearer(ROOT)).json()
        assert listed["workers"][0]["token_name"] == "friend-oleg"
        assert wtok not in json.dumps(listed)

        r = httpx.delete(f"{srv.url}/tokens/{wrec['id']}", headers=_bearer(ROOT))
        assert r.status_code == 200
        assert r.json()["disconnected_workers"] == 1
        assert _wait(lambda: registry.summary()["workers_online"] == 0)
        t.join(timeout=5.0)
        assert not t.is_alive(), "worker client kept reconnecting after revocation"
        assert holder.get("rc") == 2
        assert any("token revoked" in line for line in logs)

        # Subsequent reconnect attempts with the revoked token fail fast.
        logs2: list[str] = []
        rc = asyncio.run(run_worker_client(
            srv.url, token=wtok, backend="codex", name="again", backend_runner=_runner,
            backend_detector=_detector, log=logs2.append, max_reconnects=1,
        ))
        assert rc == 2
        assert registry.summary()["workers_online"] == 0
        joined = "\n".join(logs + logs2)
        assert wtok not in joined and ROOT not in joined


def test_ws_worker_root_token_still_works(tmp_path: Path):
    app = create_app(str(tmp_path / "jobs"), api_workers=1, auth_token=ROOT)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/worker", headers=_bearer(ROOT)) as ws:
            ws.send_json({"type": "register", "name": "rootw", "backends": ["codex"]})
            assert ws.receive_json()["type"] == "registered"
            workers = client.get("/workers", headers=_bearer(ROOT)).json()["workers"]
            assert workers[0]["token_id"] == "root"
