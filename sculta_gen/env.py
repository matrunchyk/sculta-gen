"""Environment variable lookup for sculta-gen.

sculta-gen settings use the canonical ``SCULTA_GEN_*`` prefix. The older
``SCULTA_*`` names stay supported as a fallback when the canonical variable is
unset or empty. (``SCULTA_BIN`` / ``SCULTA_REPO`` / ``SCULTA_REF`` refer to the
upstream ``sculta`` library itself and are not aliased.)
"""
from __future__ import annotations

import os


def env_get(*names: str, default: str = "") -> str:
    """Return the first non-empty value among environment variables *names*.

    Names are checked in order, so pass the canonical ``SCULTA_GEN_*`` name first
    and legacy aliases after it. Unset or blank (whitespace-only) values are
    skipped. The returned value is stripped.
    """
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip()
    return default
