"""Persistence for the per-session questionnaire record:
`SessionSelectedService` and `SessionAnswer`. The questionnaire rules live
in `QuestionnaireService` — this repo only reads/writes rows."""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.service import Service
from app.models.session_questionnaire import SessionAnswer, SessionSelectedService


class SessionQuestionnaireRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---- selected services ----
    async def list_selected_services(self, session_id: uuid.UUID) -> list[SessionSelectedService]:
        return list(
            await self._session.scalars(
                select(SessionSelectedService)
                .where(SessionSelectedService.session_id == session_id)
                .order_by(SessionSelectedService.position, SessionSelectedService.created_at)
            )
        )

    # GAP-3: one batched query for a whole inbox page, instead of one
    # `list_selected_services` call per row. No ORM relationship exists
    # between `SessionSelectedService` and `Service` (this codebase's
    # convention is plain FK columns + explicit joins, e.g.
    # `AnalyticsRepository`), so this is a manual join returning
    # `(SessionSelectedService, Service)` row pairs.
    async def list_selected_services_for_sessions(
        self, session_ids: list[uuid.UUID]
    ) -> list[tuple[SessionSelectedService, Service]]:
        if not session_ids:
            return []
        stmt = (
            select(SessionSelectedService, Service)
            .join(Service, Service.id == SessionSelectedService.service_id)
            .where(SessionSelectedService.session_id.in_(session_ids))
            .order_by(SessionSelectedService.session_id, SessionSelectedService.position)
        )
        return [(row[0], row[1]) for row in (await self._session.execute(stmt)).all()]

    async def clear_selected_services(self, session_id: uuid.UUID) -> None:
        await self._session.execute(
            delete(SessionSelectedService).where(SessionSelectedService.session_id == session_id)
        )
        await self._session.flush()

    async def add_selected_service(
        self,
        *,
        session_id: uuid.UUID,
        service_id: uuid.UUID,
        question_set_version_id: uuid.UUID,
        position: int,
    ) -> SessionSelectedService:
        row = SessionSelectedService(
            session_id=session_id,
            service_id=service_id,
            question_set_version_id=question_set_version_id,
            position=position,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    # ---- answers ----
    async def clear_answers(self, session_id: uuid.UUID) -> None:
        await self._session.execute(
            delete(SessionAnswer).where(SessionAnswer.session_id == session_id)
        )
        await self._session.flush()

    async def list_answers(self, session_id: uuid.UUID) -> list[SessionAnswer]:
        return list(
            await self._session.scalars(
                select(SessionAnswer).where(SessionAnswer.session_id == session_id)
            )
        )

    async def get_answer(
        self, *, session_id: uuid.UUID, question_id: uuid.UUID
    ) -> SessionAnswer | None:
        return await self._session.scalar(
            select(SessionAnswer).where(
                SessionAnswer.session_id == session_id, SessionAnswer.question_id == question_id
            )
        )

    async def upsert_answer(
        self,
        *,
        session_id: uuid.UUID,
        question_id: uuid.UUID,
        question_set_version_id: uuid.UUID,
        selected_option_ids: list[uuid.UUID] | None,
        text_value: str | None,
    ) -> tuple[SessionAnswer, bool]:
        """Returns `(row, created)`. `created=True` only on first answer to
        this question in this session — the caller emits
        `review.question_answered` only then, so re-submitting the same
        question is deterministic and event-free."""
        existing = await self.get_answer(session_id=session_id, question_id=question_id)
        if existing is not None:
            existing.selected_option_ids = selected_option_ids
            existing.text_value = text_value
            await self._session.flush()
            return existing, False

        row = SessionAnswer(
            session_id=session_id,
            question_id=question_id,
            question_set_version_id=question_set_version_id,
            selected_option_ids=selected_option_ids,
            text_value=text_value,
        )
        self._session.add(row)
        await self._session.flush()
        return row, True
