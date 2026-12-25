"""Dashboard Settings page is visible only to admin tokens."""
from __future__ import annotations

import re
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / "sculta_gen" / "assets" / "dashboard.html"


def _html() -> str:
    return DASHBOARD.read_text(encoding="utf-8")


def test_settings_nav_hidden_until_admin_identity():
    html = _html()
    assert re.search(r'<a[^>]*data-nav="settings"[^>]*id="settingsNav"[^>]* hidden', html), \
        "Settings nav link must start hidden and be revealed only for admins"
    assert "me: null, workerOnly: false, canMutate: true, isAdmin: false," in html
    assert 'nav.hidden = !state.isAdmin;' in html


def test_settings_route_redirects_non_admin_to_jobs():
    html = _html()
    assert '(r.page === "settings" || isSettingsHash()) && !state.isAdmin' in html
    assert 'history.replaceState({}, "", "/dashboard");' in html
    # Identity changes re-check the current route.
    assert "applySettingsVisibility();" in html
    # The upload modal's "Change defaults" link to Settings is admin-only too.
    assert 'a.hidden = !state.isAdmin;' in html
