"""Small filesystem helpers shared across packages."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path

REPLACE_DELAYS_S = (0.05, 0.05, 0.1, 0.1, 0.2, 0.2, 0.3, 0.3, 0.5)


def replace_with_retry(src: str | os.PathLike[str], dst: str | os.PathLike[str], *,
                       delays: tuple[float, ...] = REPLACE_DELAYS_S,
                       sleep: Callable[[float], None] = time.sleep) -> None:
    """``os.replace`` that retries on ``PermissionError``.

    On Windows a reader without ``FILE_SHARE_DELETE`` (dashboard, antivirus, indexer) briefly holding the
    target makes ``os.replace`` fail with WinError 5/32; such holds are short, so retry a few times
    (about 2 s in total) before giving up with the last error.
    """
    for delay in delays:
        try:
            Path(src).replace(dst)
            return
        except PermissionError:
            sleep(delay)
    Path(src).replace(dst)
