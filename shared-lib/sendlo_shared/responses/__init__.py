"""Standard API response envelope used by every endpoint in every service.

Every endpoint returns `{success, message, data, errors, metadata}` so
clients can rely on one shape regardless of which service answered.
"""

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ResponseMetadata(BaseModel):
    """Optional metadata about the request/response (pagination, request id, etc.)."""

    request_id: str | None = None
    page: int | None = None
    page_size: int | None = None
    total: int | None = None


class APIResponse(BaseModel, Generic[T]):
    """The standard envelope every endpoint returns."""

    success: bool
    message: str
    data: T | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)
    metadata: ResponseMetadata | None = None


def success_response(
    *,
    data: Any = None,
    message: str = "Success",
    metadata: ResponseMetadata | None = None,
) -> dict[str, Any]:
    """Build a successful response envelope as a plain dict (FastAPI will serialize it)."""
    return {
        "success": True,
        "message": message,
        "data": data,
        "errors": [],
        "metadata": metadata.model_dump() if metadata else None,
    }


def error_response(
    *,
    message: str = "An error occurred",
    errors: list[dict[str, Any]] | None = None,
    metadata: ResponseMetadata | None = None,
) -> dict[str, Any]:
    """Build a failed response envelope as a plain dict."""
    return {
        "success": False,
        "message": message,
        "data": None,
        "errors": errors or [],
        "metadata": metadata.model_dump() if metadata else None,
    }
