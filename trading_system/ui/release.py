"""Identify the running build: Lab engine version plus the source commit, when the host provides one."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

ENGINE_VERSION = "lab-v3.5"
# Every engine identifier this project has published; saved results claiming any other engine cannot be matched.
KNOWN_ENGINE_VERSIONS = ("lab-v3", "lab-v3.1", "lab-v3.2", "lab-v3.3", "lab-v3.4", ENGINE_VERSION)
REPOSITORY_URL = "https://github.com/hkedia08/trading-desk"

# First match wins: an explicit image build argument, then platform-provided Git metadata.
_COMMIT_SOURCES = (
    ("TS_RELEASE_SHA", "build"),
    ("VERCEL_GIT_COMMIT_SHA", "vercel"),
    ("RENDER_GIT_COMMIT", "render"),
)
_SHA = re.compile(r"[0-9a-f]{7,40}")


def release_info(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return public, non-secret build identity; ``commit`` is ``None`` when the host did not supply one."""
    env = os.environ if environ is None else environ
    for key, source in _COMMIT_SOURCES:
        value = env.get(key, "").strip().lower()
        if _SHA.fullmatch(value):
            return {
                "engine_version": ENGINE_VERSION,
                "commit": value,
                "short": value[:12],
                "source": source,
                "url": f"{REPOSITORY_URL}/commit/{value}",
            }
    return {"engine_version": ENGINE_VERSION, "commit": None, "short": None, "source": "unknown", "url": None}
