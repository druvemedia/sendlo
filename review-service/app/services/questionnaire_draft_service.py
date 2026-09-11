"""RC-2 AI: generate / review / publish / discard AI-drafted questionnaires.

Config-time only — never reached from the public customer flow. The AI
produces a **DRAFT** `question_set_version`; a human publishes it, which
archives the prior PUBLISHED version. Existing published versions are never
mutated, and an in-progress session keeps the version it pinned.

Two scopes:
  - **owner** (creator JWT): drafts a *per-business* question set for
    `(business, service)`. Publishing creates a business-scoped PUBLISHED
    version — it can never touch the global template.
  - **admin** (ADMIN_SERVICE_CREDENTIAL): drafts the *global* question set
    for a service, from a supplied niche-level context.

Every generator output goes through `catalog_content.validate_and_normalize_questions`
— the same rules manual catalog data faces — before anything is persisted.
"""

import asyncio
import hashlib
import json
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import QuestionSetGeneratedBy, QuestionSetVersionStatus
from app.models.question_set import QuestionSet, QuestionSetVersion
from app.models.service import Service
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.questionnaire_generation_attempt_repository import (
    QuestionnaireGenerationAttemptRepository,
)
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.services.ai.errors import AIErrorKind, ProviderError
from app.services.ai.questionnaire_input import QuestionnaireGenerationInput
from app.services.ai.questionnaire_port import QuestionnaireGenerator
from app.services.catalog_content import persist_questions, validate_and_normalize_questions
from sendlo_shared.event_bus import ReviewQuestionnairePublishedEvent
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    ValidationException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("review-service.questionnaire_draft")

_NOT_AVAILABLE = "This service is not available for questionnaire generation"


@dataclass
class _Scope:
    service: Service
    business_id: uuid.UUID | None  # None = the global catalog template
    actor_user_id: uuid.UUID | None
    actor_admin_id: str | None
    business_name: str
    business_description: str | None
    niche_name: str | None


