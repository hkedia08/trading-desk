"""Read-only local web dashboard for the paper trading system (``python -m trading_system ui``).

Everything in this package only *reads* state: SQLite databases are opened with ``mode=ro`` URIs and
``PRAGMA query_only``, JSON/CSV files are read, and the web app exposes GET routes only. It never
places, cancels or modifies orders and never touches the kill switch.
"""

from __future__ import annotations

DEFAULT_PORT = 8787
LOOPBACK_HOST = "127.0.0.1"
