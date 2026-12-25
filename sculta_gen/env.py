"""Environment variable lookup for sculta-gen.

sculta-gen settings use the ``SCULTA_GEN_*`` prefix only. (``SCULTA_BIN`` /
``SCULTA_REPO`` / ``SCULTA_REF`` refer to the upstream ``sculta`` library itself.)
"""
from __future__ import annotations

import os


def env_get(*names: str, default: str = "") -> str:
    """Return the first non-empty value among environment variables *names*.

    Names are checked in order (e.g. ``SCULTA_GEN_OPENAI_BASE_URL`` before the
    standard ``OPENAI_BASE_URL``). Unset or blank (whitespace-only) values are
    skipped. The returned value is stripped.
    """
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip()
    return default
