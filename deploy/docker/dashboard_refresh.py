"""Read-only dashboard sidecar for the Docker Compose deployment.

The live data volume is mounted read-only. Every REFRESH_SECONDS this process:
  1. snapshots the state directory (SQLite via the online-backup API) into a tmpfs,
  2. runs ``python -m trading_system report`` against the snapshot,
  3. atomically publishes the HTML into SITE_DIR,
and serves SITE_DIR with the stdlib http.server (the same server as ``python -m http.server``).

Working on a snapshot means the report never needs write access to the live state,
so the scheduler's SQLite locks and files are never touched.

Environment:
  TS_HOME           live data root (read-only mount)            default /data
  TS_ENV            environment name                            default paper
  STATE_SUBDIR      state dir relative to TS_HOME               default var/<TS_ENV>/state
  SNAPSHOT_DIR      scratch TS_HOME for the report run          default /tmp/ts-snapshot
  SITE_DIR          directory that is served                    default /tmp/ts-site
  REFRESH_SECONDS   seconds between report refreshes            default 300
  DASHBOARD_BIND    bind address inside the container           default 0.0.0.0
  DASHBOARD_PORT    port inside the container                   default 8080
"""

from __future__ import annotations

import functools
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("dashboard")

ENV = os.environ.get("TS_ENV", "paper")
LIVE_HOME = Path(os.environ.get("TS_HOME", "/data"))
STATE_SUBDIR = Path(os.environ.get("STATE_SUBDIR", f"var/{ENV}/state"))
SNAPSHOT_DIR = Path(os.environ.get("SNAPSHOT_DIR", "/tmp/ts-snapshot"))  # noqa: S108 - private tmpfs in container
SITE_DIR = Path(os.environ.get("SITE_DIR", "/tmp/ts-site"))  # noqa: S108 - private tmpfs in container
REFRESH_SECONDS = max(30, int(os.environ.get("REFRESH_SECONDS", "300")))
BIND = os.environ.get("DASHBOARD_BIND", "0.0.0.0")  # noqa: S104 - container port is published on 127.0.0.1 only
PORT = int(os.environ.get("DASHBOARD_PORT", "8080"))
REPORT_TIMEOUT_SECONDS = 600

_SQLITE_SUFFIXES = (".sqlite", ".sqlite3", ".db")
_SKIP_SUFFIXES = ("-journal", "-wal", "-shm")

PLACEHOLDER = """<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="30"><title>Trading system dashboard</title></head>
<body><p>Dashboard not generated yet (environment: {env}). This page refreshes automatically.</p>
<p>{detail}</p></body></html>"""

INDEX = """<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="0; url=dashboard.html"><title>Trading system</title></head>
<body><a href="dashboard.html">dashboard</a></body></html>"""


def _copy_sqlite(src: Path, dst: Path) -> None:
    """Consistent copy of a live SQLite file without writing next to it."""
    last_error: Exception | None = None
    for query in ("mode=ro", "mode=ro&immutable=1"):
        try:
            source = sqlite3.connect(f"file:{src.as_posix()}?{query}", uri=True, timeout=30)
            try:
                target = sqlite3.connect(dst)
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()
            return
        except sqlite3.Error as exc:
            last_error = exc
            dst.unlink(missing_ok=True)
    log.warning("sqlite backup of %s failed (%s); falling back to file copy", src, last_error)
    shutil.copy2(src, dst)


def snapshot() -> None:
    src_root = LIVE_HOME / STATE_SUBDIR
    final = SNAPSHOT_DIR / STATE_SUBDIR
    staging = final.with_name(final.name + ".new")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    if src_root.is_dir():
        for src in src_root.rglob("*"):
            rel = src.relative_to(src_root)
            dst = staging / rel
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            elif src.name.endswith(_SKIP_SUFFIXES):
                continue
            elif src.suffix in _SQLITE_SUFFIXES:
                dst.parent.mkdir(parents=True, exist_ok=True)
                _copy_sqlite(src, dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    else:
        log.warning("state directory %s does not exist yet", src_root)
    shutil.rmtree(final, ignore_errors=True)
    staging.rename(final)


def render() -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    target = SITE_DIR / "dashboard.html"
    pending = SITE_DIR / "dashboard.next.html"
    env = dict(os.environ, TS_HOME=str(SNAPSHOT_DIR), TS_ENV=ENV)
    try:
        snapshot()
        proc = subprocess.run(
            [sys.executable, "-m", "trading_system", "--env", ENV, "report", "--output", str(pending)],
            env=env, cwd=str(SNAPSHOT_DIR), capture_output=True, text=True, timeout=REPORT_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # keep serving the last good dashboard
        log.exception("dashboard refresh failed: %s", exc)
        detail = f"Last refresh failed: {type(exc).__name__}"
    else:
        if proc.returncode == 0 and pending.is_file():
            pending.replace(target)
            log.info("dashboard refreshed")
            return
        log.error("report exited %s: %s", proc.returncode, (proc.stderr or proc.stdout).strip()[-2000:])
        detail = f"Last refresh failed with exit code {proc.returncode}; see container logs."
    if not target.exists():
        target.write_text(PLACEHOLDER.format(env=ENV, detail=detail), encoding="utf-8")


def refresh_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        render()
        stop.wait(REFRESH_SECONDS)


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def log_message(self, format: str, *args: object) -> None:
        log.debug("%s - %s", self.address_string(), format % args)


def main() -> int:
    logging.basicConfig(level=os.environ.get("DASHBOARD_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "index.html").write_text(INDEX, encoding="utf-8")
    if not (SITE_DIR / "dashboard.html").exists():
        (SITE_DIR / "dashboard.html").write_text(PLACEHOLDER.format(env=ENV, detail="Generating..."),
                                                 encoding="utf-8")

    stop = threading.Event()
    worker = threading.Thread(target=refresh_loop, args=(stop,), name="refresh", daemon=True)
    worker.start()

    server = ThreadingHTTPServer((BIND, PORT), functools.partial(Handler, directory=str(SITE_DIR)))

    def _shutdown(signum: int, _frame: object) -> None:
        log.info("signal %s received, shutting down", signum)
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    log.info("serving %s on http://%s:%s/ (refresh every %ss, env=%s)", SITE_DIR, BIND, PORT, REFRESH_SECONDS, ENV)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
