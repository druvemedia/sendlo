"""Persistence for `ReviewOutbox`.

`enqueue` is called from inside a domain transaction (a page view, a
session start, a rating) so the event can never be committed without its
row, or vice versa. `list_due` / `mark_*` / `schedule_retry` are driven by
`app/workers/review_event_publisher.py`.
"""

from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import OutboxStatus
from app.models.review_outbox import ReviewOutbox
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.logging import get_current_request_id


class ReviewOutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def enqueue(self, event: BaseEvent) -> ReviewOutbox:
        """Persist `event` for later publication. The correlation id is
        captured now (from the current request) because the worker that
        publishes it has no request context of its own."""
        correlation_id = event.correlation_id or get_current_request_id()
        payload = event.model_dump(mode="json")
        payload["correlation_id"] = correlation_id

        row = ReviewOutbox(
            event_name=event.event_name,
            payload=payload,
            correlation_id=correlation_id,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def list_due(self, *, limit: int, now: datetime) -> list[ReviewOutbox]:
        stmt = (
            select(ReviewOutbox)
            .where(
                ReviewOutbox.processing_status == OutboxStatus.PENDING,
                or_(ReviewOutbox.next_retry_at.is_(None), ReviewOutbox.next_retry_at <= now),
            )
            .order_by(ReviewOutbox.created_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(await self._session.scalars(stmt))

    async def mark_published(self, row: ReviewOutbox, *, now: datetime) -> None:
        row.processing_status = OutboxStatus.PUBLISHED
        row.processed_at = now
        row.last_error = None
        await self._session.flush()

    async def schedule_retry(self, row: ReviewOutbox, *, error: str, next_retry_at: datetime) -> None:
        row.publish_attempts += 1
        row.last_error = error
        row.next_retry_at = next_retry_at
        await self._session.flush()

    async def mark_failed(self, row: ReviewOutbox, *, error: str, now: datetime) -> None:
        row.processing_status = OutboxStatus.FAILED
        row.publish_attempts += 1
        row.last_error = error
        row.processed_at = now
        await self._session.flush()

    # ------------------------------------------------------------------
    # RC-9: operational visibility, folded into `GET /health` — read-only,
    # no write, no new endpoint.
    # ------------------------------------------------------------------
    async def count_failed(self) -> int:
        """How many rows have permanently exhausted publish retries.
        FAILED rows are retained forever (RC-7 never prunes them), so this
        count only grows until an operator investigates."""
        return int(
            await self._session.scalar(
                select(func.count())
                .select_from(ReviewOutbox)
                .where(ReviewOutbox.processing_status == OutboxStatus.FAILED)
            )
            or 0
        )

    async def oldest_pending_age_seconds(self, *, now: datetime) -> float | None:
        """Age, in seconds, of the oldest still-PENDING row — `None` if
        there is none. A large value means the publisher is stuck or far
        behind, not merely mid-backoff (capped exponential backoff tops out
        at 1h between attempts, `outbox_max_publish_attempts` attempts)."""
        oldest_created_at = await self._session.scalar(
            select(func.min(ReviewOutbox.created_at)).where(
                ReviewOutbox.processing_status == OutboxStatus.PENDING
            )
        )
        if oldest_created_at is None:
            return None
        return (now - oldest_created_at).total_seconds()
