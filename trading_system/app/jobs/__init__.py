"""Maintenance jobs for zero-maintenance operation.

Every submodule of this package registers its jobs with :func:`trading_system.ops.maintenance.register`
at import time. :func:`load_all` imports all submodules (auto-discovered), so adding a job is just
adding a module here. The ops scheduler calls ``load_all()`` then ``run_due_jobs(...)`` every tick.
"""

from __future__ import annotations

import importlib
import pkgutil

from trading_system.ops.maintenance import JOBS, MaintenanceJob


def load_all() -> dict[str, MaintenanceJob]:
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}")
    return JOBS
