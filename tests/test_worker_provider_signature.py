"""Regression tests: every provider accepts the exact call pipeline.py makes.

pipeline.py calls::

    provider.generate(system, messages, opts.model, opts.max_tokens, opts.effort, on_progress=heartbeat)

and unpacks ``text, usage = ...``. WorkerProvider used to define
``generate(self, model, messages, *, system=..., ...)`` and return a ProviderResult,
which raised TypeError on the first live worker job.
"""
from __future__ import annotations

import base64
import inspect
import tempfile
import time
from pathlib import Path

import pytest
from PIL import Image

from sculta_gen.cli_backends import CLIResult, extract_prompt_and_images
from sculta_gen.providers import ALL_PROVIDERS, ProviderError, ProviderResult, get_provider
from sculta_gen.providers.base import BaseProvider
from sculta_gen.providers.worker_provider import WorkerProvider
from sculta_gen.server import create_app
from sculta_gen.worker_pool import WorkerRegistry, inline_local_images

from test_connect_and_auth import _LiveServer, _start_real_worker, _stop_real_worker

PIPELINE_ARGS = ("system", "messages", "model", "max_tokens", "effort")
FENCE = "`" * 3


def _png(path: Path, color=(200, 30, 30)) -> str:
    Image.new("RGB", (48, 32), color).save(path, format="PNG")
    return str(path)


def _pipeline_messages(ref: str, sheet: str | None = None) -> list[dict]:
    content = [
        {"type": "text", "text": "Model the object in the image."},
        {"type": "image", "path": ref},
    ]
    if sheet:
        content.append({"type": "image", "path": sheet})
    return [{"role": "user", "content": content}]


def _bind_pipeline_call(fn) -> None:
    sig = inspect.signature(fn)
    sig.bind(object(), "sys", [], "auto", 1234, "high", on_progress=lambda info: None)
    params = [p for p in sig.parameters.values() if p.name != "self"]
    names = [p.name for p in params]
    assert names[:5] == list(PIPELINE_ARGS), names
    assert "on_progress" in names
    for p in params[:5]:
        assert p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD), (p.name, p.kind)


@pytest.mark.parametrize("name", sorted({"base", *ALL_PROVIDERS}))
def test_every_provider_matches_pipeline_call_signature(name):
    cls = BaseProvider if name == "base" else ALL_PROVIDERS[name]
    _bind_pipeline_call(cls.generate)
    _bind_pipeline_call(cls.generate_full)


def test_worker_provider_generate_returns_text_usage_tuple():
    seen = {}

    class FakeRegistry:
        def dispatch(self, model, messages, **kwargs):
            seen["model"] = model
            seen["messages"] = messages
            seen.update(kwargs)
            return ProviderResult(text="ok", usage={"input_tokens": 1})

        def summary(self):
            return {"workers_healthy": 1}

    prov = WorkerProvider(registry=FakeRegistry())
    progress = []
    msgs = [{"role": "user", "content": "hi"}]
    out = prov.generate("SYS", msgs, "auto", 4096, "medium", on_progress=progress.append)
    assert isinstance(out, tuple) and len(out) == 2
    text, usage = out
    assert text == "ok" and usage == {"input_tokens": 1}
    assert seen["model"] == "auto"
    assert seen["system"] == "SYS"
    assert seen["effort"] == "medium"
    assert seen["messages"] is msgs
    assert seen["on_progress"] == progress.append


def test_inline_local_images_converts_paths_to_data_urls(tmp_path: Path):
    ref = _png(tmp_path / "input_normalized.png")
    msgs = _pipeline_messages(ref)
    wire = inline_local_images(msgs)
    part = wire[0]["content"][1]
    assert part["type"] == "image_url"
    url = part["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == Path(ref).read_bytes()
    assert msgs[0]["content"][1] == {"type": "image", "path": ref}
    plain = [{"role": "user", "content": "hi"}]
    assert inline_local_images(plain) == plain


def test_worker_provider_without_workers_raises_clear_error():
    registry = WorkerRegistry(worker_wait_timeout_s=0)
    prov = get_provider("worker", registry=registry)
    assert prov.available is False
    with pytest.raises(ProviderError, match="no healthy worker connected"):
        prov.generate("SYS", [{"role": "user", "content": "hi"}], "auto", 1000, None,
                      on_progress=lambda info: None)
    with pytest.raises(ProviderError, match="sculta-gen connect"):
        WorkerProvider().generate("SYS", [], "auto")


def test_worker_provider_real_websocket_round_trip_with_pipeline_messages(tmp_path: Path):
    ref = _png(tmp_path / "input_normalized.png", (10, 200, 10))
    sheet = _png(tmp_path / "sheet.png", (10, 10, 200))
    app = create_app(str(tmp_path / "jobs"), api_workers=1, worker_slot_wait_s=5.0)
    registry: WorkerRegistry = app.state.worker_registry
    received: dict = {}
    reply = FENCE + "python\npass\n" + FENCE

    def fake_runner(model, messages, *, system=None, effort=None, on_chunk=None):
        received["model"] = model
        received["system"] = system
        received["effort"] = effort
        received["messages"] = messages
        with tempfile.TemporaryDirectory() as td:
            _sys, prompt, images = extract_prompt_and_images(messages, td, system=system)
            received["images"] = [Path(p).read_bytes() for p in images]
            received["prompt"] = prompt
        if on_chunk:
            on_chunk(reply)
        return CLIResult(text=reply, backend="codex", model="codex/mock",
                         usage={"input_tokens": 7, "output_tokens": 3})

    with _LiveServer(app) as srv:
        t, holder = _start_real_worker(
            srv.url, worker_id="sig-1", name="friend-codex", backends=["codex"],
            handler=lambda model, messages, *, system=None, on_chunk=None: fake_runner(
                model, messages, system=system, on_chunk=on_chunk),
        )
        try:
            dl = time.time() + 5.0
            while registry.summary()["workers_online"] < 1 and time.time() < dl:
                time.sleep(0.03)
            assert registry.summary()["workers_online"] == 1

            prov = get_provider("worker", registry=registry)
            assert prov.available is True
            progress: list[dict] = []
            text, usage = prov.generate(
                "SYSTEM PROMPT",
                _pipeline_messages(ref, sheet),
                "auto",
                32000,
                "high",
                on_progress=progress.append,
            )
        finally:
            _stop_real_worker(t, holder)

    assert text == reply
    assert usage["input_tokens"] == 7 and usage["output_tokens"] == 3
    assert received["system"] == "SYSTEM PROMPT"
    assert "Model the object" in received["prompt"]
    assert received["images"] == [Path(ref).read_bytes(), Path(sheet).read_bytes()]
    for part in received["messages"][0]["content"]:
        assert "path" not in part
