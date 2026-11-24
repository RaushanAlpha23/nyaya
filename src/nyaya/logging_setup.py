"""Structured logging: one line per event, tagged with the request and tenant it belongs to.

Why it exists: when something fails at 3 a.m., "which request, which tenant?" must be answerable
from the logs alone. The request id also goes into audit_log.request_id and the X-Request-ID
response header, so one id ties together the log lines, the audit entries and the client's report.

How the tagging works: request_id and tenant_id live in ContextVars (a value that is private to
the current request, even with thousands of requests in flight). A log-record factory copies them
onto EVERY log record, whichever logger or handler is used, so no code has to pass them around.

Two output formats: readable lines for local development, JSON lines for anything else.
Standard library only, so there is no extra dependency to maintain.
"""

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from nyaya.config import Settings

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)

_HANDLER_NAME = "nyaya"

# Attributes every LogRecord has. Anything else on a record came from `extra=`: a custom field.
_STANDARD_FIELDS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "request_id",
    "tenant_id",
}


class _ContextRecordFactory:
    """Wraps the normal record factory and stamps request_id and tenant_id onto each record."""

    def __init__(self, previous: Any) -> None:
        self._previous = previous

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record: logging.LogRecord = self._previous(*args, **kwargs)
        record.request_id = request_id_var.get()
        record.tenant_id = tenant_id_var.get()
        return record


def _custom_fields(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in record.__dict__.items() if k not in _STANDARD_FIELDS}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None)
        tenant_id = getattr(record, "tenant_id", None)
        if request_id:
            payload["request_id"] = request_id
        if tenant_id:
            payload["tenant_id"] = tenant_id
        for key, value in _custom_fields(record).items():
            payload.setdefault(key, value)  # never let a custom field overwrite a core one
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        line = f"{stamp} {record.levelname:<7} {record.name} {record.getMessage()}"
        fields = _custom_fields(record)
        if fields:
            line += " " + " ".join(f"{k}={v}" for k, v in fields.items())
        request_id = getattr(record, "request_id", None)
        tenant_id = getattr(record, "tenant_id", None)
        if request_id:
            line += f" [req={request_id}]"
        if tenant_id:
            line += f" [tenant={tenant_id}]"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def configure_logging(level: str = "INFO", json_logs: bool = False) -> None:
    """Set up the root logger. Safe to call more than once (it replaces its own handler)."""
    current = logging.getLogRecordFactory()
    if not isinstance(current, _ContextRecordFactory):
        logging.setLogRecordFactory(_ContextRecordFactory(current))

    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler.get_name() == _HANDLER_NAME:
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(JsonFormatter() if json_logs else ConsoleFormatter())
    root.addHandler(handler)
    root.setLevel(level)

    # Uvicorn installs its own handlers. Send its messages through ours instead, and drop its
    # access log, because the request middleware writes a richer one (with request id and tenant).
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True


def configure_from_settings(settings: Settings) -> None:
    json_logs = settings.log_json if settings.log_json is not None else settings.env != "local"
    configure_logging(settings.log_level, json_logs=json_logs)


@contextmanager
def bind_tenant(tenant_id: str | None) -> Iterator[None]:
    """Tag log lines written inside the block with a tenant id."""
    token = tenant_id_var.set(tenant_id)
    try:
        yield
    finally:
        tenant_id_var.reset(token)
