"""Questionnaire catalog management (the admin bulk-upsert path).

`upsert_catalog` upserts a niche + its services and, for any service that
carries a `question_set`, publishes a NEW immutable **global**
`QuestionSetVersion` (`generated_by=MANUAL`), archiving whatever was
published before. Publishing never mutates an in-progress session — those
are pinned to the version id they selected.

Content validation + persistence is shared with the AI draft path
(`app/services/catalog_content.py`). When an outbox repo is wired, a
`review.questionnaire_published` event is enqueued per published service.

Nothing here is reachable from the public surface or a creator JWT.
"""

import uuid
from dataclasses import dataclass

from app.models.enums import QuestionSetGeneratedBy, QuestionSetVersionStatus
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.services.catalog_content import persist_questions, validate_and_normalize_questions
from sendlo_shared.event_bus import ReviewQuestionnairePublishedEvent
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("review-service.catalog")


@dataclass
class PublishedServiceResult:
    service_id: uuid.UUID
    slug: str
    question_set_version_id: uuid.UUID | None
    version: int | None
    question_count: int


class CatalogService:
    def __init__(
        self,
        *,
        catalog_repo: CatalogRepository,
        outbox_repo: ReviewOutboxRepository | None = None,
    ) -> None:
        self._catalog = catalog_repo
        self._outbox = outbox_repo

    # ------------------------------------------------------------------
    # GAP-5: owner-facing catalog discovery (read-only)
    # ------------------------------------------------------------------
    async def list_catalog_for_console(self, *, include_inactive: bool = False) -> list[dict]:
        """Every niche (optionally including inactive ones) with its
        services, for the owner console's niche picker — replacing the
        need to already know a `niche_id`. Ids returned here are exactly
        `Niche.id` / `Service.id`, the same ids `BusinessUpdateRequest.
        niche_id` and `SetBusinessServicesRequest.enabled_service_ids`
        already accept (`BusinessService._validate_niche_id`,
        `BusinessServiceOfferingService.set_enabled`) — no translation
        layer needed."""
        niches = (
            await self._catalog.list_all_niches()
            if include_inactive
            else await self._catalog.list_active_niches()
        )
        out = []
        for niche in niches:
            services = await self._catalog.list_services_for_niche(
                niche.id, active_only=not include_inactive
            )
            out.append({"niche": niche, "services": services})
        return out

    # ------------------------------------------------------------------
    # RC-8: admin-facing catalog discovery (read-only)
    # ------------------------------------------------------------------
    # `PUT /internal/review/catalog` had no matching GET — the admin form
    # always started blank, with no way to see or edit an existing niche's
    # current services/combined-questionnaire state. These two reuse the
    # exact same repository calls `list_catalog_for_console` already makes
    # for the owner-facing route, plus the niche-level combined-set lookup
    # RC-8 added — no new persistence, no parallel catalog system.
    async def list_niches_for_admin(self, *, include_inactive: bool = True) -> list[dict]:
        niches = (
            await self._catalog.list_all_niches()
            if include_inactive
            else await self._catalog.list_active_niches()
        )
        out = []
        for niche in niches:
            services = await self._catalog.list_services_for_niche(
                niche.id, active_only=not include_inactive
            )
            combined = await self._catalog.get_niche_global_question_set(niche.id)
            combined_version = (
                await self._catalog.get_published_version(combined.id) if combined else None
            )
            out.append(
                {
                    "niche": niche,
                    "service_count": len(services),
                    "has_combined_questionnaire": combined_version is not None,
                }
            )
        return out

    async def get_niche_detail(self, niche_id: uuid.UUID, *, include_inactive: bool = True) -> dict | None:
        niche = await self._catalog.get_niche_by_id(niche_id)
        if niche is None:
            return None
        services = await self._catalog.list_services_for_niche(niche.id, active_only=not include_inactive)
        combined_qs = await self._catalog.get_niche_global_question_set(niche.id)
        combined_version = await self._catalog.get_published_version(combined_qs.id) if combined_qs else None
        combined_questions = (
            await self._catalog.list_questions_for_versions([combined_version.id])
            if combined_version
            else []
        )
        return {
            "niche": niche,
            "services": services,
            "combined_question_set_id": combined_qs.id if combined_qs else None,
            "combined_version": combined_version,
            "combined_questions": combined_questions,
        }

    async def upsert_catalog(self, *, niche: dict, services: list[dict]) -> dict:
        niche_slug = _require_slug(niche.get("slug"), "niche.slug")
        niche_row = await self._catalog.get_niche_by_slug(niche_slug)
        if niche_row is None:
            niche_row = await self._catalog.create_niche(
                slug=niche_slug, name=_require_str(niche.get("name"), "niche.name")
            )
        elif niche.get("name"):
            niche_row.name = niche["name"]

        results: list[PublishedServiceResult] = []
        for idx, svc in enumerate(services):
            slug = _require_slug(svc.get("slug"), "service.slug")
            existing = await self._catalog.get_service_by_slug(niche_id=niche_row.id, slug=slug)
            if existing is None:
                existing = await self._catalog.create_service(
                    niche_id=niche_row.id,
                    slug=slug,
                    name=_require_str(svc.get("name"), "service.name"),
                    description=svc.get("description"),
                    position=int(svc.get("position", idx)),
                )
            else:
                if svc.get("name"):
                    existing.name = svc["name"]
                if "description" in svc:
                    existing.description = svc["description"]
                if "position" in svc:
                    existing.position = int(svc["position"])

            qs_payload = svc.get("question_set")
            if qs_payload is None:
                results.append(PublishedServiceResult(existing.id, slug, None, None, 0))
                continue

            version_row, previous_id, q_count = await self._publish_global_version(
                service=existing, question_set=qs_payload
            )
            results.append(
                PublishedServiceResult(existing.id, slug, version_row.id, version_row.version, q_count)
            )
            await self._emit_published(
                business_id=None,
                service=existing,
                version_id=version_row.id,
                previous_version_id=previous_id,
                generated_by=QuestionSetGeneratedBy.MANUAL,
                question_count=q_count,
            )

        return {
            "niche": {"id": str(niche_row.id), "slug": niche_row.slug, "name": niche_row.name},
            "services": [
                {
                    "id": str(r.service_id),
                    "slug": r.slug,
                    "question_set_version_id": str(r.question_set_version_id)
                    if r.question_set_version_id
                    else None,
                    "version": r.version,
                    "question_count": r.question_count,
                }
                for r in results
            ],
        }

    async def _publish_global_version(self, *, service, question_set: dict):
        normalized = validate_and_normalize_questions(question_set.get("questions"))

        qs = await self._catalog.get_global_question_set(service.id)
        if qs is None:
            qs = await self._catalog.create_question_set(
                service_id=service.id,
                name=_require_str(question_set.get("name"), "question_set.name"),
                business_id=None,
            )
        elif question_set.get("name"):
            qs.name = question_set["name"]

        previous = await self._catalog.get_published_version(qs.id)
        await self._catalog.archive_published_versions(qs.id)
        version_number = await self._catalog.next_version_number(qs.id)
        version_row = await self._catalog.create_version(
            question_set_id=qs.id,
            version=version_number,
            status=QuestionSetVersionStatus.PUBLISHED,
        )
        version_row.published_at = utcnow()
        version_row.generated_by = QuestionSetGeneratedBy.MANUAL

        count = await persist_questions(
            self._catalog, question_set_version_id=version_row.id, questions=normalized
        )
        return version_row, (previous.id if previous else None), count

    async def _emit_published(
        self,
        *,
        business_id: uuid.UUID | None,
        service,
        version_id: uuid.UUID,
        previous_version_id: uuid.UUID | None,
        generated_by: QuestionSetGeneratedBy,
        question_count: int,
    ) -> None:
        if self._outbox is None:
            return
        await self._outbox.enqueue(
            ReviewQuestionnairePublishedEvent(
                business_id=str(business_id) if business_id else None,
                service_id=str(service.id),
                service_slug=service.slug,
                question_set_version_id=str(version_id),
                previous_version_id=str(previous_version_id) if previous_version_id else None,
                generated_by=generated_by.value,
                question_count=question_count,
            )
        )


def _require_str(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationException(f"{field} is required")
    return value.strip()


def _require_slug(value, field: str) -> str:
    v = _require_str(value, field)
    if len(v) > 120 or any(c.isspace() for c in v):
        raise ValidationException(f"{field} must be a slug (<=120 chars, no whitespace)")
    return v
