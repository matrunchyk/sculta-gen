import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sculta_gen.pipeline import extract_code, normalize_image, prompt_iter1
from sculta_gen.providers import get_provider
from sculta_gen.providers.anthropic_provider import parse_anthropic_stream
from sculta_gen.providers.base import ProviderError
from sculta_gen.providers.gemini_provider import parse_gemini_stream
from sculta_gen.providers.openai_provider import parse_openai_stream

F = chr(96) * 3


@pytest.fixture
def png(tmp_path):
    p = tmp_path / "in.png"
    Image.new("RGB", (64, 32), (200, 30, 30)).save(p)
    return str(p)


def msgs(png):
    return [{"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image", "path": png}]}]


def test_openai_request(png):
    p = get_provider("openai", api_key="k")
    url, h, body = p.build_request("SYS", msgs(png), "gpt-x", 1234, "high")
    assert url == "https://api.openai.com/v1/chat/completions"
    assert h["Authorization"] == "Bearer k"
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
    assert body["max_completion_tokens"] == 1234 and body["reasoning_effort"] == "high"
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    parts = body["messages"][1]["content"]
    assert parts[0] == {"type": "text", "text": "hi"}
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    _, _, body2 = p.build_request("SYS", msgs(png), "gpt-x", None, None)
    assert "reasoning_effort" not in body2 and body2["max_completion_tokens"] == 64000


def test_openai_sse():
    code = F + "sculta\na = box(1,1,1)\n" + F
    chunks = [
        {"model": "gpt-x", "choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": F + "sculta\n"}}]},
        {"choices": [{"delta": {"content": "a = box(1,1,1)\n" + F}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                                  "prompt_tokens_details": {"cached_tokens": 4},
                                  "completion_tokens_details": {"reasoning_tokens": 2}}},
    ]
    lines = []
    for c in chunks:
        lines += ["data: " + json.dumps(c), ""]
    lines += ["data: [DONE]", ""]
    r = parse_openai_stream(lines)
    assert r.text == code
    assert r.usage["input_tokens"] == 10 and r.usage["output_tokens"] == 5
    assert r.usage["cached_tokens"] == 4 and r.usage["reasoning_tokens"] == 2
    assert r.finish_reason == "stop"


def test_anthropic_request(png):
    p = get_provider("claude", api_key="k")
    url, h, body = p.build_request("SYS", msgs(png), "claude-x", None, "high")
    assert url == "https://api.anthropic.com/v1/messages"
    assert h["x-api-key"] == "k" and h["anthropic-version"] == "2023-06-01"
    assert body["system"] == "SYS" and body["stream"] is True
    assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": "high"}
    assert body["max_tokens"] == 64000
    img = body["messages"][0]["content"][1]
    assert img["type"] == "image" and img["source"]["media_type"] == "image/png" and img["source"]["data"]


