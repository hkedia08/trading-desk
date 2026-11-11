"""Structured JSON logging with run-scoped context and secret redaction."""

from __future__ import annotations

import contextvars
import json
import logging
import logging.handlers
import sys
import traceback
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from trading_system.secrets import on_secret_value

_CONTEXT: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("ts_log_context", default={})  # noqa: B039
_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
_HANDLER_TAG = "_trading_system_ops"


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    """Attach fields (run_id, market, step, ...) to every log record in this context."""
    token = _CONTEXT.set({**_CONTEXT.get(), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def current_context() -> dict[str, Any]:
    return dict(_CONTEXT.get())


def _exc_text(record: logging.LogRecord) -> str:
    """Formatted traceback; the (redacted) ``exc_text`` set by :class:`RedactingFilter` wins."""
    if record.exc_text:
        return record.exc_text
    if not record.exc_info:
        return ""
    return "".join(traceback.format_exception(*record.exc_info)).rstrip()


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        payload.update(_CONTEXT.get())
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            payload["exc"] = _exc_text(record)
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ctx = _CONTEXT.get()
        prefix = " ".join(f"{k}={v}" for k, v in ctx.items())
        base = f"{datetime.fromtimestamp(record.created, UTC):%Y-%m-%dT%H:%M:%SZ} {record.levelname:<8} " \
               f"{record.name}: {record.getMessage()}"
        if prefix:
            base += f" [{prefix}]"
        if record.exc_info:
            base += "\n" + _exc_text(record)
        return base


class RedactingFilter(logging.Filter):
    """Replace any known secret value appearing in a log record with ``***``.

    Covers the formatted message (incl. ``%`` args), string ``extra`` fields, the exception traceback and
    stack info. Values come from ``configure_logging(secrets=...)`` and from every value resolved by
    :mod:`trading_system.secrets` (registered automatically).
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self.secrets = sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True)

    def add(self, *secrets: str) -> None:
        self.secrets = sorted({*self.secrets, *(s for s in secrets if s and len(s) >= 4)}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secrets:
            try:
                message = record.getMessage()
            except Exception:  # malformed %-args: keep everything, redacted, rather than fail the caller
                message = f"{record.msg} {record.args!r}"
            record.msg = self.redact(message)
            record.args = None
            for key, value in list(record.__dict__.items()):
                if key not in _RESERVED and isinstance(value, str):
                    setattr(record, key, self.redact(value))
            if record.exc_info and not record.exc_text:
                record.exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip()
            if record.exc_text:
                record.exc_text = self.redact(record.exc_text)
            if record.stack_info:
                record.stack_info = self.redact(record.stack_info)
        return True


_redactor = RedactingFilter()
on_secret_value(_redactor.add)


def redactor() -> RedactingFilter:
    return _redactor


def configure_logging(
    *,
    level: str = "INFO",
    json_format: bool = True,
    console: bool = True,
    log_file: Path | None = None,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 10,
    secrets: Iterable[str] = (),
    stream: Any = None,
) -> logging.Logger:
    """Idempotently configure the ``trading_system`` logger tree."""
    logger = logging.getLogger("trading_system")
    for h in list(logger.handlers):
        if getattr(h, _HANDLER_TAG, False):
            logger.removeHandler(h)
            h.close()
    logger.setLevel(level.upper())
    logger.propagate = False
    _redactor.add(*secrets)
    fmt: logging.Formatter = JsonFormatter() if json_format else TextFormatter()
    handlers: list[logging.Handler] = []
    if console:
        handlers.append(logging.StreamHandler(stream or sys.stderr))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"))
    for h in handlers:
        h.setFormatter(fmt if not isinstance(h, logging.handlers.RotatingFileHandler) else JsonFormatter())
        h.addFilter(_redactor)
        setattr(h, _HANDLER_TAG, True)
        logger.addHandler(h)
    return logger
