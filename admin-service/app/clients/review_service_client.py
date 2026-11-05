"""admin-service's client for review-service's
`/api/v1/internal/review/*` (GAP-1 — Review Collector Super Admin surface).
review-service had zero admin-service integration before this — same
`ADMIN_SERVICE_CREDENTIAL`-gated shape as every other internal client here.

Every route below is VERIFIED against review-service's actual source
(`app/api/v1/internal/{ai_providers,catalog,niche_questionnaire_drafts,
business_context,questionnaire_drafts}.py`) — nothing here calls a path
that doesn't exist. Two capabilities the frontend audit
(REVIEW_ADMIN_GAP_CONTRACT.md) asked about still have NO upstream route
and are deliberately NOT implemented:

  - business context GET (review-service only exposes PUT)
  - business list/lookup (no route exists anywhere, internal or public)

RC-8 closed the third one this same audit flagged: review-service now
exposes `GET /internal/review/catalog/niches[/{niche_id}]` (a niche's
services + its combined-questionnaire status), proxied below — the plain
per-service catalog GET this docstring used to describe as missing is
still genuinely absent (services only round-trip via the niche detail
response's `services[]`), but the who's-configured-what gap that actually
blocked this screen is now closed at the niche level, which is the level
combined-questionnaire configuration lives at anyway.

Inventing any of these here would mean either faking a response or silently
returning nothing meaningful — both prohibited by this phase's instructions.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings

_BASE = "/api/v1/internal/review"


_PURGE_TIMEOUT_SECONDS = 120.0  # Sendlo V1.1.3: cleanup calls (provider + object storage) outlive the default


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

    # ------------------------------------------------------ AI image providers
    async def get_ai_image_providers(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"{_BASE}/ai/image-providers", admin_user_id=admin_user_id, action_id=action_id
        )

    async def replace_ai_image_providers(
        self, *, admin_user_id: str, action_id: str, providers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT",
            f"{_BASE}/ai/image-providers",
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

    # RC-8: closes the "this screen always starts blank" gap.
    async def list_niches(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"{_BASE}/catalog/niches", admin_user_id=admin_user_id, action_id=action_id
        )

    async def get_niche(self, *, admin_user_id: str, action_id: str, niche_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"{_BASE}/catalog/niches/{niche_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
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

    # -------------------------------------------- RC-8: niche combined drafts
    # The combined-questionnaire sibling of the block above — same shape,
    # addressed by `niche_id` instead of `service_id`. Verified against
    # review-service's `app/api/v1/internal/niche_questionnaire_drafts.py`.
    async def generate_niche_questionnaire_draft(
        self,
        *,
        admin_user_id: str,
        action_id: str,
        niche_id: str,
        objective: str | None,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"{_BASE}/catalog/niches/{niche_id}/questionnaire-drafts",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"objective": objective, "context": context},
            timeout=self._generate_timeout,
        )

    async def list_niche_questionnaire_drafts(
        self, *, admin_user_id: str, action_id: str, niche_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"{_BASE}/catalog/niches/{niche_id}/questionnaire-drafts",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def get_niche_questionnaire_draft(
        self, *, admin_user_id: str, action_id: str, niche_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"{_BASE}/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def publish_niche_questionnaire_draft(
        self, *, admin_user_id: str, action_id: str, niche_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"{_BASE}/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/publish",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def discard_niche_questionnaire_draft(
        self, *, admin_user_id: str, action_id: str, niche_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"{_BASE}/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/discard",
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

    # Account-deletion saga steps under product decision D6 (2026-11-06):
    # nothing is deleted in review-service; access is removed and the
    # retained data is recorded.
    async def stop_review_collection(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        """Step `review-service`."""
        return await self._client.request(
            "POST", f"/api/v1/internal/users/{user_id}/review-collection/stop",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )

    async def record_review_data_retention(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        """Step `review-service:historical-retention`."""
        return await self._client.request(
            "POST", f"/api/v1/internal/users/{user_id}/review-data/retention",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )
