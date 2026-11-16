"""Companion environments: run another environment's scheduler tick after this one, fully isolated.

``[companion] environments = ["sandbox"]`` in the *paper* configuration makes every paper scheduler tick
(``scheduler --once``, the 15-minute Tick task) finish its own market runs and maintenance first and then start
``python -m trading_system --env sandbox scheduler --once`` as a **separate process**: separate state directory,
logs, OMS ledger, risk state, kill switch and run locks. The companion's outcome never changes the paper tick's
exit code or state: a crash, configuration error or timeout (``timeout_minutes``, the process is killed) is only
logged here and in ``<companion log_dir>/task-companion.log``, where the companion's own output goes.

Only ``sandbox`` may be a companion (validated in :mod:`trading_system.ops.config`); a companion never starts
companions of its own (``TS_COMPANION_OF`` is set in its environment).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ConfigError, Settings, load_settings

log = logging.getLogger("trading_system.ops.companion")

CHILD_FLAG = "TS_COMPANION_OF"
LOG_NAME = "task-companion.log"
MAX_LOG_BYTES = 10 * 1024 * 1024
KEEP_LOGS = 3


def user_config_file(settings: Settings) -> Path | None:
    """The user config file this process loaded (the first source that is a file path), if any."""
    for source in settings.sources:
        if source.startswith("package:"):
            continue
        if source.startswith("env:") or source == "overrides":
            return None
        return Path(source)
    return None


def _rotate(path: Path) -> None:
    try:
        if not path.exists() or path.stat().st_size < MAX_LOG_BYTES:
            return
        for i in range(KEEP_LOGS - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i}")
            if src.exists():
                src.replace(path.with_name(f"{path.name}.{i + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
    except OSError:
        log.warning("companion log rotation skipped for %s", path, exc_info=True)


def run_companions(settings: Settings, *, environ: Mapping[str, str] | None = None,
                   runner: Callable[..., Any] = subprocess.run, python: str | None = None,
                   now: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> list[dict[str, Any]]:
    """Run each configured companion's ``scheduler --once`` in its own process; never raises."""
    base = dict(os.environ if environ is None else environ)
    if base.get(CHILD_FLAG) or not settings.companions:
        return []
    config_file = user_config_file(settings)
    results: list[dict[str, Any]] = []
    for env in settings.companions:
        child_env = {**base, "TS_ENV": env, CHILD_FLAG: settings.environment}
        result: dict[str, Any] = {"environment": env}
        try:
            child = load_settings(env, config_file=config_file, environ=child_env, validate_secrets=False)
        except ConfigError as exc:
            result.update(status="config_error", error=str(exc))
            log.warning("companion %s not started: configuration error: %s", env, exc)
            results.append(result)
            continue
        cmd = [python or sys.executable, "-m", "trading_system", "--env", env,
               *(["--config", str(config_file)] if config_file else []), "scheduler", "--once"]
        log_path = child.paths.log_dir / LOG_NAME
        result["log"] = str(log_path)
        started = time.monotonic()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _rotate(log_path)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"===== {now().isoformat(timespec='seconds')} START companion env={env} "
                         f"of={settings.environment}\n")
                fh.flush()
                try:
                    proc = runner(cmd, stdout=fh, stderr=subprocess.STDOUT, env=child_env, check=False,
                                  timeout=settings.companion_timeout.total_seconds())
                    code = int(proc.returncode)
                    result.update(status="ok" if code in (0, 2) else "failed", exit_code=code)
                except subprocess.TimeoutExpired:
                    result.update(status="timeout", error=f"killed after {settings.companion_timeout}")
                fh.write(f"===== {now().isoformat(timespec='seconds')} END companion env={env} "
                         f"result={result.get('exit_code', result['status'])}\n")
        except Exception as exc:  # a companion must never break the parent tick
            result.update(status="error", error=f"{type(exc).__name__}: {exc}")
        result["duration_s"] = round(time.monotonic() - started, 1)
        if result["status"] == "ok":
            log.info("companion %s finished (exit %s)", env, result.get("exit_code"), extra={"companion": result})
        else:
            log.warning("companion %s did not finish cleanly: %s", env, result.get("error") or
                        f"exit {result.get('exit_code')}", extra={"companion": result})
        results.append(result)
    return results
