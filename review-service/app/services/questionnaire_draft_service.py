"""RC-2/RC-8 AI: generate / review / publish / discard AI-drafted
questionnaires.

Config-time only — never reached from the public customer flow. The AI
produces a **DRAFT** `question_set_version`; a human publishes it, which
archives the prior PUBLISHED version. Existing published versions are never
mutated, and an in-progress session keeps the version it pinned.

Two addressing scopes, orthogonal to who's asking:
  - **service** (RC-2, legacy): drafts the questionnaire for one `Service`.
    Owner and admin variants both exist; this is unchanged by RC-9.
  - **niche** (RC-8/RC-9): drafts the single **combined** questionnaire for
    an entire `Niche` — the one a customer answers regardless of how many
    services they selected under it. RC-9 locked the shape: exactly 4
    questions with fixed SEMANTIC roles — Q1 = main service/product/
    treatment/experience, Q2 = staff/team/service delivery, Q3 = overall
    experience, Q4 always the fixed "Anything you'd like to add?" (never
    generated — appended by this module, see `_COMBINED_Q4_PROMPT`). The
    role guarantee for Q1-Q3 is enforced by passing
    `QuestionnaireGenerationInput.combined=True` for this scope — the
    deterministic `TemplateQuestionnaireGenerator` branches on that flag
    to produce role-correct questions (see its own docstring) rather than
    depending on an LLM to infer the right structure; wording still varies
    per niche purely through the niche's own name, never a niche-name
    branch. `_generate` rejects a niche draft that doesn't come out to
    exactly 4 after Q4 is appended, and `_publish` re-checks it defensively
    so a hand-crafted or legacy row can never go live malformed.
    `QuestionnaireService` no longer truncates at read-time (RC-8 did,
    capping at 1) — the published artifact is now guaranteed correct by
    construction, so runtime just serves it as-is.

  RC-9 product decision: **niche-scoped generation is admin-only.** There
  is no owner/business-override variant of the niche draft anymore (RC-8
  briefly added one; removed here — see git history for
  `_owner_niche_scope`/`generate_owner_niche_draft`/etc. if it's ever
  needed again). A business's questionnaire is simply
  `business.niche_id` → that niche's one PUBLISHED combined version — no
  per-business override competes with it. The legacy **service**-scoped
  owner override (RC-2, one real Business Console feature) is untouched.

Two callers for the service scope, still orthogonal:
  - **owner** (creator JWT): drafts a *per-business* question set for
    `(business, service)`. Publishing creates a business-scoped PUBLISHED
    version — it can never touch the global template.
  - **admin** (ADMIN_SERVICE_CREDENTIAL): drafts the *global* question set
    for a service, or (niche scope) the niche's one combined set, from a
    supplied context.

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
from app.models.enums import QuestionKind, QuestionSetGeneratedBy, QuestionSetVersionStatus
from app.models.niche import Niche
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
from sendlo_shared.event_bus import (
    ReviewNicheQuestionnairePublishedEvent,
    ReviewQuestionnairePublishedEvent,
)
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
_NICHE_NOT_AVAILABLE = "This niche is not available for questionnaire generation"

# RC-9 locked product decision: a niche's combined questionnaire is always
# exactly 4 questions — Q1-Q3 come from the generator (niche-appropriate,
# adaptable), Q4 is this fixed string, appended here rather than ever asked
# of the generator (a real LLM provider could easily drift on wording; the
# product spec requires an exact match). The generator is asked for exactly
# 3, then this is appended, then the combined 4 are validated together
# (see `_generate`) — never a truncation of something larger.
_COMBINED_Q1_TO_Q3_COUNT = 3
_COMBINED_TOTAL_QUESTIONS = 4
_COMBINED_Q4_PROMPT = "Anything you'd like to add?"


@dataclass
class _Scope:
    # Exactly one of service/niche is set — mirrors `QuestionSet`'s own
    # `ck_review_qs_exactly_one_scope` constraint.
    service: Service | None
    niche: Niche | None
    business_id: uuid.UUID | None  # None = the global catalog template
    actor_user_id: uuid.UUID | None
    actor_admin_id: str | None
    business_name: str
    business_description: str | None
    niche_name: str | None

    @property
    def is_niche_scope(self) -> bool:
        return self.niche is not None

    @property
    def label_name(self) -> str:
        """What `QuestionnaireGenerationInput.service_name` is fed for a
        niche scope — there is no single service, so the niche's own name
        stands in; purely descriptive context for the generator, never a
        join key."""
        return self.service.name if self.service is not None else self.niche.name

    @property
    def label_slug(self) -> str:
        return self.service.slug if self.service is not None else self.niche.slug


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
    # Scope resolution — service (RC-2, legacy)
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
            niche=None,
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
            niche=None,
            business_id=None,
            actor_user_id=None,
            actor_admin_id=admin_id,
            business_name=(niche.name if niche else service.name),
            business_description=None,
            niche_name=niche.name if niche else None,
        )

    # ------------------------------------------------------------------
    # Scope resolution — niche combined questionnaire (RC-8/RC-9, admin-only)
    # ------------------------------------------------------------------
    async def _admin_niche_scope(self, *, admin_id: str, niche_id: uuid.UUID) -> _Scope:
        niche = await self._catalog.get_niche_by_id(niche_id)
        if niche is None or not niche.is_active:
            raise NotFoundException(_NICHE_NOT_AVAILABLE)
        return _Scope(
            service=None,
            niche=niche,
            business_id=None,
            actor_user_id=None,
            actor_admin_id=admin_id,
            business_name=niche.name,
            business_description=None,
            niche_name=niche.name,
        )

    # ------------------------------------------------------------------
    # QuestionSet resolution (shared by both scopes)
    # ------------------------------------------------------------------
    async def _question_set(self, scope: _Scope, *, create: bool) -> QuestionSet | None:
        if scope.is_niche_scope:
            # RC-9: admin-only, always the niche's one global set — no
            # business-override branch anymore (see module docstring).
            qs = await self._catalog.get_niche_global_question_set(scope.niche.id)
            if qs is None and create:
                qs = await self._catalog.create_question_set(
                    niche_id=scope.niche.id,
                    name=f"{scope.niche.name} — combined questionnaire",
                    business_id=None,
                )
            return qs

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
        if qs is None or qs.business_id != scope.business_id:
            raise NotFoundException("Questionnaire draft not found")
        if scope.is_niche_scope:
            if qs.niche_id != scope.niche.id:
                raise NotFoundException("Questionnaire draft not found")
        elif qs.service_id != scope.service.id:
            # An owner asking about the global set, or another business's
            # set, lands here — a uniform 404.
            raise NotFoundException("Questionnaire draft not found")
        return qs

    async def _resolve_published(self, scope: _Scope) -> QuestionSetVersion | None:
        if scope.is_niche_scope:
            return await self._catalog.get_published_version_for_niche(scope.niche.id)
        return await self._catalog.get_published_version_for_service(
            scope.service.id, business_id=scope.business_id
        )

    # ------------------------------------------------------------------
    # Generate — service (RC-2, legacy)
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

    # ------------------------------------------------------------------
    # Generate — niche combined questionnaire (RC-8/RC-9, admin-only)
    # ------------------------------------------------------------------
    async def generate_admin_niche_draft(
        self, *, admin_id: str, niche_id: uuid.UUID, context: dict, objective: str | None
    ) -> QuestionSetVersion:
        scope = await self._admin_niche_scope(admin_id=admin_id, niche_id=niche_id)
        return await self._generate(scope, context=context or {}, objective=objective)

    async def _generate(
        self,
        scope: _Scope,
        *,
        context: dict,
        objective: str | None,
    ) -> QuestionSetVersion:
        cap = self._settings.questionnaire_ai_context_max_chars

        def _cap(value):
            return value[:cap] if isinstance(value, str) else value

        # RC-9: a niche's combined questionnaire is Q1-Q3 (generated) + a
        # fixed Q4 appended below — so exactly 3 is requested here, never 4;
        # the legacy per-service path is unchanged (settings-driven default).
        requested_max_questions = (
            _COMBINED_Q1_TO_Q3_COUNT
            if scope.is_niche_scope
            else self._settings.questionnaire_ai_max_questions
        )
        inp = QuestionnaireGenerationInput(
            service_name=scope.label_name,
            service_slug=scope.label_slug,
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
            max_questions=requested_max_questions,
            combined=scope.is_niche_scope,
        )

        input_hash = _hash_input(inp)

        async def _record_failure(
            *, error_kind: str, provider: str | None, model: str | None, attempts: int
        ) -> None:
            await self._attempts.record(
                business_id=scope.business_id,
                service_id=scope.service.id if scope.service else None,
                niche_id=scope.niche.id if scope.niche else None,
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
                    "service_id": str(scope.service.id) if scope.service else None,
                    "niche_id": str(scope.niche.id) if scope.niche else None,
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
        if scope.is_niche_scope:
            # The fixed closing question — never asked of the generator
            # (an LLM could drift on exact wording; the product spec
            # requires an exact match), always the last of the 4.
            raw.append(
                {
                    "kind": QuestionKind.TEXT.value,
                    "prompt": _COMBINED_Q4_PROMPT,
                    "required": False,
                    "max_length": None,
                    "options": [],
                }
            )

        # Same domain validation as manual catalog data. For the real-provider
        # path the router already ran this exact check (and applied the one
        # allowed fallback); this call re-derives the normalised list to
        # persist and is guaranteed to pass. For the template path it is the
        # real gate. For a niche scope, this only enforces the UPPER bound
        # (<=4) — the exact-count check right after catches a generator that
        # under-produced (e.g. only 2 of the requested 3 Q1-Q3).
        try:
            normalized = validate_and_normalize_questions(
                raw,
                max_questions=_COMBINED_TOTAL_QUESTIONS if scope.is_niche_scope else requested_max_questions,
            )
            if scope.is_niche_scope and len(normalized) != _COMBINED_TOTAL_QUESTIONS:
                raise ValidationException(
                    f"A combined niche questionnaire must have exactly "
                    f"{_COMBINED_TOTAL_QUESTIONS} questions (got {len(normalized)})"
                )
            if scope.is_niche_scope and normalized[-1]["prompt"] != _COMBINED_Q4_PROMPT:
                # Unreachable given the append above, but a future change to
                # this method must never silently let the fixed closing
                # question drift or move — fail loudly instead.
                raise ValidationException(
                    "The combined questionnaire's last question must be the fixed closing question"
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
        source = await self._resolve_published(scope)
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
            service_id=scope.service.id if scope.service else None,
            niche_id=scope.niche.id if scope.niche else None,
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
                "service_id": str(scope.service.id) if scope.service else None,
                "niche_id": str(scope.niche.id) if scope.niche else None,
                "business_id": str(scope.business_id) if scope.business_id else None,
                "version_id": str(version.id),
                "provider": result.provider,
                "question_count": len(normalized),
            },
        )
        return version

    # ------------------------------------------------------------------
    # List / get — service (RC-2, legacy)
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

    # ------------------------------------------------------------------
    # List / get — niche combined questionnaire (RC-8/RC-9, admin-only)
    # ------------------------------------------------------------------
    async def list_admin_niche_drafts(
        self, *, admin_id: str, niche_id: uuid.UUID
    ) -> list[QuestionSetVersion]:
        scope = await self._admin_niche_scope(admin_id=admin_id, niche_id=niche_id)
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

    async def get_admin_niche_draft(
        self, *, admin_id: str, niche_id: uuid.UUID, version_id: uuid.UUID
    ) -> tuple[QuestionSetVersion, list]:
        scope = await self._admin_niche_scope(admin_id=admin_id, niche_id=niche_id)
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
        return await self._get_published(scope)

    async def _get_published(self, scope: _Scope) -> tuple[QuestionSetVersion, list, bool] | None:
        version = await self._resolve_published(scope)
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

    async def publish_admin_niche_draft(
        self, *, admin_id: str, niche_id: uuid.UUID, version_id: uuid.UUID
    ) -> dict:
        scope = await self._admin_niche_scope(admin_id=admin_id, niche_id=niche_id)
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
        if scope.is_niche_scope and len(questions) != _COMBINED_TOTAL_QUESTIONS:
            # Defense in depth: `_generate` already enforces this before a
            # niche-scoped draft is ever persisted, but publish re-checks
            # so a malformed row — however it got created — can never go
            # live. The published artifact itself must be valid; runtime
            # no longer truncates (see `QuestionnaireService`).
            raise ValidationException(
                f"A combined niche questionnaire must have exactly "
                f"{_COMBINED_TOTAL_QUESTIONS} questions to publish (has {len(questions)})"
            )

        previous = await self._catalog.get_published_version(qs.id)
        await self._catalog.archive_published_versions(qs.id)
        version.status = QuestionSetVersionStatus.PUBLISHED
        version.published_at = utcnow()

        if scope.is_niche_scope:
            await self._outbox.enqueue(
                ReviewNicheQuestionnairePublishedEvent(
                    business_id=str(scope.business_id) if scope.business_id else None,
                    niche_id=str(scope.niche.id),
                    niche_slug=scope.niche.slug,
                    question_set_version_id=str(version.id),
                    previous_version_id=str(previous.id) if previous else None,
                    generated_by=version.generated_by.value,
                    question_count=len(questions),
                )
            )
        else:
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

    async def discard_admin_niche_draft(
        self, *, admin_id: str, niche_id: uuid.UUID, version_id: uuid.UUID
    ) -> dict:
        scope = await self._admin_niche_scope(admin_id=admin_id, niche_id=niche_id)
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
