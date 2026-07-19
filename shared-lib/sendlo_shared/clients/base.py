"""Base HTTP client for service-to-service calls.

Wraps `httpx.AsyncClient` so every internal call automatically: propagates
the current request's correlation id, converts non-2xx responses and
transport errors into `ExternalServiceException` (handled uniformly by
`sendlo_shared.exceptions.handlers`), and uses one shared timeout policy.
Concrete clients (e.g. `InstagramServiceClient`) subclass this and add typed
methods for the specific endpoints they call.
"""

from typing import Any

import httpx

from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_current_request_id, get_logger

logger = get_logger("sendlo.clients")


class BaseServiceClient:
    """Common request/response handling for calling another Sendlo service."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 10.0) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        request_headers = dict(headers or {})
        request_id = get_current_request_id()
        if request_id:
            request_headers[REQUEST_ID_HEADER] = request_id

        try:
            response = await self._http.request(
                method, path, json=json, params=params, headers=request_headers
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "internal_api.http_error",
                extra={"path": path, "status_code": exc.response.status_code},
            )
            raise ExternalServiceException(
                f"{path} returned {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("internal_api.transport_error", extra={"path": path, "error": str(exc)})
            raise ExternalServiceException(f"{path} request failed: {exc}") from exc

        return response.json()
