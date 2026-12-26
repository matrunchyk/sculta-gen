"""Regression tests for the DevTools-style 3D Inspector tab on the job detail page."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "sculta_gen" / "assets" / "dashboard.html"
DOCS = ROOT / "website" / "content" / "docs" / "job-pool-and-dashboard.mdx"


def _html() -> str:
    return DASHBOARD.read_text(encoding="utf-8")


def test_inspector_tab_sits_between_3d_preview_and_iterations():
    html = _html()
    tabs = re.search(r'<div class="tabs" id="viewTabs">(.*?)</div>', html, re.S)
    assert tabs, "view tabs missing"
    labels = re.findall(r'data-tab="([^"]+)"[^>]*>([^<]+)<', tabs.group(1))
    assert labels == [("compare", "Input vs Render"), ("3d", "3D Preview"), ("inspect", "Inspector"), ("iters", "Iterations")]
    assert 'id="tabInspect"' in html
    assert '$("tabInspect").hidden = tab !== "inspect";' in html


def test_inspector_sidebar_controls_exist():
    html = _html()
    for el_id in [
        "inspHost", "inspSide", "inspPickBtn", "inspResetBtn", "inspWireBtn", "inspTip", "inspCrumb",
        "inspSrc", "inspSearch", "inspSoloBtn", "inspShowAllBtn", "inspTree", "inspDetails",
        "inspRefine", "inspChips", "inspComment", "inspSendBtn", "inspFillBtn", "inspMsg",
    ]:
        assert f'id="{el_id}"' in html, el_id
    assert 'data-src="final"' in html and 'data-src="raw"' in html
    assert ">Send to Refine<" in html and ">Fill Refine box<" in html
    assert 'id="inspComment" maxlength="4000"' in html


def test_inspector_uses_separate_renderer_and_pauses_when_hidden():
    html = _html()
    # Own renderer (never moves the studio canvas), and its loop skips work while the tab is hidden.
    assert "insp.renderer.domElement.parentNode !== host" in html
    assert 'if (!insp.renderer || $("tabInspect").hidden || $("pageDetail").hidden) return;' in html
    assert 'if (!studio.renderer || $("tab3d").hidden || $("pageDetail").hidden) return;' in html
    assert html.count("function startInspLoop() {") == 1
    assert "if (insp.raf) return;" in html


def test_inspector_highlight_clones_materials_and_restores_originals():
    html = _html()
    assert "o.userData.__inspOwn" in html
    assert "m.clone()" in html
    assert "m.material = m.userData.__inspOwn;" in html
    # Picking ignores hidden parts so outer shells can be hidden to reach inner layers.
    assert "if (!o.isMesh || !inspVisibleChain(o)) continue;" in html
    assert 'model_raw.glb' in html


def test_inspector_refine_respects_main_refine_gating_and_endpoint():
    html = _html()
    assert "sec.hidden = !refineEligible(j || state.detail);" in html
    assert 'if (state.detail && $("inspRefine")) renderInspRefineGate(state.detail);' in html
    assert '"/refine"' in html
    assert "JSON.stringify({ comment: text, add_iters: refineAdd })" in html
    assert "text.length > 4000" in html


def test_inspector_documented():
    doc = DOCS.read_text(encoding="utf-8")
    assert "**Inspector**" in doc
    assert "Send to Refine" in doc
    assert "model_raw.glb" in doc