def test_anthropic_sse():
    ev = [
        ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {"input_tokens": 100, "cache_read_input_tokens": 20}}}),
        ("content_block_start", {"type": "content_block_start", "content_block": {"type": "thinking"}}),
        ("content_block_delta", {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
        ("content_block_delta", {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello "}}),
        ("content_block_delta", {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    lines = []
    for e, d in ev:
        lines += [f"event: {e}", "data: " + json.dumps(d), ""]
    r = parse_anthropic_stream(lines)
    assert r.text == "hello world"
    assert r.usage["input_tokens"] == 120 and r.usage["cached_tokens"] == 20
    assert r.usage["output_tokens"] == 7 and r.usage["total_tokens"] == 127
    assert r.finish_reason == "end_turn"
    with pytest.raises(ConnectionError):
        parse_anthropic_stream(lines[:-3])


def test_gemini_request(png):
    p = get_provider("gemini", api_key="k")
    url, h, body = p.build_request("SYS", msgs(png), "gemini-x", 5000, "high")
    assert url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-x:streamGenerateContent?alt=sse"
    assert h["x-goog-api-key"] == "k" and "k" not in url
    assert body["systemInstruction"]["parts"][0]["text"] == "SYS"
    parts = body["contents"][0]["parts"]
    assert parts[0] == {"text": "hi"}
    assert parts[1]["inlineData"]["mimeType"] == "image/png"
    assert body["generationConfig"] == {"maxOutputTokens": 5000, "thinkingConfig": {"thinkingLevel": "high"}}
    _, _, b2 = p.build_request("SYS", msgs(png), "gemini-x", None, "2048")
    assert b2["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 2048}


def test_gemini_sse():
    chunks = [
        {"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}, {"text": F + "sculta\n"}]}}]},
        {"candidates": [{"content": {"parts": [{"text": "a = box(1,1,1)\n" + F}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 9, "thoughtsTokenCount": 11, "totalTokenCount": 50},
         "modelVersion": "gemini-x"},
    ]
    lines = []
    for c in chunks:
        lines += ["data: " + json.dumps(c), ""]
    r = parse_gemini_stream(lines)
    assert r.text == F + "sculta\na = box(1,1,1)\n" + F
    assert r.usage["input_tokens"] == 30 and r.usage["output_tokens"] == 20
    assert r.usage["reasoning_tokens"] == 11 and r.usage["total_tokens"] == 50
    assert extract_code(r.text).strip() == "a = box(1,1,1)"


def test_http_error_does_not_leak_key(png):
    def handler(request):
        return httpx.Response(401, json={"error": {"message": "bad key k-secret-123"}})
    p = get_provider("openai", api_key="k-secret-123", transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as e:
        p.generate("S", msgs(png), "m")
    assert "k-secret-123" not in str(e.value) and "401" in str(e.value)


def test_generate_via_mock_transport(png):
    seen = {}
    def handler(request):
        seen["body"] = json.loads(request.content)
        sse = ('data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
               'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}\n\n'
               'data: [DONE]\n\n')
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
    p = get_provider("openai", api_key="k", transport=httpx.MockTransport(handler))
    text, usage = p.generate("S", msgs(png), "m")
    assert text == "ok" and usage["total_tokens"] == 2 and seen["body"]["stream"] is True


def test_normalize_collage(tmp_path):
    src = tmp_path / "collage.jpg"
    Image.new("RGB", (4000, 1000), (1, 2, 3)).save(src)
    dst = tmp_path / "n.png"
    info = normalize_image(str(src), str(dst), 1600)
    assert info["normalized_size"] == [1600, 400]
    with Image.open(dst) as im:
        assert im.format == "PNG" and im.mode == "RGB"
    rgba = tmp_path / "a.webp"
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(rgba)
    normalize_image(str(rgba), str(tmp_path / "b.png"))
    with Image.open(tmp_path / "b.png") as im:
        assert im.getpixel((0, 0)) == (255, 255, 255)


def test_prompt_mentions_collage():
    t = prompt_iter1("CHEAT", "auto", "a chair")
    assert "multi-view collage" in t and "single 3D view" in t and "a chair" in t and "CHEAT" in t


def test_unknown_provider():
    with pytest.raises(ValueError):
        get_provider("nope")


# ---------------- server / path traversal ----------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen.server import create_app
    app = create_app(str(tmp_path / "jobs"))
    with TestClient(app) as c:
        yield c, tmp_path / "jobs"


def _mkjob(jobs, status="completed"):
    jid = "a" * 32
    d = jobs / jid / "out"
    d.mkdir(parents=True)
    (jobs / jid / "job.json").write_text(json.dumps({"job_id": jid, "status": status}))
    (d / "model.glb").write_bytes(b"glTF-fake")
    (d / "secret.txt").write_text("nope")
    (jobs / "secret.txt").write_text("nope")
    return jid


def test_health(client):
    c, _ = client
    r = c.get("/health")
    assert r.status_code == 200
    assert r.json()["providers"] == ["openai", "anthropic", "gemini"]


def test_file_allowlist_and_traversal(client):
    c, jobs = client
    jid = _mkjob(jobs)
    assert c.get(f"/jobs/{jid}/files/model.glb").content == b"glTF-fake"
    for bad in ["secret.txt", "job.json", "..%2Fjob.json", "..%2F..%2Fsecret.txt", "%2e%2e%2fsecret.txt",
                "....//secret.txt", "..", "%2Fetc%2Fpasswd", "model.glb%00.txt"]:
        r = c.get(f"/jobs/{jid}/files/{bad}", follow_redirects=False)
        # a bare ".." is normalized client-side to the job status route; anything else must be rejected
        assert r.status_code in (404, 400, 422, 307) or (bad == ".." and r.status_code == 200
                                                          and "gltf" not in r.headers.get("content-type", "")), (bad, r.status_code)
        assert b"nope" not in r.content
    for badid in ["..", "%2e%2e", "xyz", "a" * 31, "..%2F" + "a" * 29]:
        assert c.get(f"/jobs/{badid}").status_code == 404


def test_post_validation(client, png):
    c, _ = client
    with open(png, "rb") as f:
        r = c.post("/jobs", files={"image": ("in.txt", f, "text/plain")}, data={"provider": "openai", "model": "m"})
    assert r.status_code == 400
    with open(png, "rb") as f:
        r = c.post("/jobs", files={"image": ("in.png", f, "image/png")}, data={"provider": "bogus", "model": "m"})
    assert r.status_code == 400


# ---------------- dashboard / log / live logging ----------------
def test_dashboard_disabled_by_default(client):
    c, _ = client
    assert c.get("/dashboard").status_code == 404
    h = c.get("/health").json()
    assert h["dashboard"] is False


def test_dashboard_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen.server import create_app
    with TestClient(create_app(str(tmp_path / "jobs"), dashboard=True)) as c:
        r = c.get("/dashboard")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert "<title>sculta-gen dashboard</title>" in r.text and "viewerHost" in r.text and "esm.sh/three" in r.text
        assert c.get("/health").json()["dashboard"] is True


def test_dashboard_cli_flag_and_env(monkeypatch):
    from sculta_gen.cli import build_parser, resolve_dashboard
    monkeypatch.delenv("SCULTA_DASHBOARD", raising=False)
    assert resolve_dashboard(build_parser().parse_args(["--serve"]).dashboard) is False
    for v in ("1", "true", "YES", "yes"):
        monkeypatch.setenv("SCULTA_DASHBOARD", v)
        assert resolve_dashboard(build_parser().parse_args(["--serve"]).dashboard) is True
    monkeypatch.setenv("SCULTA_DASHBOARD", "0")
    assert resolve_dashboard(build_parser().parse_args(["--serve"]).dashboard) is False
    assert resolve_dashboard(build_parser().parse_args(["--serve", "--dashboard"]).dashboard) is True


def test_job_log_endpoint(client):
    c, jobs = client
    jid = _mkjob(jobs)
    r = c.get(f"/jobs/{jid}/log")
    assert r.status_code == 200 and r.text == ""  # job exists, no log yet
    (jobs / jid / "job.log").write_text("2026-12-25 00:00:00 START job=x\nline2\n")
    r = c.get(f"/jobs/{jid}/log")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "START job=x" in r.text and "line2" in r.text
    assert c.get("/jobs/" + "b" * 32 + "/log").status_code == 404
    for badid in ["..", "%2e%2e", "xyz", "a" * 31]:
        assert c.get(f"/jobs/{badid}/log").status_code == 404


def test_job_log_tail_is_bounded(client):
    c, jobs = client
    jid = _mkjob(jobs)
    (jobs / jid / "job.log").write_text("".join(f"line {i}\n" for i in range(20000)))
    r = c.get(f"/jobs/{jid}/log?tail_bytes=1000")
    assert r.status_code == 200
    assert r.text.startswith("... (earlier log truncated)") and r.text.rstrip().endswith("line 19999")
    assert len(r.text) < 1200


def test_input_normalized_allowlisted_and_traversal(client):
    c, jobs = client
    jid = _mkjob(jobs)
    assert c.get(f"/jobs/{jid}/files/input_normalized.png").status_code == 404  # not produced yet
    (jobs / jid / "out" / "input_normalized.png").write_bytes(b"\x89PNG-fake")
    r = c.get(f"/jobs/{jid}/files/input_normalized.png")
    assert r.status_code == 200 and r.content == b"\x89PNG-fake"
    assert c.get(f"/jobs/{jid}").json()["files"]["input_normalized.png"] == f"/jobs/{jid}/files/input_normalized.png"
    # symlink escaping the job dir is refused
    os.symlink(jobs / "secret.txt", jobs / jid / "out" / "preview_sheet.png")
    r = c.get(f"/jobs/{jid}/files/preview_sheet.png")
    assert r.status_code == 404 and b"nope" not in r.content
    os.symlink(jobs / "secret.txt", jobs / jid / "job.log")
    r = c.get(f"/jobs/{jid}/log")
    assert b"nope" not in r.content


def test_job_list_has_details(client):
    c, jobs = client
    jid = _mkjob(jobs)
    lst = c.get("/jobs").json()
    assert lst and lst[0]["job_id"] == jid and "files" in lst[0] and "status" in lst[0]


def _wait(c, jid, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = c.get(f"/jobs/{jid}").json()
        if j["status"] in ("completed", "failed"):
            return j
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_server_job_logging_live(tmp_path, monkeypatch, png, capsys):
    import threading
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen import server
    started, release = threading.Event(), threading.Event()

    def fake_generate(image_path, opts, progress=None, log=None):
        log("iter 1: calling openai/m...")
        started.set()
        release.wait(10)
        log("iter 1: response received")
        with open(os.path.join(opts.out_dir, "model.glb"), "wb") as f:
            f.write(b"glTF")
        return {"final_iteration": 1, "glb": {"faces": 12, "watertight": True, "glb_bytes": 4}}

    monkeypatch.setattr(server, "generate_model", fake_generate)
    with TestClient(server.create_app(str(tmp_path / "jobs"))) as c:
        with open(png, "rb") as f:
            r = c.post("/jobs", files={"image": ("in.png", f, "image/png")},
                       data={"provider": "openai", "model": "m", "iters": "1"})
        assert r.status_code == 202
        jid = r.json()["job_id"]
        assert started.wait(10)
        # job.log exists while the (first) LLM call is still running
        logp = tmp_path / "jobs" / jid / "job.log"
        assert logp.exists()
        live = c.get(f"/jobs/{jid}/log")
        assert live.status_code == 200 and "QUEUED job=" + jid in live.text and "START job=" + jid in live.text
        release.set()
        j = _wait(c, jid)
        assert j["status"] == "completed"
        text = c.get(f"/jobs/{jid}/log").text
        assert "DONE job=" + jid in text and "status=completed" in text
    out = capsys.readouterr().out
    assert f"[job {jid[:8]}] START job={jid}" in out
    assert f"[job {jid[:8]}] iter 1: calling openai/m..." in out
    assert f"[job {jid[:8]}] DONE job={jid}" in out


def test_server_job_logging_failure(tmp_path, monkeypatch, png):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen import server

    def boom(image_path, opts, progress=None, log=None):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(server, "generate_model", boom)
    with TestClient(server.create_app(str(tmp_path / "jobs"))) as c:
        with open(png, "rb") as f:
            jid = c.post("/jobs", files={"image": ("in.png", f, "image/png")},
                         data={"provider": "openai", "model": "m"}).json()["job_id"]
        assert _wait(c, jid)["status"] == "failed"
        text = c.get(f"/jobs/{jid}/log").text
        assert "FAILED: " in text and "kaboom" in text and "status=failed" in text


def test_pipeline_logs_calls_compile_and_render(tmp_path, png, monkeypatch):
    from sculta_gen import pipeline
    from sculta_gen.pipeline import GenOptions, generate_model

    class FakeProvider:
        name = "openai"
        def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
            if on_progress:
                on_progress({"elapsed_s": 15.2, "chars": 4200})
            return F + "sculta\na = box(1,1,1)\n" + F, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                                                     "elapsed_s": 1.5, "finish_reason": "stop"}

    class FakeRunner:
        binary = "/fake/sculta"
        n = 0
        def compile_script(self, path, glb):
            FakeRunner.n += 1
            if FakeRunner.n == 1:
                return False, "error: line 1: boom", None
            open(glb, "wb").write(b"glTF")
            return True, "", {}
        def render_hero(self, s, i, out):
            open(out, "wb").write(b"x"); return True
        def render_sheet(self, s, i, out):
            open(out, "wb").write(b"x"); return True
        def inspect_glb(self, g, s=None):
            return {"faces": 6, "parts": 1, "instances": 1, "watertight": True, "glb_bytes": 4}

    monkeypatch.setattr(pipeline, "get_provider", lambda name: FakeProvider())
    monkeypatch.setattr(pipeline, "ScultaRunner", lambda b=None: FakeRunner())
    logs = []
    m = generate_model(png, GenOptions(provider="openai", model="m", out_dir=str(tmp_path / "o"), iters=1),
                       log=logs.append)
    assert m["status"] == "completed"
    j = "\n".join(logs)
    for needle in ["iter 1: calling openai/m...", "iter 1: streaming... 4200 chars (15s)",
                   "iter 1: response received in 1.5s", "iter 1: running sculta eval...",
                   "iter 1: sculta eval FAILED", "iter 1: repair attempt 1/3",
                   "iter 1 repair 1: calling openai/m...", "iter 1 repair 1: sculta eval ok",
                   "iter 1: rendering hero + 4-view sheet...", "iter 1: render done"]:
        assert needle in j, needle


def test_stream_heartbeat_counts_chars():
    import threading
    from sculta_gen.providers.base import BaseProvider
    chunks = [
        {"choices": [{"delta": {"content": "hello "}}]},
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        {"candidates": [{"content": {"parts": [{"text": "world"}]}}]},
        {"choices": [{"delta": {"content": "!"}, "finish_reason": "stop"}]},
    ]
    sse = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
    beats = []
    got = threading.Event()

    def on_progress(info):
        beats.append(info)
        got.set()

    def handler(request):
        # hold the stream open until at least one heartbeat fired
        def gen():
            got.wait(5)
            yield sse.encode()
        return httpx.Response(200, content=gen(), headers={"content-type": "text/event-stream"})

    class P(BaseProvider):
        name = "openai"
        env_key = "OPENAI_API_KEY"
        heartbeat_s = 0.05
        def build_request(self, system, messages, model, max_tokens=None, effort=None):
            return "https://example.test/v1", {}, {}
        def parse_stream(self, lines):
            from sculta_gen.providers.openai_provider import parse_openai_stream
            return parse_openai_stream(lines)

    p = P(api_key="k", transport=httpx.MockTransport(handler))
    text, usage = p.generate("S", [], "m", on_progress=on_progress)
    assert text == "hello !"
    assert beats and "elapsed_s" in beats[0] and "chars" in beats[0]
    # old signature still works
    got.set()
    text2, _ = p.generate("S", [], "m")
    assert text2 == "hello !"


def test_delta_chars():
    from sculta_gen.providers.base import _delta_chars
    assert _delta_chars('data: {"choices":[{"delta":{"content":"abcd"}}]}') == 4
    assert _delta_chars(b'data: {"delta":{"type":"text_delta","text":"xy"}}') == 2
    assert _delta_chars('data: [DONE]') == 0 and _delta_chars("event: ping") == 0
    assert _delta_chars("data: {bad json") == 0


def test_logs_never_contain_secrets(tmp_path, monkeypatch, png, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-SECRETVALUE-123456")
    from sculta_gen import server
    from sculta_gen.server import scrub_secrets

    def leaky(image_path, opts, progress=None, log=None):
        log("debug Authorization: Bearer sk-test-SECRETVALUE-123456")
        raise RuntimeError("upstream said key sk-test-SECRETVALUE-123456 is bad; x-api-key: abcdef123456")

    monkeypatch.setattr(server, "generate_model", leaky)
    with TestClient(server.create_app(str(tmp_path / "jobs"))) as c:
        with open(png, "rb") as fh:
            jid = c.post("/jobs", files={"image": ("in.png", fh, "image/png")},
                         data={"provider": "openai", "model": "m"}).json()["job_id"]
        j = _wait(c, jid)
        text = c.get(f"/jobs/{jid}/log").text
    out = capsys.readouterr().out
    for blob in (text, out, j.get("error") or ""):
        assert "SECRETVALUE" not in blob and "abcdef123456" not in blob, blob
    assert "[REDACTED]" in text
    assert "hunter2hunter2" not in scrub_secrets("Authorization: Bearer hunter2hunter2")


def test_provider_stream_error_scrubs_key():
    def handler(request):
        sse = 'data: {"error": {"message": "bad key k-secret-xyz"}}\n\n'
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
    p = get_provider("openai", api_key="k-secret-xyz", transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as e:
        p.generate("S", [], "m")
    assert "k-secret-xyz" not in str(e.value)


# ---------------- v0.3.0: 3-page dashboard + iterations ----------------
DASH_ROUTES = ["/dashboard", "/dashboard/settings", "/dashboard/jobs/" + "a" * 32]


def test_dashboard_routes_disabled(client):
    c, _ = client
    for route in DASH_ROUTES:
        assert c.get(route).status_code == 404, route


def test_dashboard_routes_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen.server import create_app
    with TestClient(create_app(str(tmp_path / "jobs"), dashboard=True)) as c:
        for route in DASH_ROUTES:
            r = c.get(route)
            assert r.status_code == 200, route
            assert r.headers["content-type"].startswith("text/html")
            assert "<title>sculta-gen dashboard</title>" in r.text
        h = c.get("/health").json()
        assert h["dashboard"] is True and h["workers"] == 2 and h["version"] == "0.6.0"


def _mkiters(jobs, jid):
    it = jobs / jid / "out" / "iterations"
    it.mkdir(parents=True)
    for n in (1, 2):
        (it / f"v{n}_sheet.png").write_bytes(b"sheet%d" % n)
        (it / f"v{n}_hero.png").write_bytes(b"hero%d" % n)
        (it / f"v{n}.sculta").write_text("a = box(1,1,1)")
        (it / f"v{n}_eval.json").write_text(json.dumps({"compiled": True, "repairs": 0, "glb": {"faces": 100 * n}}))
    (it / "v2_repair1.sculta").write_text("x")
    (it / "v1_response.txt").write_text("secret-response")
    return it


def test_iterations_listing_and_files(client):
    c, jobs = client
    jid = _mkjob(jobs)
    assert c.get(f"/jobs/{jid}/iterations").json() == []
    _mkiters(jobs, jid)
    lst = c.get(f"/jobs/{jid}/iterations").json()
    assert [x["iteration"] for x in lst] == [1, 2]
    assert lst[0]["sheet_url"] == f"/jobs/{jid}/iterations/v1_sheet.png"
    assert lst[1]["hero_url"] == f"/jobs/{jid}/iterations/v2_hero.png"
    assert lst[1]["eval"]["glb"]["faces"] == 200 and lst[1]["repairs"] == 1
    assert c.get(f"/jobs/{jid}/iterations/v2_sheet.png").content == b"sheet2"
    assert c.get(f"/jobs/{jid}/iterations/v1_hero.png").content == b"hero1"
    r = c.get(f"/jobs/{jid}/iterations/v1_eval.json")
    assert r.status_code == 200 and r.json()["compiled"] is True
    assert c.get(f"/jobs/{jid}/iterations/v9_sheet.png").status_code == 404
    assert c.get("/jobs/" + "b" * 32 + "/iterations").status_code == 404


def test_iteration_files_traversal_rejected(client):
    c, jobs = client
    jid = _mkjob(jobs)
    it = _mkiters(jobs, jid)
    (jobs / jid / "out" / "v1_sheet.png").write_text("nope")
    for bad in ["v1_response.txt", "v1.sculta", "v1.glb", "v2_repair1.sculta", "..%2Fmodel.glb",
                "..%2F..%2Fjob.json", "%2e%2e%2f%2e%2e%2fsecret.txt", "..%2Fv1_sheet.png",
                "v1_sheet.png%00.txt", "%2Fetc%2Fpasswd", "v1_sheet.png.bak", "V1_sheet.png"]:
        r = c.get(f"/jobs/{jid}/iterations/{bad}", follow_redirects=False)
        assert r.status_code in (404, 400, 422, 307), (bad, r.status_code)
        assert b"nope" not in r.content and b"secret-response" not in r.content
    # symlink escaping the job dir is refused
    os.remove(it / "v1_hero.png")
    os.symlink(jobs / "secret.txt", it / "v1_hero.png")
    r = c.get(f"/jobs/{jid}/iterations/v1_hero.png")
    assert r.status_code == 404 and b"nope" not in r.content
    lst = c.get(f"/jobs/{jid}/iterations").json()
    assert lst[0]["hero_url"] is None


# ---------------- v0.4.0: rig ----------------
SCULTA_TEST_BIN = os.environ.get("SCULTA_BIN") or "/workspace/sculta-test/sculta/target/release/sculta"

RIG_VEHICLE = """
body = box(4, 1.8, 0.9) | move(0, 0, 0.85) | mat("paint_primary", color=(0.92, 0.70, 0.10), metallic=0.2, roughness=0.4)
door_fl = box(0.06, 0.9, 0.7) | move(0.05, -0.93, 0.95) | mat("paint_primary", color=(0.92, 0.70, 0.10), metallic=0.2, roughness=0.4) | pivot((0.5, -0.93, 0.95))
wheel_fl = cyl(0.4, 0.3) | rot(90, 0, 0) | move(1.25, -1.0, 0.4) | mat("rubber", color=(0.05, 0.05, 0.05), roughness=0.9) | pivot((1.25, -1.0, 0.4))
lamp_l = box(0.08, 0.3, 0.18) | move(2.0, -0.6, 1.0) | mat("light_headlight", color=(1, 1, 0.9), emissive=(1, 0.95, 0.8), emissive_strength=3)
turret = cyl(0.55, 0.35) | move(-0.6, 0, 2.2) | mat("paint_primary", color=(0.92, 0.70, 0.10), metallic=0.2, roughness=0.4) | group("turret", pivot=(-0.6, 0, 2.02))
barrel = cyl(0.06, 1.6) | rot(0, 90, 0) | move(0.2, 0, 2.2) | mat("steel", color=(0.3, 0.3, 0.32), metallic=0.8, roughness=0.3) | group("turret/barrel", pivot=(-0.05, 0, 2.2))
beacon = cyl(0.08, 0.12) | move(-0.9, 0, 2.4) | mat("beacon_amber", color=(1, 0.6, 0.05), emissive=(1, 0.55, 0), emissive_strength=4) | group("turret")
"""

RIG_JSON = {
    "space": "sculta_z_up",
    "nodes": {
        "door_fl": {"label": "Front-Left Door", "tags": ["door", "movable"],
                    "motion": {"type": "hinge", "axis": "z", "min": 0, "max": 70, "unit": "deg"}},
        "wheel_fl": {"label": "Front-Left Wheel", "tags": ["wheel"],
                     "motion": {"type": "spin", "axis": "y", "speed": 1.0}},
        "window_fl": {"label": "Front-Left Window", "tags": ["window"],
                      "motion": {"type": "slide", "axis": "z", "min": -0.45, "max": 0, "unit": "m"}},
        "turret": {"label": "Turret", "tags": ["turret"],
                   "motion": {"type": "hinge", "axis": "z", "min": -180, "max": 180, "unit": "deg"}},
        "barrel": {"label": "Barrel", "motion": {"type": "hinge", "axis": "y", "min": -10, "max": 35}},
        "ghost_part": {"motion": {"type": "hinge", "axis": "x"}},
    },
    "materials": {
        "paint_primary": {"label": "Body Paint", "tags": ["paintable"]},
        "light_headlight": {"label": "Headlights", "tags": ["emissive", "headlight"],
                            "light": {"role": "headlight", "color": "#fff4d6", "intensity": 3.0, "mode": "toggle"}},
        "beacon_amber": {"label": "Roof Beacon", "tags": ["emissive", "beacon"],
                         "light": {"role": "beacon", "color": "#ff9500", "intensity": 4.0, "mode": "blink"}},
        "no_such_material": {"tags": ["paintable"]},
    },
}


def test_extract_rig_and_code():
    from sculta_gen.pipeline import extract_code
    from sculta_gen.rig import extract_rig
    resp = ("Blueprint...\n" + F + "sculta\nbody = box(1,1,1)\n" + F + "\nRig:\n" + F + "rig\n"
            + json.dumps(RIG_JSON) + "\n" + F + "\n")
    assert extract_code(resp).strip() == "body = box(1,1,1)"
    rig = extract_rig(resp)
    assert rig and "door_fl" in rig["nodes"]
    # rig block first, sculta second
    resp2 = F + "rig\n{\"nodes\": {}}\n" + F + "\n" + F + "sculta\nx = box(1,1,1)\n" + F
    assert extract_code(resp2).strip() == "x = box(1,1,1)"
    # unlabelled script block + rig block: rig is never taken as the script
    resp3 = F + "\ny = box(2,2,2)\n" + F + "\n" + F + "rig\n{}\n" + F
    assert extract_code(resp3).strip() == "y = box(2,2,2)"
    assert extract_code(F + "rig\n{}\n" + F) == ""
    # malformed rig JSON degrades cleanly
    assert extract_rig(F + "sculta\nx = 1\n" + F + "\n" + F + "rig\n{not json\n" + F) is None
    assert extract_rig("no blocks at all") is None
    # json fence with nodes/materials is accepted
    assert extract_rig(F + "json\n{\"materials\": {}}\n" + F) == {"materials": {}}
    # trailing commas tolerated
    assert extract_rig(F + "rig\n{\"nodes\": {},}\n" + F) == {"nodes": {}}


def test_axis_conversion_sculta_to_gltf():
    from sculta_gen.rig import convert_motion, sculta_to_gltf_vec
    assert sculta_to_gltf_vec((1, 0, 0)) == (1, 0, 0)
    assert sculta_to_gltf_vec((0, 1, 0)) == (0, 0, -1)
    assert sculta_to_gltf_vec((0, 0, 1)) == (0, 1, 0)
    m = convert_motion({"type": "hinge", "axis": "z", "min": 0, "max": 70}, "sculta_z_up")
    assert m["axis"] == "y" and m["min"] == 0 and m["max"] == 70
    m = convert_motion({"type": "spin", "axis": "y", "speed": 1.0}, "sculta_z_up")
    assert m["axis"] == "z" and m["speed"] == -1.0  # sculta +Y -> glTF -Z: positive spin reversed
    m = convert_motion({"type": "hinge", "axis": "y", "min": -10, "max": 35}, "sculta_z_up")
    assert m["axis"] == "z" and m["min"] == -35 and m["max"] == 10
    m = convert_motion({"type": "slide", "axis": "z", "min": -0.45, "max": 0}, "sculta_z_up")
    assert m["axis"] == "y" and m["min"] == -0.45 and m["max"] == 0
    m = convert_motion({"type": "spin", "axis": "y", "speed": 1.0}, "gltf_y_up")
    assert m["axis"] == "y" and m["speed"] == 1.0
    m = convert_motion({"type": "hinge", "axis": [0, 1, 0], "min": 0, "max": 30}, "sculta_z_up")
    assert m["axis"] == "z" and m["min"] == -30 and m["max"] == 0


@pytest.mark.skipif(not os.path.exists(SCULTA_TEST_BIN), reason="sculta binary not available")
def test_apply_rig_real_sculta_glb(tmp_path):
    import struct
    import subprocess
    from sculta_gen.rig import apply_rig_to_glb, read_glb
    src = tmp_path / "vehicle.sculta"
    src.write_text(RIG_VEHICLE)
    glb = tmp_path / "model.glb"
    r = subprocess.run([SCULTA_TEST_BIN, "eval", "--scene", str(src), "-o", str(glb)], capture_output=True, text=True)
    assert glb.exists(), r.stdout + r.stderr
    before, _ = read_glb(str(glb))
    sculta_extras_before = {n.get("name"): json.loads(json.dumps(n.get("extras"))) for n in before["nodes"]}
    logs = []
    rig = apply_rig_to_glb(str(glb), RIG_JSON, str(tmp_path / "rig.json"), log=logs.append)
    assert rig is not None
    assert set(rig["nodes"]) == {"door_fl", "wheel_fl", "turret", "barrel"}  # window_fl / ghost_part dropped
    assert set(rig["materials"]) == {"paint_primary", "light_headlight", "beacon_amber"}
    assert rig["space"] == "gltf_y_up"
    assert rig["nodes"]["wheel_fl"]["motion"]["axis"] == "z" and rig["nodes"]["wheel_fl"]["motion"]["speed"] == -1.0
    assert rig["nodes"]["barrel"]["motion"]["axis"] == "z"
    assert rig["nodes"]["door_fl"]["motion"]["axis"] == "y"
    saved = json.loads((tmp_path / "rig.json").read_text())
    assert saved == rig
    # raw GLB structure valid
    data = glb.read_bytes()
    magic, ver, length = struct.unpack_from("<III", data, 0)
    assert magic == 0x46546C67 and ver == 2 and length == len(data)
    jl, jt = struct.unpack_from("<II", data, 12)
    assert jt == 0x4E4F534A and jl % 4 == 0 and 20 + jl <= len(data)
    g = json.loads(data[20:20 + jl])
    assert g["asset"]["extras"]["sculta_rig_version"] == 1
    assert g["asset"]["extras"]["sculta_yup"] is True
    by_name = {}
    for n in g["nodes"]:
        by_name.setdefault(n.get("name"), []).append(n)
    door = by_name["door_fl"][0]
    assert door["extras"]["sculta"] == sculta_extras_before["door_fl"]["sculta"]
    assert door["extras"]["game"]["motion"]["type"] == "hinge" and "door" in door["extras"]["tags"]
    turret_groups = [n for n in by_name["turret"] if n.get("children")]
    assert turret_groups and turret_groups[0]["extras"]["game"]["motion"]["axis"] == "y"
    mats = {m["name"]: m for m in g["materials"]}
    assert mats["paint_primary"]["extras"]["game"]["tags" if "tags" in mats["paint_primary"]["extras"]["game"] else "label"]
    assert "paintable" in mats["paint_primary"]["extras"]["tags"]
    assert mats["beacon_amber"]["extras"]["game"]["light"]["mode"] == "blink"
    assert "emissiveFactor" in mats["beacon_amber"]
    # readable by sculta inspect
    ins = subprocess.run([SCULTA_TEST_BIN, "inspect", "--json", str(glb)], capture_output=True, text=True)
    assert ins.returncode == 0, ins.stdout + ins.stderr
    assert any("matched=4" in s for s in logs)


@pytest.mark.skipif(not os.path.exists(SCULTA_TEST_BIN), reason="sculta binary not available")
def test_rig_axis_matches_exported_pivot(tmp_path):
    # a pivot point on sculta +Y must land on glTF -Z, matching the axis conversion
    import subprocess
    from sculta_gen.rig import read_glb
    src = tmp_path / "m.sculta"
    src.write_text("a = box(0.2,0.2,0.2) | move(0,3,0) | pivot((0,3,0))\nb = box(0.2,0.2,0.2) | move(0,0,3) | pivot((0,0,3))\n")
    glb = tmp_path / "m.glb"
    subprocess.run([SCULTA_TEST_BIN, "eval", "--scene", str(src), "-o", str(glb)], capture_output=True, text=True)
    g, _ = read_glb(str(glb))
    t = {n["name"]: n.get("translation") for n in g["nodes"]}
    assert t["a"][2] < -2.9 and abs(t["a"][1]) < 1e-5
    assert t["b"][1] > 2.9 and abs(t["b"][2]) < 1e-5


def test_server_serves_rig_json(client):
    c, jobs = client
    jid = _mkjob(jobs)
    assert "rig.json" not in c.get(f"/jobs/{jid}").json()["files"]
    assert c.get(f"/jobs/{jid}/files/rig.json").status_code == 404
    (jobs / jid / "out" / "rig.json").write_text(json.dumps({"version": 1, "space": "gltf_y_up", "nodes": {}, "materials": {}}))
    r = c.get(f"/jobs/{jid}/files/rig.json")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert c.get(f"/jobs/{jid}").json()["files"]["rig.json"] == f"/jobs/{jid}/files/rig.json"


# ---------------- v0.4.0: cost estimation ----------------
def test_pricing_known_model_and_cached_discount(monkeypatch):
    monkeypatch.delenv("SCULTA_PRICING_JSON", raising=False)
    from sculta_gen.pricing import cost_breakdown, estimate_cost, get_pricing
    assert get_pricing("openai", "gpt-6.1-terra")["input"] == 1.00
    # 10k input of which 4k cached, 2k output: 6000*1.00 + 4000*0.05 + 2000*5.00 per 1M
    u = {"input_tokens": 10000, "cached_tokens": 4000, "output_tokens": 2000}
    b = cost_breakdown("openai", "gpt-6.1-terra", u)
    assert b["input_usd"] == pytest.approx(0.006)
    assert b["cached_usd"] == pytest.approx(0.0002)
    assert b["output_usd"] == pytest.approx(0.010)
    assert b["total_usd"] == pytest.approx(0.0162)
    assert estimate_cost("openai", "gpt-6.1-terra", u) == pytest.approx(0.0162)
    # cached tokens are cheaper than uncached ones
    assert estimate_cost("openai", "gpt-6-luna", {"input_tokens": 1000, "cached_tokens": 1000, "output_tokens": 0}) < \
        estimate_cost("openai", "gpt-6-luna", {"input_tokens": 1000, "cached_tokens": 0, "output_tokens": 0})
    # anthropic: normalized input includes cache reads and writes
    a = cost_breakdown("anthropic", "claude-opus-5-6", {"input_tokens": 3000, "uncached_input_tokens": 1000,
                                                        "cache_write_tokens": 1000, "cached_tokens": 1000,
                                                        "output_tokens": 1000})
    assert a["total_usd"] == pytest.approx((1000 * 4 + 1000 * 5 + 1000 * 0.2 + 1000 * 20) / 1e6)
    assert get_pricing("gemini", "gemini-4-neon")["output"] == 15.0


def test_pricing_unknown_model_is_none(monkeypatch):
    monkeypatch.delenv("SCULTA_PRICING_JSON", raising=False)
    from sculta_gen.pricing import cost_breakdown, estimate_cost, get_pricing
    assert get_pricing("openai", "totally-unknown-model") is None
    assert estimate_cost("openai", "totally-unknown-model", {"input_tokens": 10, "output_tokens": 10}) is None
    assert cost_breakdown("gemini", "gemini-9-imaginary", {"input_tokens": 10}) is None
    from sculta_gen.pipeline import _annotate_costs
    m = {"provider": "openai", "model": "totally-unknown-model",
         "calls": [{"tag": "v1", "input_tokens": 100, "output_tokens": 50}],
         "iterations": [{"iteration": 1}]}
    _annotate_costs(m)
    assert m["cost_usd"] is None and m["cost_breakdown"] is None
    assert m["calls"][0]["cost_usd"] is None and m["iterations"][0]["cost_usd"] is None


def test_pricing_override_env(monkeypatch, tmp_path):
    from sculta_gen.pricing import estimate_cost, get_pricing
    monkeypatch.setenv("SCULTA_PRICING_JSON", json.dumps({"openai": {"gpt-6-luna": {"input": 1, "cached_input": 1, "output": 1}},
                                                          "my-model": {"input": 2, "output": 6}}))
    assert get_pricing("openai", "gpt-6-luna")["input"] == 1
    assert estimate_cost("openai", "gpt-6-luna", {"input_tokens": 1_000_000, "output_tokens": 0}) == pytest.approx(1.0)
    assert estimate_cost("openai", "my-model", {"input_tokens": 500_000, "output_tokens": 500_000}) == pytest.approx(4.0)
    f = tmp_path / "prices.json"
    f.write_text(json.dumps({"anthropic": {"custom-claude": {"input": 3, "cached": 0.3, "output": 9}}}))
    monkeypatch.setenv("SCULTA_PRICING_JSON", str(f))
    assert get_pricing("anthropic", "custom-claude")["cached_input"] == 0.3
    assert get_pricing("openai", "gpt-6.1-terra")["input"] == 1.00  # built-ins still available
    monkeypatch.setenv("SCULTA_PRICING_JSON", "{broken")
    assert get_pricing("openai", "gpt-6.1-terra")["input"] == 1.00


def test_pipeline_metrics_cost_breakdown(monkeypatch):
    monkeypatch.delenv("SCULTA_PRICING_JSON", raising=False)
    from sculta_gen.pipeline import _annotate_costs
    m = {"provider": "openai", "model": "gpt-6.1-terra",
         "calls": [{"tag": "v1", "input_tokens": 1000, "cached_tokens": 0, "output_tokens": 1000, "elapsed_s": 2},
                   {"tag": "v1_repair1", "input_tokens": 2000, "cached_tokens": 1000, "output_tokens": 500, "elapsed_s": 1},
                   {"tag": "v2", "input_tokens": 3000, "cached_tokens": 0, "output_tokens": 1000, "elapsed_s": 3}],
         "iterations": [{"iteration": 1}, {"iteration": 2}]}
    _annotate_costs(m)
    exp = [(1000 * 1 + 1000 * 5), (1000 * 1 + 1000 * 0.05 + 500 * 5), (3000 * 1 + 1000 * 5)]
    exp = [e / 1e6 for e in exp]
    assert [c["cost_usd"] for c in m["calls"]] == [pytest.approx(e) for e in exp]
    assert m["cost_usd"] == pytest.approx(sum(exp))
    assert m["cost_breakdown"]["total_usd"] == pytest.approx(sum(exp))
    assert m["cost_breakdown"]["pricing_per_1m"]["output"] == 5.0
    it1 = m["iterations"][0]
    assert it1["cost_usd"] == pytest.approx(exp[0] + exp[1])
    assert [c["step"] for c in it1["calls"]] == ["v1", "v1_repair1"]
    assert it1["repairs_cost_usd"] == pytest.approx(exp[1])
    assert m["iterations"][1]["cost_usd"] == pytest.approx(exp[2])


# ---------------- v0.4.0: WebSocket live updates ----------------
def test_websocket_job_update_and_log(tmp_path, monkeypatch, png):
    import threading
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    from sculta_gen import server
    started, release = threading.Event(), threading.Event()

    def fake_generate(image_path, opts, progress=None, log=None):
        if progress:
            progress({"iteration": 1, "stage": "generating"})
        log("iter 1: calling openai/m...")
        started.set()
        release.wait(10)
        with open(os.path.join(opts.out_dir, "model.glb"), "wb") as f:
            f.write(b"glTF")
        return {"final_iteration": 1, "glb": {"faces": 12, "watertight": True, "glb_bytes": 4}}

    monkeypatch.setattr(server, "generate_model", fake_generate)
    with TestClient(server.create_app(str(tmp_path / "jobs"), dashboard=True)) as c:
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "hello"
            with open(png, "rb") as f:
                r = c.post("/jobs", files={"image": ("in.png", f, "image/png")},
                           data={"provider": "openai", "model": "m", "iters": "1"})
            assert r.status_code == 202
            jid = r.json()["job_id"]
            assert started.wait(10)
            seen_updates, seen_logs = [], []
            for _ in range(40):
                msg = ws.receive_json()
                if msg["type"] == "job_update":
                    seen_updates.append(msg["job"])
                elif msg["type"] == "job_log":
                    seen_logs.append(msg["line"])
                if any(j["status"] == "running" and j.get("stage") == "generating" for j in seen_updates) and \
                        any("iter 1: calling" in s for s in seen_logs):
                    break
            assert any(j["job_id"] == jid and j["status"] == "queued" for j in seen_updates)
            assert any(j.get("stage") == "generating" for j in seen_updates)
            assert any("QUEUED job=" + jid in s for s in seen_logs)
            assert any("iter 1: calling openai/m..." in s for s in seen_logs)
            release.set()
            done = False
            for _ in range(40):
                msg = ws.receive_json()
                if msg["type"] == "job_update" and msg["job"]["status"] == "completed":
                    done = True
                    break
            assert done
    assert not server.HUB._subs  # disconnected client removed


# ================================================================ 0.5.0: python builder, connectivity
import shutil
import subprocess
import sys

SCULTA = os.environ.get("SCULTA_BIN") or shutil.which("sculta") or "/workspace/sculta-test/sculta/target/release/sculta"
needs_sculta = pytest.mark.skipif(not os.path.exists(SCULTA), reason="sculta binary not available")

DSL_BUILD = '''from sculta_dsl import *

define_mat("paint_primary", color=(0.92, 0.70, 0.10), roughness=0.4, metallic=0.2)
define_mat("rubber", color=(0.05, 0.05, 0.05), roughness=0.9)
define_mat("light_headlight", color=(1, 1, 0.9), emissive=(1, 0.95, 0.8), emissive_strength=3)
define_mat("steel", color=(0.3, 0.3, 0.32), metallic=0.8, roughness=0.3)

box("body", (4, 1.8, 0.9), pos=(0, 0, 0.85), bevel=0.06, mat="paint_primary")
cabin = (1.4, 1.5, 0.75)
box("cabin", cabin, pos=(-0.6, 0, 1.65), mat="paint_primary")
for side, sy in (("l", -1), ("r", 1)):
    box(f"door_{side}", (1.0, 0.06, 0.7), pos=(0.0, sy * 0.93, 0.95), mat="paint_primary",
        pivot=(0.5, sy * 0.93, 0.95))
    for fx, tag in ((1.25, "f"), (-1.25, "r")):
        cyl(f"wheel_{tag}{side}", 0.4, 0.3, pos=(fx, sy * 0.95, 0.4), axis="y", mat="rubber",
            pivot=(fx, sy * 0.95, 0.4))
    box(f"lamp_{side}", (0.08, 0.3, 0.18), pos=(2.0, sy * 0.55, 1.0), mat="light_headlight")
cyl("turret", 0.55, 0.35, pos=(-0.6, 0, 2.2), mat="paint_primary", group=("turret", (-0.6, 0, 2.02)))
cyl("barrel", 0.06, 1.6, pos=(0.2, 0, 2.2), rot=(0, 90, 0), mat="steel", group=("turret/barrel", (-0.05, 0, 2.2)))
rivets("cabin_bolts", center=(-0.6, 0, 2.03), radius=0.62, count=8, mat="steel")
rivets("side_bolts", start=(-1.6, -0.91, 0.7), end=(1.6, -0.91, 0.7), count=7, axis="y", mat="steel")
line_array("louvers", "box(0.05, 0.6, 0.02)", 5, start=(-1.8, 0, 1.31), step=(0.12, 0, 0), mat="steel")
'''

RIG_BLOCK = F + '''rig
{"space": "sculta_z_up",
 "nodes": {"door_l": {"tags": ["door"], "motion": {"type": "hinge", "axis": "z", "min": 0, "max": 70}},
           "wheel_fl": {"tags": ["wheel"], "motion": {"type": "spin", "axis": "y"}}},
 "materials": {"paint_primary": {"tags": ["paintable"]},
               "light_headlight": {"tags": ["emissive"], "light": {"role": "headlight", "mode": "toggle"}}}}
''' + F


def _compile(script, glb):
    r = subprocess.run([SCULTA, "eval", "--scene", "--json", "--out", glb, script], capture_output=True, text=True, timeout=120)
    return r.returncode == 0 and os.path.exists(glb), (r.stdout + r.stderr)


def test_dsl_generates_valid_sculta_and_rig(tmp_path):
    from sculta_gen.builder import run_build_py
    from sculta_gen.rig import apply_rig_to_glb, extract_rig, read_glb

    res = run_build_py(DSL_BUILD, str(tmp_path / "w"))
    assert res.ok, res.error
    src = res.sculta
    # material definitions are emitted in full every time they are used
    assert src.count('mat("paint_primary", color=(0.92, 0.7, 0.1), metallic=0.2, roughness=0.4)') >= 4
    assert 'emissive=(1, 0.95, 0.8), emissive_strength=3' in src
    assert 'pivot((0.5, -0.93, 0.95))' in src
    assert 'group("turret", pivot=(-0.6, 0, 2.02))' in src and 'group("turret/barrel", pivot=(-0.05, 0, 2.2))' in src
    assert "inst(" in src
    if not os.path.exists(SCULTA):
        pytest.skip("sculta binary not available")
    sp = tmp_path / "model.sculta"
    sp.write_text(src)
    glb = str(tmp_path / "model.glb")
    ok, out = _compile(str(sp), glb)
    assert ok, out
    g, _ = read_glb(glb)
    mats = {m.get("name"): m for m in g.get("materials", [])}
    col = mats["paint_primary"]["pbrMetallicRoughness"]["baseColorFactor"]
    assert col[0] > 0.5 and col[1] > 0.3 and col[2] < 0.2  # not the grey default
    assert "emissiveFactor" in mats["light_headlight"]
    names = {n.get("name") for n in g["nodes"]}
    assert {"door_l", "door_r", "wheel_fl", "turret", "barrel", "lamp_l"} <= names
    rig = apply_rig_to_glb(glb, extract_rig(RIG_BLOCK), str(tmp_path / "rig.json"))
    assert rig and {"door_l", "wheel_fl"} <= set(rig["nodes"]) and "paint_primary" in rig["materials"]
    g2, _ = read_glb(glb)
    door = [n for n in g2["nodes"] if n.get("name") == "door_l"][0]
    assert "game" in door["extras"] and "sculta" in door["extras"]


def test_dsl_undefined_material_is_an_error(tmp_path):
    from sculta_gen.builder import run_build_py
    res = run_build_py("from sculta_dsl import *\nbox('a', (1, 1, 1), mat='nope')\n", str(tmp_path / "w"))
    assert not res.ok and "not defined" in res.error and "build.py" in res.error


def test_builder_sandbox_hides_secrets(tmp_path, monkeypatch):
    from sculta_gen.builder import run_build_py
    monkeypatch.setenv("OPENAI_API_KEY", "secret_test_value")
    monkeypatch.setenv("DOCKERHUB_TOKEN", "secret_docker_value")
    src = ("import os, sys\nfrom sculta_dsl import *\n"
           "assert 'OPENAI_API_KEY' not in os.environ, 'leak'\n"
           "assert 'DOCKERHUB_TOKEN' not in os.environ, 'leak'\n"
           "assert not any('secret' in v for v in os.environ.values()), 'leak'\n"
           "print('ENV', sorted(os.environ), file=sys.stderr)\n"
           "box('a', (1, 1, 1))\n")
    res = run_build_py(src, str(tmp_path / "w"))
    assert res.ok, res.error
    assert "secret" not in res.stderr
    assert "OPENAI_API_KEY" not in res.stderr


def test_builder_errors_timeout_and_limits(tmp_path):
    from sculta_gen.builder import run_build_py
    r = run_build_py("from sculta_dsl import *\nbox('a', (1, 1, 1)\n", str(tmp_path / "s"))
    assert not r.ok and "SyntaxError" in r.error and "_boot" not in r.error
    r = run_build_py("from sculta_dsl import *\nraise RuntimeError('bad radius')\n", str(tmp_path / "r"))
    assert not r.ok and "RuntimeError: bad radius" in r.error and 'File "build.py", line 2' in r.error
    r = run_build_py("from sculta_dsl import *\n", str(tmp_path / "e"))
    assert not r.ok and "without producing" in r.error
    r = run_build_py("while True:\n    pass\n", str(tmp_path / "t"), timeout=1.5)
    assert not r.ok and r.timed_out and "timed out" in r.error
    r = run_build_py("print('x = box(1,1,1)\\n' * 2000)\n", str(tmp_path / "big"), max_bytes=1000)
    assert not r.ok and "limit" in r.error
    # stdout fallback when the script prints sculta itself
    r = run_build_py("print('a = box(1, 1, 1)')\n", str(tmp_path / "so"))
    assert r.ok and r.sculta.strip() == "a = box(1, 1, 1)"


def test_extract_authored_modes():
    from sculta_gen.builder import extract_authored
    py = F + "python\nfrom sculta_dsl import *\nbox('a', (1,1,1))\n" + F
    sc = F + "sculta\na = box(1,1,1)\n" + F
    assert extract_authored(py + "\n" + RIG_BLOCK, "python")[0] == "python"
    mode, src = extract_authored(sc + "\n" + RIG_BLOCK, "python")  # automatic fallback
    assert mode == "sculta" and src.startswith("a = box")
    assert extract_authored(py, "sculta")[0] == "python"  # auto-detect python in raw mode
    assert extract_authored(sc, "sculta")[0] == "sculta"
    assert extract_authored(py + "\n" + sc, "python")[0] == "python"
    assert extract_authored("a = box(1,1,1)\nb = sphere(1)\n", "python")[0] == "sculta"
    assert extract_authored("from sculta_dsl import *\nbox('a', (1,1,1))\n", "python")[0] == "python"


def _pipeline_with_responses(tmp_path, png, monkeypatch, responses, **kw):
    from sculta_gen import pipeline
    from sculta_gen.pipeline import GenOptions, generate_model
    from sculta_gen.sculta_runner import ScultaRunner

    calls = []

    class FakeProvider:
        name = "openai"
        def generate(self, system, messages, model, max_tokens=None, effort=None, on_progress=None):
            calls.append({"system": system, "text": messages[0]["content"][0]["text"]})
            return responses[min(len(calls) - 1, len(responses) - 1)], {"input_tokens": 10, "output_tokens": 5,
                                                                        "total_tokens": 15}

    monkeypatch.setattr(pipeline, "get_provider", lambda name: FakeProvider())
    if os.path.exists(SCULTA):
        monkeypatch.setenv("SCULTA_BIN", SCULTA)
    out = tmp_path / "o"
    logs = []
    m = generate_model(png, GenOptions(provider="openai", model="gpt-6.3-astra", out_dir=str(out), **kw), log=logs.append)
    return m, out, calls, logs


PY_OK = F + "python\n" + DSL_BUILD + F + "\n" + RIG_BLOCK
PY_BAD = F + "python\nfrom sculta_dsl import *\nbox('a', (1, 1, 1)\n" + F


@needs_sculta
def test_pipeline_python_builder_repairs_and_connectivity(tmp_path, png, monkeypatch):
    floating = DSL_BUILD + 'box("mirror_l", (0.1, 0.2, 0.1), pos=(-0.2, -1.8, 1.8), mat="steel")\n'
    responses = [PY_BAD, PY_OK, F + "python\n" + floating + F + "\n" + RIG_BLOCK]
    m, out, calls, logs = _pipeline_with_responses(tmp_path, png, monkeypatch, responses, iters=2)
    assert m["status"] == "completed"
    assert m["builder_mode"] == "python" and m["builder_used"] == "python"
    assert m["iterations"][0]["repairs"] == 1 and m["iterations"][0]["builder"] == "python"
    assert "build.py" in m["files"] and (out / "build.py").exists()
    assert (out / "iterations" / "iter_01_build.py").exists()
    assert (out / "iterations" / "iter_02_build.py").exists()
    assert "mirror_l" in (out / "build.py").read_text()
    assert "sculta_dsl" in calls[0]["text"] and "Python script (build.py)" in calls[0]["system"]
    assert "SyntaxError" in calls[1]["text"]  # repair prompt carries the sandbox traceback
    # iteration 1 is fully connected; refinement prompt for iteration 2 reports that
    assert m["iterations"][0]["connectivity"]["floating_count"] == 0
    assert "0 floating parts" in calls[2]["text"]
    conn = m["connectivity"]
    assert conn["status"] == "floating_detected"
    names = [f["name"] for f in conn["floating_parts"]]
    assert "mirror_l" in names
    mir = [f for f in conn["floating_parts"] if f["name"] == "mirror_l"][0]
    assert mir["center_sculta"][1] == pytest.approx(-1.8, abs=1e-3)
    assert any("Connectivity:" in l and "floating" in l for l in logs)
    assert (out / "rig.json").exists()
    assert not (out / "_build").exists()
    assert m["cost_usd"] is not None  # gpt-6.3-astra is priced


@needs_sculta
def test_pipeline_raw_sculta_fallback_in_python_mode(tmp_path, png, monkeypatch):
    resp = F + "sculta\nbody = box(1, 1, 1, z0=0)\nlid = box(1, 1, 0.2) | move(0, 0, 1.6)\n" + F
    m, out, calls, logs = _pipeline_with_responses(tmp_path, png, monkeypatch, [resp], iters=1)
    assert m["status"] == "completed" and m["builder_used"] == "sculta"
    assert "build.py" not in m["files"] and not (out / "build.py").exists()
    assert any("raw .sculta fallback" in l for l in logs)
    assert m["connectivity"]["floating_count"] == 1


@needs_sculta
def test_pipeline_raw_sculta_mode_option(tmp_path, png, monkeypatch):
    resp = F + "sculta\nbody = box(1, 1, 1, z0=0)\nlid = box(1, 1, 0.2) | move(0, 0, 1.6)\n" + F
    m, out, calls, logs = _pipeline_with_responses(tmp_path, png, monkeypatch, [resp], iters=1, builder_mode="sculta")
    assert m["status"] == "completed" and m["builder_mode"] == "sculta"
    assert "sculta_dsl" not in calls[0]["text"]


def _glb_from(tmp_path, name, src):
    sp = tmp_path / f"{name}.sculta"
    sp.write_text(src)
    glb = str(tmp_path / f"{name}.glb")
    ok, out = _compile(str(sp), glb)
    assert ok, out
    return glb


CONNECTED = '''body = box(4, 1.8, 0.9) | move(0, 0, 0.85)
cabin = box(1.4, 1.5, 0.75) | move(-0.6, 0, 1.65)
turret = cyl(0.55, 0.35) | move(-0.6, 0, 2.2) | group("turret", pivot=(-0.6, 0, 2.02))
barrel = cyl(0.06, 1.6) | rot(0, 90, 0) | move(0.2, 0, 2.2) | group("turret/barrel", pivot=(-0.05, 0, 2.2))
beacon = cyl(0.08, 0.12) | move(-0.9, 0, 2.4) | group("turret")
wheel_fl = cyl(0.4, 0.3) | rot(90, 0, 0) | move(1.25, -0.95, 0.4) | pivot((1.25, -0.95, 0.4))
plate = box(0.3, 0.3, 0.02) | move(1.2, 0.2, 1.31)
'''

FLOATING = CONNECTED + '''mirror_l = box(0.1, 0.2, 0.1) | move(-0.2, -1.6, 1.8)
boom = box(0.2, 0.2, 1.0) | move(3.0, 0, 0.5)
antenna = cyl(0.02, 0.5) | move(-0.9, 0, 2.46) | group("turret")
tip = sphere(0.04) | move(-0.9, 0, 3.2) | group("turret")
'''


@needs_sculta
def test_connectivity_connected_scene(tmp_path):
    from sculta_gen.connectivity import analyze_glb_connectivity
    r = analyze_glb_connectivity(_glb_from(tmp_path, "c", CONNECTED))
    assert r["status"] == "ok" and r["floating_parts"] == [] and r["connected_components"] == 1
    assert r["total_parts"] == 7


@needs_sculta
def test_connectivity_detects_floating_parts_with_nested_groups(tmp_path):
    from sculta_gen.connectivity import analyze_glb_connectivity
    r = analyze_glb_connectivity(_glb_from(tmp_path, "f", FLOATING))
    assert r["status"] == "floating_detected"
    fl = {f["name"]: f for f in r["floating_parts"]}
    assert set(fl) == {"mirror_l", "boom", "tip"}
    assert fl["mirror_l"]["nearest_part"] == "cabin"
    assert fl["mirror_l"]["gap"] == pytest.approx(0.75, abs=0.02)
    assert fl["mirror_l"]["center_sculta"] == pytest.approx([-0.2, -1.6, 1.8], abs=1e-3)
    assert fl["boom"]["gap"] == pytest.approx(0.9, abs=0.02)
    assert fl["tip"]["nearest_part"] in ("antenna", "beacon", "turret")
    assert fl["tip"]["gap"] == pytest.approx(0.45, abs=0.03)
    gaps = [f["gap"] for f in r["floating_parts"]]
    assert gaps == sorted(gaps, reverse=True)


def test_pricing_astra(monkeypatch):
    from sculta_gen.pricing import get_pricing
    monkeypatch.delenv("SCULTA_PRICING_JSON", raising=False)
    assert get_pricing("openai", "gpt-6.3-astra") == {"input": 8.00, "cached_input": 0.40, "output": 40.00}


def test_server_build_py_and_connectivity(tmp_path, monkeypatch):
    from sculta_gen import server
    jobs = tmp_path / "jobs"
    jid = "a" * 32
    out = jobs / jid / "out"
    out.mkdir(parents=True)
    (jobs / jid / "job.json").write_text(json.dumps({"job_id": jid, "status": "completed", "builder_mode": "python"}))
    (out / "build.py").write_text("from sculta_dsl import *\n")
    (out / "metrics.json").write_text(json.dumps({"builder_used": "python", "connectivity": {
        "status": "floating_detected", "total_parts": 5, "connected_components": 2, "floating_count": 1,
        "floating_parts": [{"name": "mirror_l", "gap": 0.08, "nearest_part": "cab"}]}}))
    jid2 = "b" * 32
    (jobs / jid2 / "out").mkdir(parents=True)
    (jobs / jid2 / "job.json").write_text(json.dumps({"job_id": jid2, "status": "completed"}))
    with TestClient(server.create_app(str(jobs))) as c:
        j = c.get(f"/jobs/{jid}").json()
        assert j["has_build_py"] is True and j["builder_mode"] == "python" and j["builder_used"] == "python"
        assert j["connectivity"]["floating_count"] == 1
        assert j["files"]["build.py"] == f"/jobs/{jid}/files/build.py"
        r = c.get(f"/jobs/{jid}/build.py")
        assert r.status_code == 200 and "sculta_dsl" in r.text
        assert c.get(f"/jobs/{jid}/files/build.py").status_code == 200
        j2 = c.get(f"/jobs/{jid2}").json()
        assert j2["has_build_py"] is False and j2["connectivity"] is None
        assert c.get(f"/jobs/{jid2}/build.py").status_code == 404
        assert c.get("/jobs/" + "c" * 32 + "/build.py").status_code == 404


def test_server_builder_mode_validation(tmp_path, png, monkeypatch):
    from sculta_gen import server
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    with TestClient(server.create_app(str(tmp_path / "jobs"))) as c:
        with open(png, "rb") as f:
            r = c.post("/jobs", files={"image": ("in.png", f, "image/png")},
                       data={"provider": "openai", "model": "m", "builder_mode": "weird"})
        assert r.status_code == 400


def test_cli_raw_sculta_flag():
    from sculta_gen.cli import build_parser
    a = build_parser().parse_args(["x.png", "--raw-sculta"])
    assert a.raw_sculta and a.builder_mode == "python"
    assert build_parser().parse_args(["x.png", "--builder-mode", "sculta"]).builder_mode == "sculta"


# ---------------------------------------------------------------- 0.6.0 Blender post-process
def test_cli_no_postprocess_flag():
    from sculta_gen.cli import build_parser
    assert build_parser().parse_args(["x.png"]).no_postprocess is False
    assert build_parser().parse_args(["x.png", "--no-postprocess"]).no_postprocess is True
    from sculta_gen.pipeline import GenOptions
    assert GenOptions(provider="openai", model="m", out_dir="o").postprocess is True


def test_parse_bool_postprocess():
    from sculta_gen.postprocess import parse_bool
    for v in ("true", "1", "yes", "TRUE", "on"):
        assert parse_bool(v) is True
    for v in ("false", "0", "no", "FALSE", "off"):
        assert parse_bool(v) is False
    assert parse_bool(None) is True and parse_bool("") is True
    with pytest.raises(ValueError):
        parse_bool("maybe")


def test_postprocess_clean_env_has_no_secrets(tmp_path, monkeypatch):
    from sculta_gen.postprocess import clean_env
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value")
    env = clean_env(str(tmp_path))
    assert "OPENAI_API_KEY" not in env and "sk-secret-value" not in json.dumps(env)


def test_postprocess_missing_blender_falls_back(tmp_path, monkeypatch):
    from sculta_gen import postprocess
    monkeypatch.setenv("SCULTA_BLENDER_BIN", str(tmp_path / "no-such-blender"))
    assert postprocess.resolve_blender(None) is None
    st = postprocess.run_blender_post(str(tmp_path / "in.glb"), str(tmp_path / "out.glb"))
    assert st["ok"] is False and "not installed" in st["error"]


def test_restore_asset_extras(tmp_path):
    import struct
    from sculta_gen.postprocess import restore_asset_extras
    from sculta_gen.rig import read_glb, write_glb
    src = tmp_path / "raw.glb"
    dst = tmp_path / "post.glb"
    write_glb(str(src), {"asset": {"version": "2.0", "generator": "sculta-core 0.5.0",
                                   "extras": {"sculta_unit": "m", "sculta_yup": True}}, "nodes": []}, [])
    write_glb(str(dst), {"asset": {"version": "2.0", "generator": "Khronos glTF Blender I/O v4.2.83"}, "nodes": []}, [])
    restore_asset_extras(str(src), str(dst))
    g, _ = read_glb(str(dst))
    assert g["asset"]["generator"] == "sculta-core 0.5.0"
    assert g["asset"]["extras"]["sculta_unit"] == "m" and g["asset"]["extras"]["sculta_yup"] is True
    assert "Blender" in g["asset"]["extras"]["postprocessed_by"]
    data = dst.read_bytes()
    assert struct.unpack_from("<I", data, 8)[0] == len(data)


def test_stitch_tiles(tmp_path):
    from sculta_gen.postprocess import stitch_tiles
    tiles = []
    for i in range(4):
        p = tmp_path / f"t{i}.png"
        Image.new("RGB", (64, 64), (100 + i, 100, 100)).save(p)
        tiles.append({"label": f"v{i}", "path": str(p)})
    out = tmp_path / "sheet.png"
    assert stitch_tiles(tiles, str(out))
    assert Image.open(out).size == (128, 128)
    assert stitch_tiles(tiles[:3], str(out)) is False


def _fake_blender(tmp_path):
    """A stand-in 'blender' executable that copies the input GLB and writes stats + tiles."""
    p = tmp_path / "fake_blender"
    p.write_text(r'''#!/usr/bin/env python3
import json, os, shutil, sys
if "--version" in sys.argv:
    print("Blender 4.2.23 LTS (fake)"); sys.exit(0)
a = sys.argv[sys.argv.index("--") + 1:]
assert "OPENAI_API_KEY" not in os.environ, "secret leaked to blender"
shutil.copyfile(a[0], a[1])
stats = {"blender_version": "4.2.23 LTS", "meshes": 3, "beveled": 3, "faces_before": 10, "faces_after": 40,
         "postprocess_elapsed_s": 0.1, "render_elapsed_s": None, "glass": [], "paint": ["paint_primary"],
         "metal": [], "rubber": [], "emissive": [], "ok": True}
if len(a) > 2 and not a[2].startswith("--"):
    td = a[a.index("--tiles-dir") + 1]
    os.makedirs(td, exist_ok=True)
    stats["tiles"] = []
    for i in range(4):
        tp = os.path.join(td, f"tile{i}.png")
        open(tp, "wb").write(open(os.path.join(os.path.dirname(__file__), "tile.png"), "rb").read())
        stats["tiles"].append({"label": f"view {i}", "path": tp})
    stats["render_elapsed_s"] = 0.2
sp = a[a.index("--json-stats") + 1]
json.dump(stats, open(sp, "w"))
''')
    p.chmod(0o755)
    Image.new("RGB", (32, 32), (200, 200, 200)).save(tmp_path / "tile.png")
    return str(p)


def test_postprocess_wrapper_with_fake_blender(tmp_path, monkeypatch):
    from sculta_gen import postprocess
    from sculta_gen.rig import write_glb
    fb = _fake_blender(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    assert postprocess.blender_version(fb).startswith("4.2.23")
    src = tmp_path / "raw.glb"
    write_glb(str(src), {"asset": {"version": "2.0", "generator": "sculta-core 0.5.0"}, "nodes": []}, [])
    out = tmp_path / "post.glb"
    sheet = tmp_path / "sheet.png"
    st = postprocess.run_blender_post(str(src), str(out), str(sheet), blender_bin=fb)
    assert st["ok"] is True and st["rendered"] is True, st
    assert out.exists() and Image.open(sheet).size == (64, 64)
    assert st["paint"] == ["paint_primary"]


def _server_post(tmp_path, monkeypatch, png, data):
    from sculta_gen import server
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    seen = {}

    def fake_run(job_id, image_path, opts, d):
        seen["postprocess"] = opts.postprocess
        server._update_job(d, status="completed")

    monkeypatch.setattr(server, "_run_job", fake_run)
    with TestClient(server.create_app(str(tmp_path / "jobs"))) as c:
        with open(png, "rb") as f:
            r = c.post("/jobs", files={"image": ("in.png", f, "image/png")},
                       data={"provider": "openai", "model": "m", **data})
        body = r.json()
        if r.status_code == 202:
            body = c.get(f"/jobs/{body['job_id']}").json()
    return r.status_code, body, seen


def test_api_postprocess_default_true(tmp_path, monkeypatch, png):
    code, body, seen = _server_post(tmp_path, monkeypatch, png, {})
    assert code == 202 and seen["postprocess"] is True and body["postprocess"] is True


def test_api_postprocess_false(tmp_path, monkeypatch, png):
    for v in ("false", "0", "no"):
        code, body, seen = _server_post(tmp_path / v, monkeypatch, png, {"postprocess": v})
        assert code == 202 and seen["postprocess"] is False and body["postprocess"] is False


def test_api_postprocess_invalid(tmp_path, monkeypatch, png):
    code, body, seen = _server_post(tmp_path, monkeypatch, png, {"postprocess": "maybe"})
    assert code == 400


def test_health_reports_blender(client):
    client = client[0]
    h = client.get("/health").json()
    assert "blender_available" in h and "blender_version" in h
    assert isinstance(h["blender_available"], bool)


@needs_sculta
def test_pipeline_fallback_when_blender_absent(tmp_path, png, monkeypatch):
    monkeypatch.setenv("SCULTA_BLENDER_BIN", str(tmp_path / "missing-blender"))
    m, out, calls, logs = _pipeline_with_responses(tmp_path, png, monkeypatch, [PY_OK], iters=1)
    assert m["status"] == "completed"
    assert m["postprocess"] is True
    st = m["postprocess_stats"]
    assert st["applied"] is False and st["blender_available"] is False
    assert st["fallback_reason"] == "blender not available" and st["final_render"] == "sculta"
    assert any("Blender post-process requested but no working" in l for l in logs)
    assert not (out / "model_raw.glb").exists()
    assert (out / "rig.json").exists()


@needs_sculta
def test_pipeline_postprocess_disabled(tmp_path, png, monkeypatch):
    m, out, calls, logs = _pipeline_with_responses(tmp_path, png, monkeypatch, [PY_OK], iters=1, postprocess=False)
    assert m["status"] == "completed" and m["postprocess"] is False
    assert m["postprocess_stats"]["applied"] is False
    assert any("Blender post-process disabled" in l for l in logs)
    assert not (out / "iterations" / "v1_post.glb").exists()


@needs_sculta
def test_pipeline_postprocess_with_fake_blender(tmp_path, png, monkeypatch):
    from sculta_gen.rig import read_glb
    fb = _fake_blender(tmp_path)
    monkeypatch.setenv("SCULTA_BLENDER_BIN", fb)
    m, out, calls, logs = _pipeline_with_responses(tmp_path, png, monkeypatch, [PY_OK], iters=1)
    assert m["status"] == "completed"
    st = m["postprocess_stats"]
    assert st["applied"] is True and st["final_render"] == "blender_cycles", st
    assert (out / "model_raw.glb").exists() and "model_raw.glb" in m["files"]
    assert (out / "iterations" / "v1_post.glb").exists()
    assert Image.open(out / "preview_sheet.png").size == (64, 64)
    g, _ = read_glb(str(out / "model.glb"))
    rigged = [n.get("name") for n in g["nodes"] if isinstance(n.get("extras"), dict) and "game" in n["extras"]]
    assert rigged, "rig extras must be injected after post-processing"
    assert m["iterations"][0]["postprocess"]["applied"] is True
    assert any("Cycles CPU studio 2x2 render" in l for l in logs)


def test_dashboard_has_postprocess_and_room_environment():
    from importlib.resources import files
    html = files("sculta_gen").joinpath("assets/dashboard.html").read_text(encoding="utf-8")
    assert 'id="postprocess"' in html and 'id="sPostprocess"' in html and 'id="dPost"' in html
    assert "RoomEnvironment" in html and "PMREMGenerator" in html
    assert 'fd.append("postprocess"' in html


def test_blender_semaphore_limits_concurrency(monkeypatch):
    import threading as th
    from sculta_gen import postprocess
    monkeypatch.setenv("SCULTA_BLENDER_CONCURRENCY", "1")
    postprocess._sem = None
    assert postprocess.blender_concurrency() == 1
    active = {"now": 0, "max": 0}
    logs = []
    lock = th.Lock()

    def worker():
        with postprocess.blender_slot(logs.append):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.15)
            with lock:
                active["now"] -= 1

    ts = [th.Thread(target=worker) for _ in range(3)]
    for x in ts:
        x.start()
    for x in ts:
        x.join()
    assert active["max"] == 1
    assert any("waiting for a free Blender slot" in l for l in logs)
    monkeypatch.setenv("SCULTA_BLENDER_CONCURRENCY", "0")
    assert postprocess.blender_concurrency() == 1
    monkeypatch.setenv("SCULTA_BLENDER_CONCURRENCY", "bad")
    assert postprocess.blender_concurrency() == 1
    monkeypatch.delenv("SCULTA_BLENDER_THREADS", raising=False)
    assert postprocess.blender_threads() is None
    monkeypatch.setenv("SCULTA_BLENDER_THREADS", "3")
    assert postprocess.blender_threads() == 3
    postprocess._sem = None


def test_health_reports_blender_concurrency(client, monkeypatch):
    c = client[0]
    monkeypatch.setenv("SCULTA_BLENDER_CONCURRENCY", "2")
    h = c.get("/health").json()
    assert h["blender_concurrency"] == 2 and "blender_threads" in h
