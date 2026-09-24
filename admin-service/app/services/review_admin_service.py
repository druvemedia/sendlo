"""Wraps `ReviewServiceClient` with admin-service's OWN audit record —
same pattern as `FeatureCatalogAdminService`/`PlanAdminService`. Read-only
calls (list/get) skip the audit table entirely; every mutation records
both a success and a failure outcome (failure entries matter most — they're
the only durable trace of a rejected admin action once the response itself
is gone).

Business-context payloads can carry a business's actual brand voice /
instructions text, so unlike the other admin services here (which log the
full request/response payload), `context.updated` logs only which FIELD
KEYS changed, never the values — the acting admin and business are already
identified by `admin_user_id`/`target_id`, and the field-key list is enough
to reconstruct "what was touched" from an audit trail without persisting a
second, unreviewed copy of business-sensitive review content.
"""

import uuid

from app.clients.review_service_client import ReviewServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import AppException


class ReviewAdminService:
    def __init__(self, *, client: ReviewServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

    async def _audit(
        self, *, admin_id: uuid.UUID, action: str, target_id: str | None, payload: dict
    ) -> None:
        await self._audit_log_repo.record(
            admin_user_id=admin_id, action=action, target_type="review", target_id=target_id, payload=payload
        )

    # ------------------------------------------------------------ AI providers
    async def get_ai_providers(self, *, admin_id: uuid.UUID) -> dict:
        # Read-only — no audit entry.
        return await self._client.get_ai_providers(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    async def replace_ai_providers(self, *, admin_id: uuid.UUID, providers: list[dict]) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.replace_ai_providers(
                admin_user_id=str(admin_id), action_id=action_id, providers=providers
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.ai_providers.replaced",
                target_id=None,
                payload={"action_id": action_id, "requested": providers, "success": False, "error": exc.message},
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.ai_providers.replaced",
            target_id=None,
            payload={
                "action_id": action_id,
                "requested": providers,
                "after": result.get("data"),
                "success": True,
            },
        )
        return result

    # ------------------------------------------------------ AI image providers
    async def get_ai_image_providers(self, *, admin_id: uuid.UUID) -> dict:
        # Read-only — no audit entry.
        return await self._client.get_ai_image_providers(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4())
        )

    async def replace_ai_image_providers(self, *, admin_id: uuid.UUID, providers: list[dict]) -> dict:
        """Audited like the text chain. The audit payload holds only
        provider/model/enabled/priority (requested and resulting) — the request
        schema forbids any credential field, so none can reach it."""
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.replace_ai_image_providers(
                admin_user_id=str(admin_id), action_id=action_id, providers=providers
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.ai_image_providers.replaced",
                target_id=None,
                payload={"action_id": action_id, "requested": providers, "success": False, "error": exc.message},
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.ai_image_providers.replaced",
            target_id=None,
            payload={
                "action_id": action_id,
                "requested": providers,
                "after": (result.get("data") or {}).get("providers"),
                "success": True,
            },
        )
        return result

    # ------------------------------------------------------------------ Catalog
    async def upsert_catalog(self, *, admin_id: uuid.UUID, niche: dict, services: list[dict]) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.upsert_catalog(
                admin_user_id=str(admin_id), action_id=action_id, niche=niche, services=services
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.catalog.upserted",
                target_id=niche.get("slug"),
                payload={
                    "action_id": action_id, "niche": niche, "service_count": len(services),
                    "success": False, "error": exc.message,
                },
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.catalog.upserted",
            target_id=niche.get("slug"),
            payload={
                "action_id": action_id, "niche": niche, "service_count": len(services),
                "after": result.get("data"), "success": True,
            },
        )
        return result

    # RC-8: read-only — no audit entry, same as the other list/get calls below.
    async def list_niches(self, *, admin_id: uuid.UUID) -> dict:
        return await self._client.list_niches(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    async def get_niche(self, *, admin_id: uuid.UUID, niche_id: str) -> dict:
        return await self._client.get_niche(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), niche_id=niche_id
        )

    # ------------------------------------------------------ Questionnaire drafts
    async def list_questionnaire_drafts(self, *, admin_id: uuid.UUID, service_id: str) -> dict:
        # Read-only — no audit entry.
        return await self._client.list_questionnaire_drafts(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), service_id=service_id
        )

    async def get_questionnaire_draft(self, *, admin_id: uuid.UUID, service_id: str, version_id: str) -> dict:
        # Read-only — no audit entry.
        return await self._client.get_questionnaire_draft(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), service_id=service_id, version_id=version_id
        )

    async def generate_questionnaire_draft(
        self, *, admin_id: uuid.UUID, service_id: str, objective: str | None, context: dict
    ) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.generate_questionnaire_draft(
                admin_user_id=str(admin_id), action_id=action_id, service_id=service_id,
                objective=objective, context=context,
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.questionnaire.generated",
                target_id=service_id,
                payload={
                    "action_id": action_id, "service_id": service_id, "objective": objective,
                    "success": False, "error": exc.message,
                },
            )
            raise
        data = result.get("data") or {}
        await self._audit(
            admin_id=admin_id,
            action="review.questionnaire.generated",
            target_id=service_id,
            payload={
                "action_id": action_id, "service_id": service_id, "objective": objective,
                "version_id": data.get("id"), "question_count": data.get("question_count"),
                "success": True,
            },
        )
        return result

    async def publish_questionnaire_draft(self, *, admin_id: uuid.UUID, service_id: str, version_id: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.publish_questionnaire_draft(
                admin_user_id=str(admin_id), action_id=action_id, service_id=service_id, version_id=version_id
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.questionnaire.published",
                target_id=version_id,
                payload={"action_id": action_id, "service_id": service_id, "success": False, "error": exc.message},
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.questionnaire.published",
            target_id=version_id,
            payload={
                "action_id": action_id, "service_id": service_id, "after": result.get("data"), "success": True,
            },
        )
        return result

    async def discard_questionnaire_draft(self, *, admin_id: uuid.UUID, service_id: str, version_id: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.discard_questionnaire_draft(
                admin_user_id=str(admin_id), action_id=action_id, service_id=service_id, version_id=version_id
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.questionnaire.discarded",
                target_id=version_id,
                payload={"action_id": action_id, "service_id": service_id, "success": False, "error": exc.message},
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.questionnaire.discarded",
            target_id=version_id,
            payload={
                "action_id": action_id, "service_id": service_id, "after": result.get("data"), "success": True,
            },
        )
        return result

    # -------------------------------------------- RC-8: niche combined drafts
    async def list_niche_questionnaire_drafts(self, *, admin_id: uuid.UUID, niche_id: str) -> dict:
        # Read-only — no audit entry.
        return await self._client.list_niche_questionnaire_drafts(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), niche_id=niche_id
        )

    async def get_niche_questionnaire_draft(self, *, admin_id: uuid.UUID, niche_id: str, version_id: str) -> dict:
        # Read-only — no audit entry.
        return await self._client.get_niche_questionnaire_draft(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), niche_id=niche_id, version_id=version_id
        )

    async def generate_niche_questionnaire_draft(
        self, *, admin_id: uuid.UUID, niche_id: str, objective: str | None, context: dict
    ) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.generate_niche_questionnaire_draft(
                admin_user_id=str(admin_id), action_id=action_id, niche_id=niche_id,
                objective=objective, context=context,
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.niche_questionnaire.generated",
                target_id=niche_id,
                payload={
                    "action_id": action_id, "niche_id": niche_id, "objective": objective,
                    "success": False, "error": exc.message,
                },
            )
            raise
        data = result.get("data") or {}
        await self._audit(
            admin_id=admin_id,
            action="review.niche_questionnaire.generated",
            target_id=niche_id,
            payload={
                "action_id": action_id, "niche_id": niche_id, "objective": objective,
                "version_id": data.get("id"), "question_count": data.get("question_count"),
                "success": True,
            },
        )
        return result

    async def publish_niche_questionnaire_draft(self, *, admin_id: uuid.UUID, niche_id: str, version_id: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.publish_niche_questionnaire_draft(
                admin_user_id=str(admin_id), action_id=action_id, niche_id=niche_id, version_id=version_id
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.niche_questionnaire.published",
                target_id=version_id,
                payload={"action_id": action_id, "niche_id": niche_id, "success": False, "error": exc.message},
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.niche_questionnaire.published",
            target_id=version_id,
            payload={
                "action_id": action_id, "niche_id": niche_id, "after": result.get("data"), "success": True,
            },
        )
        return result

    async def discard_niche_questionnaire_draft(self, *, admin_id: uuid.UUID, niche_id: str, version_id: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.discard_niche_questionnaire_draft(
                admin_user_id=str(admin_id), action_id=action_id, niche_id=niche_id, version_id=version_id
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.niche_questionnaire.discarded",
                target_id=version_id,
                payload={"action_id": action_id, "niche_id": niche_id, "success": False, "error": exc.message},
            )
            raise
        await self._audit(
            admin_id=admin_id,
            action="review.niche_questionnaire.discarded",
            target_id=version_id,
            payload={
                "action_id": action_id, "niche_id": niche_id, "after": result.get("data"), "success": True,
            },
        )
        return result

    # ------------------------------------------------------------- Business context
    async def set_business_context(self, *, admin_id: uuid.UUID, business_id: str, content: dict) -> dict:
        action_id = str(uuid.uuid4())
        changed_fields = sorted(content.keys())
        try:
            result = await self._client.set_business_context(
                admin_user_id=str(admin_id), action_id=action_id, business_id=business_id, content=content
            )
        except AppException as exc:
            await self._audit(
                admin_id=admin_id,
                action="review.business_context.updated",
                target_id=business_id,
                payload={
                    "action_id": action_id, "business_id": business_id, "changed_fields": changed_fields,
                    "success": False, "error": exc.message,
                },
            )
            raise
        data = result.get("data") or {}
        await self._audit(
            admin_id=admin_id,
            action="review.business_context.updated",
            target_id=business_id,
            payload={
                "action_id": action_id, "business_id": business_id, "changed_fields": changed_fields,
                "new_version": data.get("version"), "success": True,
            },
        )
        return result
