"""Container liveness probe: ``python -m trading_system.ui.healthcheck`` (exit 0 when /healthz answers 200).

The probe connects over loopback but presents a Host the server is configured to accept, so a deployment
that pins ``TS_ALLOWED_HOSTS`` to its public hostname stays healthy without widening the host policy.
"""

from __future__ import annotations

import os
import urllib.request
from collections.abc import Mapping

from . import DEFAULT_PORT, LOOPBACK_HOST


def probe_host(env: Mapping[str, str]) -> str:
    """A Host header value the demo server accepts, derived from ``TS_ALLOWED_HOSTS`` like ``demo --public-demo``."""
    hosts = [h.strip() for h in env.get("TS_ALLOWED_HOSTS", "").split(",") if h.strip()]
    exact = next((h for h in hosts if "*" not in h), None)
    if exact is not None:
        return exact
    suffix = next((h[1:] for h in hosts if h.startswith("*.") and len(h) > 2), None)
    return f"healthcheck{suffix}" if suffix else LOOPBACK_HOST


def main(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    port = int(env.get("PORT") or DEFAULT_PORT)
    request = urllib.request.Request(
        f"http://{LOOPBACK_HOST}:{port}/healthz", headers={"Host": probe_host(env)})
    with urllib.request.urlopen(request, timeout=4) as response:  # noqa: S310 - fixed loopback http URL
        return 0 if response.status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
