"""Persistence for `GmbReplyGenerationAttempt` (AI-COMMON-3). The
generation lock, caps, validation, and provider selection all live in
`GmbReplyGenerationService` — this repo only reads/writes rows. Mirrors
review-service's `GeneratedReviewRepository`.

Rows are append-only. `set_current` moves the single `is_current` pointer
(partial-unique per review); a lost race there raises `IntegrityError`,
which the service maps to a 409.
"""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt


class GmbReplyGenerationAttemptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_current(self, gmb_review_id: uuid.UUID) -> GmbReplyGenerationAttempt | None:
        return await self._session.scalar(
            select(GmbReplyGenerationAttempt).where(
                GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id,
                GmbReplyGenerationAttempt.is_current.is_(True),
            )
        )

    async def get_current_by_review_ids(
        self, gmb_review_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, GmbReplyGenerationAttempt]:
        """GMB-9H: the BATCHED counterpart to `get_current` — one query for
        N reviews (an `IN (...)` on `gmb_review_id`), keyed by review id.
        Exists so the review LIST endpoint can attach each review's
        current reply attempt without one query per row (N+1) — see
        `ReviewQueryService.list_for_location`, its only caller.

        Uses the EXACT SAME selection rule as `get_current` (`is_current
        IS TRUE`) — never a second, competing definition of "the current
        attempt for a review." A review with no row in the returned dict
        has no current attempt (mirrors `get_current` returning `None`).
        `[]` in, `{}` out — no query issued for an empty page.
        """
        if not gmb_review_ids:
            return {}
        rows = await self._session.scalars(
            select(GmbReplyGenerationAttempt).where(
                GmbReplyGenerationAttempt.gmb_review_id.in_(gmb_review_ids),
                GmbReplyGenerationAttempt.is_current.is_(True),
            )
        )
        return {row.gmb_review_id: row for row in rows}

    async def get_latest(self, gmb_review_id: uuid.UUID) -> GmbReplyGenerationAttempt | None:
        """GMB-9F: the most recent attempt by attempt NUMBER, regardless of
        `is_current` — unlike `get_current`, this also finds a `FAILED`
        row (never made current — see `GmbReplyGenerationService._fail`,
        unchanged), which is exactly what `automate_review`'s own
        exception handler needs to read back a just-persisted
        `hold_reason` after a GENERATION failure specifically (a
        publish-stage hold/failure/conflict IS always on the current row,
        since only a SUCCEEDED, already-current attempt ever reaches
        publishing — `get_current` remains the right, and cheaper, choice
        for that case)."""
        stmt = (
            select(GmbReplyGenerationAttempt)
            .where(GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id)
            .order_by(GmbReplyGenerationAttempt.attempt.desc())
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def count_for_review(self, gmb_review_id: uuid.UUID) -> int:
        return int(
            await self._session.scalar(
                select(func.count())
                .select_from(GmbReplyGenerationAttempt)
                .where(GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id)
            )
            or 0
        )

    async def count_for_review_by_origin(self, gmb_review_id: uuid.UUID, origin: str) -> int:
        """GMB-9F: the origin-aware counterpart to `count_for_review` —
        counts only attempts with the given `origin` (`OWNER`/
        `AUTOMATION`, see `GmbReplyOrigin`). Lets the OWNER's manual
        attempt cap (`GmbReplyGenerationService._run_generation`) and the
        AUTOMATION attempt cap (`GmbReplyGenerationService
        .automate_review`) each count only their own attempts against
        their own, independently configured budget — an automation
        failure must never consume the owner's manual attempts, and vice
        versa, even though both kinds of attempt share the same
        `gmb_reply_generation_attempts` table and the same per-review
        `attempt` number sequence (see `next_attempt`, unchanged)."""
        return int(
            await self._session.scalar(
                select(func.count())
                .select_from(GmbReplyGenerationAttempt)
                .where(
                    GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id,
                    GmbReplyGenerationAttempt.origin == origin,
                )
            )
            or 0
        )

    async def next_attempt(self, gmb_review_id: uuid.UUID) -> int:
        current_max = await self._session.scalar(
            select(func.max(GmbReplyGenerationAttempt.attempt)).where(
                GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id
            )
        )
        return int(current_max or 0) + 1

    async def create(self, **kwargs) -> GmbReplyGenerationAttempt:
        row = GmbReplyGenerationAttempt(**kwargs)
        self._session.add(row)
        await self._session.flush()
        return row

    async def save(self, row: GmbReplyGenerationAttempt) -> None:
        """GMB-4: flushes in-place mutations to an already-loaded row
        (owner edit/approve) — same minimal shape as
        `GmbLocationRepository.save`."""
        await self._session.flush()

    async def set_current(self, gmb_review_id: uuid.UUID, row: GmbReplyGenerationAttempt) -> None:
        """Make `row` the single current reply for the review, demoting
        whatever was current. A concurrent writer that also tries this
        trips `uq_gmb_reply_generation_attempts_current` — the caller maps
        that `IntegrityError` to a 409."""
        await self._session.execute(
            update(GmbReplyGenerationAttempt)
            .where(
                GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id,
                GmbReplyGenerationAttempt.is_current.is_(True),
                GmbReplyGenerationAttempt.id != row.id,
            )
            .values(is_current=False)
        )
        row.is_current = True
        await self._session.flush()
