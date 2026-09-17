"""AI-1: persistence for `questionnaire_generation_attempts` (append-only).

`QuestionnaireDraftService` records one row per real-provider generation —
SUCCEEDED (linked to the created DRAFT version) or FAILED (with the
normalised `error_kind`). Never stores keys, payloads, prompts, or PII.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt


class QuestionnaireGenerationAttemptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        business_id: uuid.UUID | None,
        service_id: uuid.UUID | None = None,
        niche_id: uuid.UUID | None = None,
        status: str,
        question_set_version_id: uuid.UUID | None = None,
        provider: str | None = None,
        model: str | None = None,
        error_kind: str | None = None,
        provider_attempts: int = 0,
        input_hash: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        actor_user_id: uuid.UUID | None = None,
        actor_admin_id: str | None = None,
    ) -> QuestionnaireGenerationAttempt:
        """Exactly one of `service_id` (legacy) / `niche_id` (RC-8 combined)
        must be given — enforced at the DB level by
        `ck_review_qga_exactly_one_scope`."""
        row = QuestionnaireGenerationAttempt(
            business_id=business_id,
            service_id=service_id,
            niche_id=niche_id,
            question_set_version_id=question_set_version_id,
            status=status,
            provider=provider,
            model=model,
            error_kind=error_kind,
            provider_attempts=provider_attempts,
            input_hash=input_hash,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            actor_user_id=actor_user_id,
            actor_admin_id=actor_admin_id,
        )
        self._session.add(row)
        await self._session.flush()
        return row
