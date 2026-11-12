"""Launch the read-only dashboard on 127.0.0.1 (never any other interface)."""

from __future__ import annotations

import socket
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, TextIO

from . import DEFAULT_PORT, LOOPBACK_HOST
from .production import UiConfig

MISSING_DEPS = ('The dashboard needs the optional "ui" dependencies. Install the pinned versions with:\n'
                '    python -m pip install -c requirements.lock -e ".[ui]"')


def missing_dependencies() -> list[str]:
    import importlib.util

    return [m for m in ("fastapi", "uvicorn", "jinja2") if importlib.util.find_spec(m) is None]


def port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((LOOPBACK_HOST, port))
        except OSError:
            return False
    return True


def serve(settings: Any, out: TextIO, *, port: int = DEFAULT_PORT, open_browser: bool = True,
          research_dir: Path | None = None, refresh_seconds: int = 60) -> int:
    missing = missing_dependencies()
    if missing:
        out.write(f"missing packages: {', '.join(missing)}\n{MISSING_DEPS}\n")
        return 3
    import uvicorn

    from .app import create_app

    cfg = UiConfig.from_settings(settings, research_dir=research_dir, refresh_seconds=refresh_seconds)
    url = f"http://{LOOPBACK_HOST}:{port}/"
    if not port_available(port):
        out.write(f"port {port} on {LOOPBACK_HOST} is already in use (dashboard already running? open {url}); "
                  "or choose another with --port\n")
        return 1
    app = create_app(cfg, warm=True)
    server = uvicorn.Server(uvicorn.Config(app, host=LOOPBACK_HOST, port=port, log_level="warning",
                                           access_log=False, server_header=False, proxy_headers=False))
    if open_browser:
        def _open() -> None:
            for _ in range(100):
                if server.started:
                    webbrowser.open(url)
                    return
                time.sleep(0.1)

        threading.Thread(target=_open, name="open-browser", daemon=True).start()
    out.write(f"Trading dashboard (READ-ONLY, {cfg.environment}) at {url}\n"
              f"  state:    {cfg.state_dir}\n  research: {cfg.research_dir}\n  Ctrl+C to stop.\n")
    out.flush()
    server.run()
    return 0
