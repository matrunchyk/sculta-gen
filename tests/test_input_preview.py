"""Input preview for paused/queued jobs: GET /jobs/{id}/input and files["input"]."""
from __future__ import annotations

import io
import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen.server import _resolve_job_input_image, create_app


def _img_bytes(fmt: str = "PNG", color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 32), color).save(buf, format=fmt)
    return buf.getvalue()


def _upload_paused(client: TestClient, name: str, data: bytes, mime: str) -> str:
    r = client.post(
        "/jobs",
        files={"image": (name, data, mime)},
        data={"provider": "openai", "model": "gpt-test", "paused": "true"},
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "paused"
    return body["job_id"]


def test_paused_job_exposes_uploaded_input_preview(tmp_path: Path, monkeypatch):
    jobs_root = tmp_path / "jobs"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    png = _img_bytes("PNG")
    jpg = _img_bytes("JPEG", (10, 200, 10))
    with TestClient(create_app(str(jobs_root), api_workers=1)) as c:
        pid = _upload_paused(c, "chair.png", png, "image/png")
        jid = _upload_paused(c, "table.jpg", jpg, "image/jpeg")
        for job_id, data, mime, saved in ((pid, png, "image/png", "input.png"), (jid, jpg, "image/jpeg", "input.jpg")):
            d = jobs_root / job_id
            assert (d / saved).is_file()
            assert not (d / "out" / "input_normalized.png").exists()

            detail = c.get(f"/jobs/{job_id}").json()
            assert detail["status"] == "paused"
            assert detail["files"]["input"] == f"/jobs/{job_id}/input"
            assert "input_normalized.png" not in detail["files"]

            listed = {j["job_id"]: j for j in c.get("/jobs").json()}
            assert listed[job_id]["files"]["input"] == f"/jobs/{job_id}/input"

            r = c.get(f"/jobs/{job_id}/input")
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("image/")
            assert r.headers["content-type"].split(";")[0] == mime
            assert r.content == data


def test_queued_job_exposes_uploaded_input_preview(tmp_path: Path, monkeypatch):
    jobs_root = tmp_path / "jobs"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    png = _img_bytes("PNG")
    with TestClient(create_app(str(jobs_root), api_workers=1)) as c:
        # Keep the queue paused so the job stays queued and never starts.
        assert c.post("/queue/pause", json={"reason": "test"}).status_code == 200
        r = c.post("/jobs", files={"image": ("a.png", png, "image/png")},
                   data={"provider": "openai", "model": "gpt-test", "paused": "false"})
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert c.get(f"/jobs/{job_id}").json()["status"] == "queued"
        assert c.get(f"/jobs/{job_id}").json()["files"]["input"] == f"/jobs/{job_id}/input"
        got = c.get(f"/jobs/{job_id}/input")
        assert got.status_code == 200 and got.content == png


def test_input_endpoint_prefers_normalized_image(tmp_path: Path, monkeypatch):
    jobs_root = tmp_path / "jobs"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    original = _img_bytes("PNG", (1, 2, 3))
    normalized = _img_bytes("PNG", (250, 250, 250))
    with TestClient(create_app(str(jobs_root), api_workers=1)) as c:
        job_id = _upload_paused(c, "a.png", original, "image/png")
        out = jobs_root / job_id / "out"
        out.mkdir(exist_ok=True)
        (out / "input_normalized.png").write_bytes(normalized)
        r = c.get(f"/jobs/{job_id}/input")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/png")
        assert r.content == normalized
        files = c.get(f"/jobs/{job_id}").json()["files"]
        assert files["input"] == f"/jobs/{job_id}/input"
        assert files["input_normalized.png"] == f"/jobs/{job_id}/files/input_normalized.png"


def test_input_endpoint_requires_auth_token_when_configured(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SCULTA_GEN_AUTH_TOKEN", "secret-token-abcdef")
    jobs_root = tmp_path / "jobs"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    png = _img_bytes("PNG")
    with TestClient(create_app(str(jobs_root), api_workers=1)) as c:
        r = c.post("/jobs", files={"image": ("a.png", png, "image/png")},
                   data={"provider": "openai", "model": "gpt-test", "paused": "true"},
                   headers={"Authorization": "Bearer secret-token-abcdef"})
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert c.get(f"/jobs/{job_id}/input").status_code == 401
        assert c.get(f"/jobs/{job_id}/input", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = c.get(f"/jobs/{job_id}/input?token=secret-token-abcdef")
        assert ok.status_code == 200 and ok.content == png
        ok2 = c.get(f"/jobs/{job_id}/input", headers={"X-API-Key": "secret-token-abcdef"})
        assert ok2.status_code == 200 and ok2.content == png


def test_input_endpoint_404_when_no_input_image(tmp_path: Path, monkeypatch):
    jobs_root = tmp_path / "jobs"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    png = _img_bytes("PNG")
    with TestClient(create_app(str(jobs_root), api_workers=1)) as c:
        job_id = _upload_paused(c, "a.png", png, "image/png")
        (jobs_root / job_id / "input.png").unlink()
        assert "input" not in c.get(f"/jobs/{job_id}").json()["files"]
        assert c.get(f"/jobs/{job_id}/input").status_code == 404


def test_resolve_input_rejects_path_traversal_in_request_json(tmp_path: Path):
    job = tmp_path / "job"
    job.mkdir()
    secret = tmp_path / "secret.png"
    secret.write_bytes(_img_bytes("PNG"))
    (job / "request.json").write_text(json.dumps({"image_filename": "../secret.png"}))
    assert _resolve_job_input_image(job) is None
    (job / "request.json").write_text(json.dumps({"image_filename": str(secret)}))
    assert _resolve_job_input_image(job) is None
    link = job / "input.png"
    link.symlink_to(secret)
    assert _resolve_job_input_image(job) is None


def test_dashboard_uses_input_fallback_for_thumbnails():
    html = (Path(__file__).resolve().parents[1] / "sculta_gen" / "assets" / "dashboard.html").read_text(encoding="utf-8")
    assert 'thumb(f["input_normalized.png"] || f["input"], "input")' in html
    assert 'f["input_normalized.png"] || f["input"] || ""' in html
