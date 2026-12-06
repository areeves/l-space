"""Logging: a request id on every record, optional JSON output, and no query strings in the
access log.

The access log is the one place a request's URL is written down, and a query string can carry
library content (the ``cursor`` of ``GET /library/books`` is a title), so it is cut off there.
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

# The id of the request being handled in this thread or task, "-" outside one.
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_HANDLER_NAME = "l-space"
_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"
# What a record has beyond the standard attributes is a field to write out in JSON; this is
# where ``extra={"fields": {...}}`` is read.
_FIELDS = "fields"


def install_record_factory() -> None:
    """Give every log record a ``request_id``. Safe to call again."""
    factory = logging.getLogRecordFactory()
    if getattr(factory, "_l_space", False):
        return

    def with_request_id(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = factory(*args, **kwargs)
        record.request_id = request_id_var.get()
        return record

    with_request_id._l_space = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(with_request_id)


class JsonFormatter(logging.Formatter):
    """One JSON object per line: time, level, logger, request id, message, any ``fields`` the
    call passed, and the traceback if there is one."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        fields = getattr(record, _FIELDS, None)
        if isinstance(fields, dict):
            entry.update({k: v for k, v in fields.items() if k not in entry})
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class WithoutQueryString(logging.Filter):
    """For ``uvicorn.access``: its records carry the request path, query string included, as the
    third argument. Replace it with the path alone."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = args[2].split("?", 1)[0]
            record.args = (*args[:2], path, *args[3:])
        return True


def configure_logging(level: str, log_format: str) -> None:
    """Set the level and the output format. Called whenever an app is created, so it replaces
    what an earlier call set up instead of adding to it."""
    install_record_factory()
    formatter = JsonFormatter() if log_format == "json" else logging.Formatter(_TEXT_FORMAT)
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if h.get_name() != _HANDLER_NAME]
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(formatter)
    root.addHandler(handler)
    root.setLevel(level)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, WithoutQueryString) for f in access.filters):
        access.addFilter(WithoutQueryString())
    # uvicorn writes its own lines with its own handlers; in JSON mode they use ours, so the
    # whole output has one format.
    for name in ("uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if log_format == "json":
            logger.handlers = [handler]
            logger.propagate = False
