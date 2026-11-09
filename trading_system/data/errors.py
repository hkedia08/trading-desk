"""Typed failures raised by the data layer.

Callers (strategies, schedulers) should treat every ``DataError`` as a reason to
refuse trading for the affected instrument rather than guessing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .quality import QualityReport


class DataError(Exception):
    """Base class for all market-data failures."""


class DataUnavailableError(DataError):
    """The source has no data for the request (HTTP 404, empty series, no rows)."""


class DataNotYetPublishedError(DataUnavailableError):
    """Official post-close data for a recent session is not published *yet* (e.g. today's bhavcopy,
    a special/Muhurat session filed late). Schedulers retry on a short cadence instead of failing."""


class AccessDeniedError(DataError):
    """The source refused access (HTTP 403/429). Requests are stopped, never bypassed."""


class TransientSourceError(DataError):
    """Network failure or retryable server error that exhausted its retries."""


class SchemaError(DataError):
    """The source responded with an unexpected format; nothing is inferred from it."""


class CalendarCoverageError(DataError):
    """The trading calendar has no verified data for the requested year."""


class DataQualityError(DataError):
    """Bars failed one or more blocking quality checks; trading must be refused."""

    def __init__(self, report: QualityReport) -> None:
        self.report = report
        blocking = report.failures or report.warnings
        names = ", ".join(check.name for check in blocking) or "unknown"
        kind = "FAILED" if report.failures else "blocked on warnings"
        super().__init__(f"Data quality {kind} for {report.market}:{report.symbol} ({report.source}): {names}")
