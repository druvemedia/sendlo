"""admin-service's client for review-service's
`/api/v1/internal/review/*` (GAP-1 — Review Collector Super Admin surface).
review-service had zero admin-service integration before this — same
`ADMIN_SERVICE_CREDENTIAL`-gated shape as every other internal client here.

Every route below is VERIFIED against review-service's actual source
(`app/api/v1/internal/{ai_providers,catalog,business_context,
questionnaire_drafts}.py`) — nothing here calls a path that doesn't exist.
Two capabilities the frontend audit (REVIEW_ADMIN_GAP_CONTRACT.md) asked
about have NO upstream route at all and are deliberately NOT implemented:

  - catalog GET (review-service only exposes PUT)
  - business context GET (review-service only exposes PUT)
  - business list/lookup (no route exists anywhere, internal or public)

Inventing any of these here would mean either faking a response or silently
returning nothing meaningful — both prohibited by this phase's instructions.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings

_BASE = "/api/v1/internal/review"


class ReviewServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.review_service_url, settings=settings)
        self._generate_timeout = settings.review_questionnaire_generate_timeout_seconds

    # ------------------------------------------------------------ AI providers
    async def get_ai_providers(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"{_BASE}/ai/providers", admin_user_id=admin_user_id, action_id=action_id
        )

    async def replace_ai_providers(
        self, *, admin_user_id: str, action_id: str, providers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT",
            f"{_BASE}/ai/providers",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"providers": providers},
        )

    # ------------------------------------------------------------------ Catalog
    async def upsert_catalog(
        self, *, admin_user_id: str, action_id: str, niche: dict[str, Any], services: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT",
            f"{_BASE}/catalog",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"niche": niche, "services": services},
        )

    # ------------------------------------------------------ Questionnaire drafts
    async def generate_questionnaire_draft(
        self,
        *,
        admin_user_id: str,
        action_id: str,
        service_id: str,
        objective: str | None,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"{_BASE}/catalog/services/{service_id}/questionnaire-drafts",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"objective": objective, "context": context},
            timeout=self._generate_timeout,
        )

    async def list_questionnaire_drafts(
        self, *, admin_user_id: str, action_id: str, service_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"{_BASE}/catalog/services/{service_id}/questionnaire-drafts",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def get_questionnaire_draft(
        self, *, admin_user_id: str, action_id: str, service_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"{_BASE}/catalog/services/{service_id}/questionnaire-drafts/{version_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def publish_questionnaire_draft(
        self, *, admin_user_id: str, action_id: str, service_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"{_BASE}/catalog/services/{service_id}/questionnaire-drafts/{version_id}/publish",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def discard_questionnaire_draft(
        self, *, admin_user_id: str, action_id: str, service_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"{_BASE}/catalog/services/{service_id}/questionnaire-drafts/{version_id}/discard",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    # ------------------------------------------------------------- Business context
    async def set_business_context(
        self, *, admin_user_id: str, action_id: str, business_id: str, content: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT",
            f"{_BASE}/businesses/{business_id}/context",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json=content,
        )
