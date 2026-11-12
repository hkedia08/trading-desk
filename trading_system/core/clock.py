"""Wall-clock helper shared by every package.

Components take a ``clock``/``now_fn`` callable defaulting to :func:`utc_now`; tests inject a fake clock
instead of patching this module.
"""

from __future__ import annotations

from datetime import UTC, datetime


def utc_now() -> datetime:
    """The current time as a timezone-aware UTC ``datetime``."""
    return datetime.now(UTC)
