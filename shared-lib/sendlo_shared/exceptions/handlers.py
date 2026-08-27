"""Centralized FastAPI exception handlers shared by every service.

Call `register_exception_handlers(app)` once when building the app so any
`AppException`, request validation error, or unhandled exception is turned
into the standard `APIResponse` envelope instead of FastAPI's default shape.
"""

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from sendlo_shared.exceptions import AppException
from sendlo_shared.logging import get_current_request_id, get_logger
from sendlo_shared.responses import ResponseMetadata, error_response

logger = get_logger("sendlo.errors")


def _request_id_metadata() -> ResponseMetadata | None:
    """`ResponseMetadata.request_id` is designed to carry the same id the
    `X-Request-ID` response header already does, for callers reading only
    the JSON body. Returns `None` (matching `error_response`'s existing
    default) when no request id is set, e.g. outside an active request
    context."""
    request_id = get_current_request_id()
    return ResponseMetadata(request_id=request_id) if request_id else None


def register_exception_handlers(app: FastAPI) -> None:
    """Register all shared exception handlers on `app`."""

    @app.exception_handler(AppException)
    async def handle_app_exception(request: Request, exc: AppException) -> JSONResponse:
        logger.warning(
            "app_exception",
            # "message" is a reserved LogRecord attribute name (set later by
            # getMessage()) — passing it via `extra` raises KeyError at log
            # time, inside the exception handler itself. Use "detail" instead.
            extra={"error_code": exc.error_code, "path": request.url.path, "detail": exc.message},
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=error_response(
                message=exc.message,
                errors=exc.errors or [{"code": exc.error_code, "message": exc.message}],
                metadata=_request_id_metadata(),
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = [
            {
                "field": ".".join(str(loc) for loc in err["loc"]),
                "message": err["msg"],
                "type": err["type"],
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=error_response(message="Validation failed", errors=errors, metadata=_request_id_metadata()),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_response(message=str(exc.detail), metadata=_request_id_metadata()),
        )

    @app.exception_handler(Exception)
    async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        # `metadata.request_id` is included here for consistency with the
        # other three handlers, but in practice it's usually `None`: a
        # truly-unregistered exception type is caught by Starlette's
        # `ServerErrorMiddleware`, which sits *outside* every app-level
        # middleware (including `RequestContextLogMiddleware`) — by the time
        # this handler runs, that middleware's own exception path has
        # already cleared the request-scoped context. This is a pre-existing
        # characteristic of the middleware stack, not something introduced
        # here — the `X-Request-ID` response *header* has never been set on
        # this specific path either, for the same reason.
        logger.exception("unhandled_exception", extra={"path": request.url.path})
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=error_response(message="An unexpected error occurred", metadata=_request_id_metadata()),
        )
