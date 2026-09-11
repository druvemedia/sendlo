"""Persistence for `GeneratedReview` (RC-4). The generation state machine,
caps, validation and concurrency lock all live in
`ReviewGenerationService` — this repo only reads/writes rows.

Rows are append-only. `set_current` moves the single `is_current` pointer
(partial-unique per session); a lost race there raises `IntegrityError`,
which the service maps to a 409.
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GeneratedReviewStatus
from app.models.generated_review import GeneratedReview


class GeneratedReviewRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, id_: uuid.UUID) -> GeneratedReview | None:
        return await self._session.get(GeneratedReview, id_)

    async def get_current(self, session_id: uuid.UUID) -> GeneratedReview | None:
        return await self._session.scalar(
            select(GeneratedReview).where(
                GeneratedReview.session_id == session_id,
                GeneratedReview.is_current.is_(True),
            )
        )

    async def list_current_for_sessions(
        self, session_ids: list[uuid.UUID]
    ) -> list[GeneratedReview]:
        """GAP-3: the current attempt (if any) for each of a page's
        sessions, in one query instead of one `get_current` per row."""
        if not session_ids:
            return []
        stmt = select(GeneratedReview).where(
            GeneratedReview.session_id.in_(session_ids),
            GeneratedReview.is_current.is_(True),
        )
        return list(await self._session.scalars(stmt))

    async def get_latest(self, session_id: uuid.UUID) -> GeneratedReview | None:
        return await self._session.scalar(
            select(GeneratedReview)
            .where(GeneratedReview.session_id == session_id)
            .order_by(GeneratedReview.attempt.desc())
            .limit(1)
        )

    async def list_for_session(self, session_id: uuid.UUID) -> list[GeneratedReview]:
        return list(
            await self._session.scalars(
                select(GeneratedReview)
                .where(GeneratedReview.session_id == session_id)
                .order_by(GeneratedReview.attempt.asc())
            )
        )

    async def count_for_session(
        self, session_id: uuid.UUID, *, status: GeneratedReviewStatus | None = None
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(GeneratedReview)
            .where(GeneratedReview.session_id == session_id)
        )
        if status is not None:
            stmt = stmt.where(GeneratedReview.status == status)
        return int(await self._session.scalar(stmt) or 0)

    async def next_attempt(self, session_id: uuid.UUID) -> int:
        current_max = await self._session.scalar(
            select(func.max(GeneratedReview.attempt)).where(
                GeneratedReview.session_id == session_id
            )
        )
        return int(current_max or 0) + 1

    async def create(self, **kwargs) -> GeneratedReview:
        row = GeneratedReview(**kwargs)
        self._session.add(row)
        await self._session.flush()
        return row

    async def set_current(self, session_id: uuid.UUID, row: GeneratedReview) -> None:
        """Make `row` the single current review for the session, demoting
        whatever was current. A concurrent writer that also tries this
        trips `uq_review_generated_reviews_current` — the caller maps that
        `IntegrityError` to a 409."""
        await self._session.execute(
            update(GeneratedReview)
            .where(
                GeneratedReview.session_id == session_id,
                GeneratedReview.is_current.is_(True),
                GeneratedReview.id != row.id,
            )
            .values(is_current=False)
        )
        row.is_current = True
        await self._session.flush()

    async def attach_edit(
        self, row: GeneratedReview, *, text: str, at: datetime
    ) -> GeneratedReview:
        row.edited_text = text
        row.edited_text_char_count = len(text)
        row.edited_at = at
        await self._session.flush()
        return row
