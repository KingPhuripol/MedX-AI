"""Logging to stdout (S1-R57): JSON lines outside dev, plain text in dev (MEDX_LOG_FORMAT, MEDX_LOG_LEVEL).

Logs may be shipped off the machine, and patient data must never leave it (AGENTS.md rule 1). So:
- the access line (medx_backend.middleware) has the route template, never the raw path, query
  string, headers or body;
- tracebacks keep the exception type and the code location but drop the exception message, which
  can hold request values (a pydantic error, an SQL statement's parameters...);
- every line written during a request carries its request id, so the full story can be found
  without logging the data itself.
"""

import json
import logging
import sys
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime

from .config import Settings

request_id: ContextVar[str | None] = ContextVar("medx_request_id", default=None)
"""The current request's id, set by the request middleware."""

FIELDS = ("request_id", "method", "path", "status", "duration_ms", "principal")
"""Extra fields a log call may pass with `extra=`; they become JSON keys (or `key=value` in text)."""


def safe_traceback(exc: BaseException) -> str:
    """The traceback with exception types and code locations, but no exception messages."""
    lines: list[str] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        frames = traceback.extract_tb(exc.__traceback__)
        lines[:0] = [f"{type(exc).__module__}.{type(exc).__qualname__} (message hidden)"] + [
            f'  File "{f.filename}", line {f.lineno}, in {f.name}' for f in frames
        ]
        exc = exc.__cause__ or exc.__context__
    return "\n".join(lines)


class _Context(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "request_id", None) is None:
            record.request_id = request_id.get()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "at": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        line |= {k: getattr(record, k) for k in FIELDS if getattr(record, k, None) is not None}
        if record.exc_info and record.exc_info[1] is not None:
            line["error"] = safe_traceback(record.exc_info[1])
        return json.dumps(line, default=str)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        exc_info, record.exc_info, record.exc_text = record.exc_info, None, None
        try:
            text = super().format(record)
        finally:
            record.exc_info = exc_info
        extra = " ".join(f"{k}={getattr(record, k)}" for k in FIELDS if getattr(record, k, None) is not None)
        text = f"{text} [{extra}]" if extra else text
        if exc_info and exc_info[1] is not None:
            text += "\n" + safe_traceback(exc_info[1])
        return text


def setup(settings: Settings) -> None:
    """Send every log line to stdout in the configured format. Safe to call more than once."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if settings.log_format == "json" else TextFormatter())
    handler.addFilter(_Context())
    handler.medx = True  # marks our handler, so a second call replaces it and leaves others (e.g. pytest's) alone
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, "medx", False)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(settings.log_level.upper())
    # Uvicorn's own handlers would print in another format. Its access log has raw paths with query
    # strings, so it is turned off; medx_backend.middleware writes the access line instead.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    # HTTP clients log every URL they call at INFO; a URL can hold a patient id.
    for name in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
