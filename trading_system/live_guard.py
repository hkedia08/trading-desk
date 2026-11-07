"""Single source of truth for the LIVE-trading confirmation secret.

LIVE trading needs, in every layer, BOTH an explicit configuration opt-in
(``allow_live=True`` / ``trading.allow_live = true``) AND this secret set to the
exact confirmation phrase. The broker adapters, the ops config validator and the
application factory all use these constants, so there is exactly one variable
for an operator to set (or, deliberately, not set).
"""

from __future__ import annotations

import os
from collections.abc import Mapping

LIVE_CONFIRM_ENV = "TS_LIVE_CONFIRM"
LIVE_CONFIRM_VALUE = "I_UNDERSTAND_LIVE_RISK"


def live_confirmed(env: Mapping[str, str | None] | None = None) -> bool:
    """True only if ``env`` (default: the process environment) carries the exact phrase."""
    source: Mapping[str, str | None] = os.environ if env is None else env
    return source.get(LIVE_CONFIRM_ENV) == LIVE_CONFIRM_VALUE


def live_confirm_hint() -> str:
    return f"{LIVE_CONFIRM_ENV}={LIVE_CONFIRM_VALUE}"
