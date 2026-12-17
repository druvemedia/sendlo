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

from sendlo_shared.logging.privacy import install_log_privacy

_request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
_user_id_ctx: ContextVar[str | None] = ContextVar("user_id", default=None)


class RequestContextFilter(logging.Filter):
    """Injects `request_id` / `user_id` from contextvars into every log record.

    Only fills in `request_id`/`user_id` when the log call didn't already
    supply one via `extra` — e.g. `logger.warning(..., extra={"user_id":
    str(some_id)})`. Previously this unconditionally overwrote both fields
    on every record, which silently discarded any explicit value a caller
    passed (typically clobbering it to `None` outside an active request
    context, e.g. in a background/best-effort code path) — several call
    sites across the codebase learned to work around this by using a
    differently-named field (`target_service`, `notify_user_id`) instead of
    fixing the root cause. `service` has no legitimate caller passing it via
    `extra`, so it stays unconditional.
    """

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def filter(self, record: logging.LogRecord) -> bool:
        record.service = self.service_name
        if not hasattr(record, "request_id"):
            record.request_id = _request_id_ctx.get()
        if not hasattr(record, "user_id"):
            record.user_id = _user_id_ctx.get()
        return True


def configure_logging(service_name: str, log_level: str = "INFO", *, protect_credentials: bool = False) -> None:
    """Configure the root logger to emit structured JSON to stdout.

    `protect_credentials` is for services that handle one-time codes or phone
    numbers; see `sendlo_shared.logging.privacy`.
    """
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

    if protect_credentials:
        install_log_privacy()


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
