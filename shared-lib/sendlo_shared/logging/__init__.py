"""Structured JSON logging shared by every service.

Call `configure_logging(service_name, log_level)` once at startup. Use
`request_context` (contextvars) to attach `request_id` / `user_id` to every
log line emitted while handling a request, without threading them through
every function signature.
"""

import logging
import sys
from contextvars import ContextVar
from typing import Any

from pythonjsonlogger.json import JsonFormatter

_request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
_user_id_ctx: ContextVar[str | None] = ContextVar("user_id", default=None)


class RequestContextFilter(logging.Filter):
    """Injects `request_id` / `user_id` from contextvars into every log record."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def filter(self, record: logging.LogRecord) -> bool:
        record.service = self.service_name
        record.request_id = _request_id_ctx.get()
        record.user_id = _user_id_ctx.get()
        return True


def configure_logging(service_name: str, log_level: str = "INFO") -> None:
    """Configure the root logger to emit structured JSON to stdout."""
    handler = logging.StreamHandler(sys.stdout)
    formatter = JsonFormatter(
        "%(asctime)s %(levelname)s %(service)s %(name)s %(message)s "
        "%(request_id)s %(user_id)s",
        rename_fields={"levelname": "level", "asctime": "timestamp"},
        timestamp=True,
    )
    handler.setFormatter(formatter)
    handler.addFilter(RequestContextFilter(service_name))

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(log_level.upper())

    # Quiet noisy third-party loggers to WARNING unless the app is in DEBUG.
    for noisy_logger in ("uvicorn.access", "aio_pika", "aiormq"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)


def set_request_context(*, request_id: str | None = None, user_id: str | None = None) -> None:
    """Set the request-scoped context read by `RequestContextFilter`."""
    if request_id is not None:
        _request_id_ctx.set(request_id)
    if user_id is not None:
        _user_id_ctx.set(user_id)


def clear_request_context() -> None:
    _request_id_ctx.set(None)
    _user_id_ctx.set(None)


def get_current_request_id() -> str | None:
    """Read the current request/correlation id, if one is set.

    Used to propagate the same id into outbound HTTP calls
    (`sendlo_shared.clients`) and published events (`sendlo_shared.event_bus`)
    so one comment-to-DM flow can be traced across all four services.
    """
    return _request_id_ctx.get()


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def log_extra(**kwargs: Any) -> dict[str, Any]:
    """Convenience helper: `logger.info("msg", extra=log_extra(key=value))`."""
    return {"extra": kwargs}
