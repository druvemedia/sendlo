"""AI-COMMON-5: thin peer-service HTTP client for Review Service's
`GET /api/v1/internal/review/ai/providers/effective` — the one piece of
configuration GMB needs but doesn't own (the global AI provider chain).
Mirrors notification-service's `AuthServiceClient`
(`GET /internal/users/{id}/contact-info`) exactly: a plain internal
peer-service lookup with no acting-admin concept, gated server-side by
`build_service_auth_dependency` (not `build_admin_service_auth_dependency`).

Deliberately minimal — CONFIGURATION TRANSPORT ONLY. No provider adapter
logic, no fallback/retry loop, no provider-selection algorithm: those all
stay in `sendlo_ai` / `remote_provider_config.py`. This class only knows
how to fetch and shape-check one HTTP response.

Returns `None` on ANY failure (network error, non-200, malformed JSON,
wrong shape) — the caller (`RemoteProviderConfigCache`) decides how to
handle that (serve a stale cached copy, or fail closed). A `None` here is
never conflated with "Review Service returned an empty chain" (a
genuinely different, valid state — see that module).
"""

from __future__ import annotations

import httpx

from app.core.config import Settings
from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.logging import get_current_request_id, get_logger

logger = get_logger("gmb-service.review_service_client")

_EFFECTIVE_PROVIDERS_PATH = "/api/v1/internal/review/ai/providers/effective"
# GMB-10D.3: the separate IMAGE chain (a different table upstream).
_EFFECTIVE_IMAGE_PROVIDERS_PATH = "/api/v1/internal/review/ai/image-providers/effective"


class ReviewServiceClient:
    def __init__(self, *, settings: Settings) -> None:
        self._base_url = settings.review_service_url.rstrip("/")
        self._credential = settings.admin_service_credential
        self._timeout = settings.review_service_call_timeout_seconds

    async def get_effective_providers(self) -> list[dict] | None:
        """Returns the raw effective TEXT-chain entries
        (`[{"provider": ..., "model": ..., "enabled": ..., "priority": ...}, ...]`),
        or `None` if the call failed for any reason. Never raises."""
        return await self._get_effective_chain(_EFFECTIVE_PROVIDERS_PATH, chain="text")

    async def get_effective_image_providers(self) -> list[dict] | None:
        """GMB-10D.3: the raw effective IMAGE-chain entries, same
        `{provider, model, enabled, priority}` shape and same contract as
        `get_effective_providers` (never raises; `None` on any failure —
        network error, non-200, malformed JSON, wrong shape). Entirely
        independent of the text chain: a failure here can never affect text
        generation, and vice versa."""
        return await self._get_effective_chain(_EFFECTIVE_IMAGE_PROVIDERS_PATH, chain="image")

    async def _get_effective_chain(self, path: str, *, chain: str) -> list[dict] | None:
        headers = {"Authorization": f"Bearer {self._credential}"}
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id

        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(path, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning(
                "review_service_client.unreachable",
                extra={"error_type": type(exc).__name__, "chain": chain},
            )
            return None

        if response.status_code != 200:
            logger.warning(
                "review_service_client.effective_providers_failed",
                extra={"status_code": response.status_code, "chain": chain},
            )
            return None

        try:
            payload = response.json()
            providers = payload["data"]["providers"]
        except (ValueError, KeyError, TypeError):
            logger.warning("review_service_client.malformed_response", extra={"chain": chain})
            return None

        if not isinstance(providers, list):
            logger.warning("review_service_client.malformed_response", extra={"chain": chain})
            return None

        return providers
