"""Shared ASGI middleware: request id / latency logging and security headers."""

import time
import uuid

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.logging import clear_request_context, get_logger, set_request_context

logger = get_logger("sendlo.http")


class RequestContextLogMiddleware(BaseHTTPMiddleware):
    """Assigns a request id, logs latency/status, and clears context afterwards."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER, str(uuid.uuid4()))
        set_request_context(request_id=request_id)
        start = time.perf_counter()

        try:
            response = await call_next(request)
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            response.headers[REQUEST_ID_HEADER] = request_id
            logger.info(
                "http.request",
                extra={
                    "path": request.url.path,
                    "method": request.method,
                    "status_code": response.status_code,
                    "latency_ms": duration_ms,
                },
            )
            return response
        except Exception:
            logger.exception(
                "http.request.failed",
                extra={"path": request.url.path, "method": request.method},
            )
            raise
        finally:
            # Context must be cleared on every path, including when
            # `call_next` raises — previously this only ran after the
            # success-path logging above, so an unhandled exception left
            # the request id/user id set for whatever ran next on this task.
            # The success-path logging is deliberately inside the `try` (not
            # after it) so it still runs with the request id in context,
            # before this `finally` clears it.
            clear_request_context()


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds standard hardening headers to every response."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        return response
