"""Vercel Hobby native FastAPI ASGI entrypoint for the Trading Desk read-only synthetic demo.

Seeds deterministic synthetic paper & research state into a dedicated temp directory
(``/tmp/trading-desk-demo`` on Linux/Vercel; never touches ``var/paper``) once per cold start
and exposes the strictly read-only FastAPI ``app`` (``GET``/``HEAD`` only, ``405`` on all
mutations, SQLite opened ``mode=ro``).
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI

REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_repo_on_path() -> None:
    root_str = str(REPO_ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def parse_allowed_hosts(environ: Mapping[str, str] | None = None) -> list[str]:
    """Return TrustedHostMiddleware hosts from ``TS_ALLOWED_HOSTS`` or ``['*']`` for the public demo."""
    env = os.environ if environ is None else environ
    raw = env.get("TS_ALLOWED_HOSTS", "").strip()
    hosts = [host.strip() for host in raw.split(",") if host.strip()] if raw else []
    return hosts or ["*"]


def default_demo_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the cold-start synthetic demo directory (``/tmp/trading-desk-demo`` on Linux/Vercel)."""
    env = os.environ if environ is None else environ
    override = env.get("TS_DEMO_DIR", "").strip()
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / "trading-desk-demo"


def build_demo_app(
    *,
    demo_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Seed deterministic synthetic state (idempotently) and build the read-only FastAPI app."""
    _ensure_repo_on_path()

    from trading_system.ops.config import load_settings
    from trading_system.ui.app import create_app
    from trading_system.ui.config import UiConfig
    from trading_system.ui.demo_seed import seed_demo_state

    env = os.environ if environ is None else environ
    target = demo_dir if demo_dir is not None else default_demo_dir(env)
    demo = seed_demo_state(target, now=now)
    settings = load_settings("paper", environ={"TS_HOME": str(demo.home)}, validate_secrets=False)
    cfg = UiConfig(
        environment="demo",
        mode="PAPER",
        state_dir=demo.state_dir,
        report_dir=demo.report_dir,
        research_dir=demo.research_dir,
        markets=tuple(m.value for m in settings.markets),
        benchmarks=dict(settings.benchmarks),
        heartbeat_file=demo.state_dir / "heartbeat.json",
        heartbeat_stale_after=settings.heartbeat_stale_after,
        refresh_seconds=60,
        settings=settings,
        state_label="synthetic demo",
        research_label="synthetic demo",
        snapshot_at=demo.snapshot_at,
    )
    return create_app(cfg, clock=clock, allowed_hosts=parse_allowed_hosts(env), warm=False)


app = build_demo_app()
