"""Regression tests for the static dashboard markup (sculta_gen/assets/dashboard.html)."""
from __future__ import annotations

import re
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / "sculta_gen" / "assets" / "dashboard.html"

SCRIPT_OPEN_RE = re.compile(r"<script(?:\s[^>]*)?>", re.IGNORECASE)
ID_ATTR_RE = re.compile(r"\bid\s*=\s*[\"']([^\"']+)[\"']")
DOLLAR_REF_RE = re.compile(r"\$\(\s*[\"']([^\"']+)[\"']\s*\)")
DYNAMIC_ID_RE = re.compile(r"\.id\s*=\s*[\"']([^\"']+)[\"']")


def _split_at_main_script() -> tuple[str, str, str]:
    html = DASHBOARD.read_text(encoding="utf-8")
    opens = list(SCRIPT_OPEN_RE.finditer(html))
    assert len(opens) == 1, f"expected exactly one inline <script>, found {len(opens)}"
    start = opens[0].start()
    end = html.index("</script>", start)
    return html[:start], html[start:end], html[end + len("</script>"):]


def test_auth_overlay_markup_precedes_inline_script():
    before, script, after = _split_at_main_script()
    assert re.search(r"<div[^>]*\bid=[\"']authOverlay[\"']", before), "authOverlay must be declared before <script>"
    assert 'id="authForm"' in before, "authForm must be declared before <script>"
    assert "authOverlay" not in after and "authForm" not in after
    # The boot code binds the auth form submit handler at top level.
    assert '$("authForm").addEventListener("submit"' in script


def test_every_static_dollar_lookup_exists_before_script():
    before, script, _after = _split_at_main_script()
    declared = set(ID_ATTR_RE.findall(before))
    dynamic = set(DYNAMIC_ID_RE.findall(script))
    refs = set(DOLLAR_REF_RE.findall(script))
    assert refs, "no dollar-id lookups found; the test would be vacuous"
    missing = sorted(refs - declared - dynamic)
    assert not missing, f"dashboard script looks up ids that do not exist before <script>: {missing}"


def test_dashboard_count_labels_distinguish_faces_and_triangles():
    html = DASHBOARD.read_text(encoding="utf-8")
    assert "Inspect triangles" in html
    assert "Scene triangles" in html
    assert "Stored triangles" in html
    assert "Connectivity unavailable" in html
    assert 'typeof n === "number" ? fmtNum(n) : "—"' in html


def test_dashboard_html_structure_is_closed():
    html = DASHBOARD.read_text(encoding="utf-8").rstrip()
    assert html.endswith("</body>\n</html>")
    assert html.count("<body") == 1 and html.count("</body>") == 1
    assert html.count("</html>") == 1
    _before, _script, after = _split_at_main_script()
    assert "<div" not in after, "markup found after </script>"