class QuestionnaireDraftService:
    def __init__(
        self,
        *,
        settings: Settings,
        session: AsyncSession,
        business_repo: BusinessRepository,
        catalog_repo: CatalogRepository,
        context_repo: BusinessContextRepository,
        outbox_repo: ReviewOutboxRepository,
        attempt_repo: QuestionnaireGenerationAttemptRepository,
        generator: QuestionnaireGenerator,
    ) -> None:
        self._settings = settings
        # AI-1: needed so a FAILED generation-attempt row survives the 502's
        # rollback — same `commit()`-after-persist pattern RC-4's `_fail`
        # uses for `generated_reviews`.
        self._db = session
        self._businesses = business_repo
        self._catalog = catalog_repo
        self._contexts = context_repo
        self._outbox = outbox_repo
        self._attempts = attempt_repo
        self._generator = generator

    # ------------------------------------------------------------------
    # Scope resolution
    # ------------------------------------------------------------------
    async def _owner_scope(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, service_id: uuid.UUID
    ) -> _Scope:
        business = await self._businesses.get_owned(user_id=user_id, business_id=business_id)
        if business is None:
            raise NotFoundException("Business not found")
        if business.niche_id is None:
            raise ConflictException("Set the business niche before generating a questionnaire")
        service = await self._catalog.get_service_by_id(service_id)
        if service is None or not service.is_active or service.niche_id != business.niche_id:
            raise NotFoundException(_NOT_AVAILABLE)
        niche = await self._catalog.get_niche_by_id(business.niche_id)
        return _Scope(
            service=service,
            business_id=business_id,
            actor_user_id=user_id,
            actor_admin_id=None,
            business_name=business.name,
            business_description=business.description,
            niche_name=niche.name if niche else None,
        )

    async def _admin_scope(self, *, admin_id: str, service_id: uuid.UUID) -> _Scope:
        service = await self._catalog.get_service_by_id(service_id)
        if service is None or not service.is_active:
            raise NotFoundException(_NOT_AVAILABLE)
        niche = await self._catalog.get_niche_by_id(service.niche_id)
        return _Scope(
            service=service,
            business_id=None,
            actor_user_id=None,
            actor_admin_id=admin_id,
            business_name=(niche.name if niche else service.name),
            business_description=None,
            niche_name=niche.name if niche else None,
        )

    async def _question_set(self, scope: _Scope, *, create: bool) -> QuestionSet | None:
        if scope.business_id is not None:
            qs = await self._catalog.get_business_question_set(
                service_id=scope.service.id, business_id=scope.business_id
            )
        else:
            qs = await self._catalog.get_global_question_set(scope.service.id)
        if qs is None and create:
            qs = await self._catalog.create_question_set(
                service_id=scope.service.id,
                name=f"{scope.service.name} questionnaire",
                business_id=scope.business_id,
            )
        return qs

    def _scoped_qs_or_404(self, qs: QuestionSet | None, scope: _Scope) -> QuestionSet:
        if (
            qs is None
            or qs.service_id != scope.service.id
            or qs.business_id != scope.business_id
        ):
            # An owner asking about the global set, or another business's
            # set, lands here — a uniform 404.
            raise NotFoundException("Questionnaire draft not found")
        return qs

    # ------------------------------------------------------------------
    # Generate
    # ------------------------------------------------------------------
    async def generate_owner_draft(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        service_id: uuid.UUID,
        objective: str | None,
    ) -> QuestionSetVersion:
        scope = await self._owner_scope(
            user_id=user_id, business_id=business_id, service_id=service_id
        )
        context = await self._contexts.get_effective_context(business_id)
        return await self._generate(scope, context=context, objective=objective)

    async def generate_admin_draft(
        self, *, admin_id: str, service_id: uuid.UUID, context: dict, objective: str | None
    ) -> QuestionSetVersion:
        scope = await self._admin_scope(admin_id=admin_id, service_id=service_id)
        return await self._generate(scope, context=context or {}, objective=objective)

    async def _generate(
        self, scope: _Scope, *, context: dict, objective: str | None
    ) -> QuestionSetVersion:
        cap = self._settings.questionnaire_ai_context_max_chars

        def _cap(value):
            return value[:cap] if isinstance(value, str) else value

        inp = QuestionnaireGenerationInput(
            service_name=scope.service.name,
            service_slug=scope.service.slug,
            business_name=scope.business_name,
            niche=scope.niche_name,
            business_description=_cap(scope.business_description or context.get("description")),
            areas_served=list(context.get("areas_served") or []),
            brand_tone=context.get("brand_tone"),
            preferred_terminology=dict(context.get("preferred_terminology") or {}),
            emphasize=list(context.get("emphasize") or []),
            avoid=list(context.get("avoid") or []),
            review_writing_preferences=_cap(context.get("review_writing_preferences")),
            additional_instructions=_cap(context.get("additional_instructions")),
            objective=_cap(objective),
            max_questions=self._settings.questionnaire_ai_max_questions,
        )

        input_hash = _hash_input(inp)

        async def _record_failure(
            *, error_kind: str, provider: str | None, model: str | None, attempts: int
        ) -> None:
            await self._attempts.record(
                business_id=scope.business_id,
                service_id=scope.service.id,
                status="FAILED",
                provider=provider,
                model=model,
                error_kind=error_kind,
                provider_attempts=attempts,
                input_hash=input_hash,
                actor_user_id=scope.actor_user_id,
                actor_admin_id=scope.actor_admin_id,
            )
            # Commit the FAILED row now so it survives the 502's rollback;
            # the request has written nothing else at this point.
            await self._db.commit()
            logger.warning(
                "questionnaire_generation.failed",
                extra={
                    "service_id": str(scope.service.id),
                    "business_id": str(scope.business_id) if scope.business_id else None,
                    "error_kind": error_kind,
                    "provider": provider,
                },
            )

        # --- call the generator (nothing persisted yet) ---
        try:
            result = await asyncio.wait_for(
                self._generator.generate(inp),
                timeout=self._settings.questionnaire_ai_chain_timeout_seconds + 5.0,
            )
        except ProviderError as exc:
            await _record_failure(
                error_kind=exc.kind.value, provider=exc.provider, model=exc.model, attempts=0
            )
            if exc.kind is AIErrorKind.NO_PROVIDER:
                raise ExternalServiceException("Questionnaire generation is not available") from exc
            raise ExternalServiceException("Questionnaire generation failed") from exc
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041
            await _record_failure(error_kind="TIMEOUT", provider=None, model=None, attempts=0)
            raise ExternalServiceException("Questionnaire generation timed out") from exc
        except Exception as exc:  # noqa: BLE001 - any other failure → recorded 502
            await _record_failure(
                error_kind="UNKNOWN", provider=None, model=None, attempts=0
            )
            raise ExternalServiceException("Questionnaire generation failed") from exc

        raw = [
            {
                "kind": q.kind,
                "prompt": q.prompt,
                "required": q.required,
                "max_length": q.max_length,
                "options": [
                    {"value": o.value, "label": o.label, "position": i}
                    for i, o in enumerate(q.options)
                ],
            }
            for q in result.questions
        ]
        # Same domain validation as manual catalog data. For the real-provider
        # path the router already ran this exact check (and applied the one
        # allowed fallback); this call re-derives the normalised list to
        # persist and is guaranteed to pass. For the template path it is the
        # real gate.
        try:
            normalized = validate_and_normalize_questions(
                raw, max_questions=self._settings.questionnaire_ai_max_questions
            )
        except ValidationException as exc:
            await _record_failure(
                error_kind=AIErrorKind.VALIDATION_ERROR.value,
                provider=result.provider, model=result.model, attempts=0,
            )
            raise ExternalServiceException("Questionnaire generation returned unusable output") from exc

        qs = await self._question_set(scope, create=True)
        # The version currently live for this scope (business override or,
        # failing that, the global template) — what this draft would
        # replace once published.
        source = await self._catalog.get_published_version_for_service(
            scope.service.id, business_id=scope.business_id
        )
        version_number = await self._catalog.next_version_number(qs.id)
        version = await self._catalog.create_version(
            question_set_id=qs.id,
            version=version_number,
            status=QuestionSetVersionStatus.DRAFT,
        )
        version.generated_by = QuestionSetGeneratedBy.AI
        version.generation_provider = result.provider
        version.generation_model = result.model
        version.generation_input_hash = input_hash
        version.generation_input_snapshot = asdict(inp)
        version.generation_prompt_tokens = result.prompt_tokens
        version.generation_completion_tokens = result.completion_tokens
        version.generated_by_user_id = scope.actor_user_id
        version.generated_by_admin_id = scope.actor_admin_id
        version.source_version_id = source.id if source else None
        version.generated_at = utcnow()

        await persist_questions(
            self._catalog, question_set_version_id=version.id, questions=normalized
        )
        await self._attempts.record(
            business_id=scope.business_id,
            service_id=scope.service.id,
            status="SUCCEEDED",
            question_set_version_id=version.id,
            provider=result.provider,
            model=result.model,
            provider_attempts=1,
            input_hash=input_hash,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            actor_user_id=scope.actor_user_id,
            actor_admin_id=scope.actor_admin_id,
        )
        logger.info(
            "questionnaire_draft.generated",
            extra={
                "service_id": str(scope.service.id),
                "business_id": str(scope.business_id) if scope.business_id else None,
                "version_id": str(version.id),
                "provider": result.provider,
                "question_count": len(normalized),
            },
        )
        return version

    # ------------------------------------------------------------------
    # List / get
    # ------------------------------------------------------------------
    async def list_owner_drafts(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, service_id: uuid.UUID
    ) -> list[QuestionSetVersion]:
        scope = await self._owner_scope(
            user_id=user_id, business_id=business_id, service_id=service_id
        )
        return await self._list_drafts(scope)

    async def list_admin_drafts(
        self, *, admin_id: str, service_id: uuid.UUID
    ) -> list[QuestionSetVersion]:
        scope = await self._admin_scope(admin_id=admin_id, service_id=service_id)
        return await self._list_drafts(scope)

    async def _list_drafts(self, scope: _Scope) -> list[QuestionSetVersion]:
        qs = await self._question_set(scope, create=False)
        if qs is None:
            return []
        return await self._catalog.list_versions_by_status(
            qs.id, status=QuestionSetVersionStatus.DRAFT
        )

    async def get_owner_draft(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        service_id: uuid.UUID,
        version_id: uuid.UUID,
    ) -> tuple[QuestionSetVersion, list]:
        scope = await self._owner_scope(
            user_id=user_id, business_id=business_id, service_id=service_id
        )
        return await self._get(scope, version_id)

    async def get_admin_draft(
        self, *, admin_id: str, service_id: uuid.UUID, version_id: uuid.UUID
    ) -> tuple[QuestionSetVersion, list]:
        scope = await self._admin_scope(admin_id=admin_id, service_id=service_id)
        return await self._get(scope, version_id)

    async def _get(self, scope: _Scope, version_id: uuid.UUID) -> tuple[QuestionSetVersion, list]:
        version = await self._catalog.get_version_by_id(version_id)
        if version is None:
            raise NotFoundException("Questionnaire draft not found")
        qs = await self._catalog.get_question_set_by_id(version.question_set_id)
        self._scoped_qs_or_404(qs, scope)
        questions = await self._catalog.list_questions_for_versions([version.id])
        return version, questions

    # ------------------------------------------------------------------
    # GAP-4: published (live) questionnaire preview
    # ------------------------------------------------------------------
    async def get_owner_published(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, service_id: uuid.UUID
    ) -> tuple[QuestionSetVersion, list, bool] | None:
        """The version a NEW customer session would be pinned to right now
        for this (business, service) — i.e. exactly
        `CatalogRepository.get_published_version_for_service`, the same
        call `QuestionnaireService.select_services` makes on the public
        collector path. Returns `None` if no PUBLISHED version exists yet
        (draft-only, or nothing generated/published at all) — never a
        DRAFT or ARCHIVED row; `get_published_version_for_service` filters
        on `status == PUBLISHED` at the SQL level, so there is no such
        thing as this method accidentally returning either.

        The third element of the tuple, `is_business_override`, reports
        whether the returned version comes from this business's own
        override `QuestionSet` or the global catalog template it falls
        back to — derived from the version's actual parent `QuestionSet`,
        not merely echoed from the request, since a business without its
        own override still resolves to (and should honestly report) the
        global template.
        """
        scope = await self._owner_scope(
            user_id=user_id, business_id=business_id, service_id=service_id
        )
        version = await self._catalog.get_published_version_for_service(
            scope.service.id, business_id=scope.business_id
        )
        if version is None:
            return None
        qs = await self._catalog.get_question_set_by_id(version.question_set_id)
        questions = await self._catalog.list_questions_for_versions([version.id])
        return version, questions, (qs is not None and qs.business_id is not None)

    # ------------------------------------------------------------------
    # Publish / discard
    # ------------------------------------------------------------------
    async def publish_owner_draft(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        service_id: uuid.UUID,
        version_id: uuid.UUID,
    ) -> dict:
        scope = await self._owner_scope(
            user_id=user_id, business_id=business_id, service_id=service_id
        )
        return await self._publish(scope, version_id)

    async def publish_admin_draft(
        self, *, admin_id: str, service_id: uuid.UUID, version_id: uuid.UUID
    ) -> dict:
        scope = await self._admin_scope(admin_id=admin_id, service_id=service_id)
        return await self._publish(scope, version_id)

    async def _publish(self, scope: _Scope, version_id: uuid.UUID) -> dict:
        version = await self._catalog.get_version_by_id(version_id)
        if version is None:
            raise NotFoundException("Questionnaire draft not found")
        qs = self._scoped_qs_or_404(
            await self._catalog.get_question_set_by_id(version.question_set_id), scope
        )
        if version.status is not QuestionSetVersionStatus.DRAFT:
            raise ConflictException("Only a draft version can be published")

        questions = await self._catalog.list_questions_for_versions([version.id])
        if not questions:
            raise ValidationException("This draft has no questions")

        previous = await self._catalog.get_published_version(qs.id)
        await self._catalog.archive_published_versions(qs.id)
        version.status = QuestionSetVersionStatus.PUBLISHED
        version.published_at = utcnow()

        await self._outbox.enqueue(
            ReviewQuestionnairePublishedEvent(
                business_id=str(scope.business_id) if scope.business_id else None,
                service_id=str(scope.service.id),
                service_slug=scope.service.slug,
                question_set_version_id=str(version.id),
                previous_version_id=str(previous.id) if previous else None,
                generated_by=version.generated_by.value,
                question_count=len(questions),
            )
        )
        return {
            "question_set_version_id": str(version.id),
            "version": version.version,
            "status": version.status.value,
            "published_at": version.published_at,
            "previous_version_id": str(previous.id) if previous else None,
        }

    async def discard_owner_draft(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        service_id: uuid.UUID,
        version_id: uuid.UUID,
    ) -> dict:
        scope = await self._owner_scope(
            user_id=user_id, business_id=business_id, service_id=service_id
        )
        return await self._discard(scope, version_id)

    async def discard_admin_draft(
        self, *, admin_id: str, service_id: uuid.UUID, version_id: uuid.UUID
    ) -> dict:
        scope = await self._admin_scope(admin_id=admin_id, service_id=service_id)
        return await self._discard(scope, version_id)

    async def _discard(self, scope: _Scope, version_id: uuid.UUID) -> dict:
        version = await self._catalog.get_version_by_id(version_id)
        if version is None:
            raise NotFoundException("Questionnaire draft not found")
        self._scoped_qs_or_404(
            await self._catalog.get_question_set_by_id(version.question_set_id), scope
        )
        if version.status is not QuestionSetVersionStatus.DRAFT:
            raise ConflictException("Only a draft version can be discarded")
        version.status = QuestionSetVersionStatus.ARCHIVED
        return {"question_set_version_id": str(version.id), "status": version.status.value}


def _hash_input(inp: QuestionnaireGenerationInput) -> str:
    canonical = json.dumps(asdict(inp), sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
