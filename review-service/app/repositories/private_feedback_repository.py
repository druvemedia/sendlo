"""Persistence for `PrivateFeedback`. The RC-3 state machine and all
validation live in `CompletionService` — this repo only reads/writes rows.

`get_by_session_id` backs the idempotent-replay path; the
`unique(session_id)` constraint is the DB backstop against a duplicate.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.private_feedback import PrivateFeedback


class PrivateFeedbackRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_session_id(self, session_id: uuid.UUID) -> PrivateFeedback | None:
        return await self._session.scalar(
            select(PrivateFeedback).where(PrivateFeedback.session_id == session_id)
        )

    async def create(
        self,
        *,
        session_id: uuid.UUID,
        campaign_id: uuid.UUID,
        location_id: uuid.UUID,
        business_id: uuid.UUID,
        rating: int,
        feedback_text: str,
    ) -> PrivateFeedback:
        row = PrivateFeedback(
            session_id=session_id,
            campaign_id=campaign_id,
            location_id=location_id,
            business_id=business_id,
            rating=rating,
            feedback_text=feedback_text,
            feedback_char_count=len(feedback_text),
        )
        self._session.add(row)
        await self._session.flush()
        return row
