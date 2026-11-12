"""Small filesystem helpers shared across packages."""

from __future__ import annotations

import os
import tempfile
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


def atomic_write_bytes(path: Path, data: bytes, *, retry: bool = False) -> None:
    """Write ``data`` to ``path`` via a temp file + fsync + rename, so readers never see partial content.

    The parent directory is created if needed and the temp file is removed on any failure. With
    ``retry`` the final rename uses :func:`replace_with_retry` (tolerates brief Windows reader locks).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if retry:
            replace_with_retry(tmp, path)
        else:
            Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
