"""Maintenance jobs for zero-maintenance operation.

Every submodule of this package registers its jobs with :func:`trading_system.ops.maintenance.register`
at import time. :func:`load_all` imports all submodules (auto-discovered), so adding a job is just
adding a module here. A module that fails to import is logged and skipped so it cannot disable the
other jobs. The ops scheduler calls ``load_all()`` then ``run_due_jobs(...)`` every tick.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from trading_system.ops.maintenance import JOBS, MaintenanceJob

log = logging.getLogger("trading_system.app.jobs")
LOAD_ERRORS: dict[str, str] = {}


def load_all() -> dict[str, MaintenanceJob]:
    for module in pkgutil.iter_modules(__path__):
        name = f"{__name__}.{module.name}"
        try:
            importlib.import_module(name)
            LOAD_ERRORS.pop(name, None)
        except Exception as exc:
            LOAD_ERRORS[name] = f"{type(exc).__name__}: {exc}"
            log.exception("maintenance job module %s failed to import; skipped", name)
    return JOBS
