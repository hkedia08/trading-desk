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


def port_available(port: int, host: str = LOOPBACK_HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def _run_server(
    cfg: UiConfig,
    out: TextIO,
    *,
    host: str,
    port: int,
    open_browser: bool,
    proxy_headers: bool,
    allowed_hosts: list[str] | None,
    banner: str,
) -> int:
    missing = missing_dependencies()
    if missing:
        out.write(f"missing packages: {', '.join(missing)}\n{MISSING_DEPS}\n")
        return 3
    import uvicorn

    from .app import create_app

    url = f"http://{LOOPBACK_HOST if host == '0.0.0.0' else host}:{port}/"  # noqa: S104 - display URL only
    available = port_available(port) if host == LOOPBACK_HOST else port_available(port, host)
    if not available:
        out.write(f"port {port} on {host} is already in use (dashboard already running? open {url}); "
                  "or choose another with --port\n")
        return 1
    app = create_app(cfg, allowed_hosts=allowed_hosts, warm=True)
    kwargs: dict[str, Any] = {
        "host": host, "port": port, "log_level": "warning",
        "access_log": False, "server_header": False, "proxy_headers": proxy_headers,
    }
    if proxy_headers:
        kwargs["forwarded_allow_ips"] = "*"
    server = uvicorn.Server(uvicorn.Config(app, **kwargs))
    if open_browser:
        def _open() -> None:
            for _ in range(100):
                if server.started:
                    webbrowser.open(url)
                    return
                time.sleep(0.1)

        threading.Thread(target=_open, name="open-browser", daemon=True).start()
    out.write(banner)
    out.flush()
    server.run()
    return 0


def serve(settings: Any, out: TextIO, *, port: int = DEFAULT_PORT, open_browser: bool = True,
          research_dir: Path | None = None, refresh_seconds: int = 60) -> int:
    """Serve the read-only production dashboard strictly on 127.0.0.1."""
    cfg = UiConfig.from_settings(settings, research_dir=research_dir, refresh_seconds=refresh_seconds)
    url = f"http://{LOOPBACK_HOST}:{port}/"
    banner = (f"Trading dashboard (READ-ONLY, {cfg.environment}) at {url}\n"
              f"  state:    {cfg.state_dir}\n  research: {cfg.research_dir}\n  Ctrl+C to stop.\n")
    return _run_server(cfg, out, host=LOOPBACK_HOST, port=port, open_browser=open_browser,
                       proxy_headers=False, allowed_hosts=None, banner=banner)


def serve_demo(cfg: UiConfig, out: TextIO, *, port: int = DEFAULT_PORT, open_browser: bool = True,
               public_demo: bool = False, allowed_hosts: list[str] | None = None) -> int:
    """Serve the read-only synthetic demo dashboard.

    Binds ``127.0.0.1`` by default. Only when ``public_demo=True`` (explicit ``--public-demo``
    or ``TS_DEMO_PUBLIC=1`` on the ``demo`` command) does it bind ``0.0.0.0`` with proxy headers
    and configurable ``allowed_hosts`` for hosted read-only containers.
    """
    host = "0.0.0.0" if public_demo else LOOPBACK_HOST  # noqa: S104 - opt-in public read-only demo mode only
    hosts = allowed_hosts if allowed_hosts is not None else (["*"] if public_demo else None)
    url = f"http://{LOOPBACK_HOST if public_demo else host}:{port}/"
    mode_tag = "PUBLIC READ-ONLY DEMO" if public_demo else "READ-ONLY DEMO"
    banner = (f"Trading Desk ({mode_tag}, synthetic data) listening on {host}:{port} ({url})\n"
              "  Ctrl+C to stop.\n")
    return _run_server(cfg, out, host=host, port=port, open_browser=open_browser and not public_demo,
                       proxy_headers=public_demo, allowed_hosts=hosts, banner=banner)
