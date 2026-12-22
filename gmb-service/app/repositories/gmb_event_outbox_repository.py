"""Writes and drains `gmb.gmb_event_outbox` (Unified Notifications Phase 1).

`enqueue` only adds the row to the caller's session: it is committed (or rolled back) together
with the outcome it announces. Only `gmb-event-publisher` reads it back.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_event_outbox import OUTBOX_FAILED, OUTBOX_PENDING, OUTBOX_PUBLISHED, GmbEventOutbox
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.logging import get_current_request_id


@dataclass(frozen=True)
class OutboxMetrics:
    """Counts and timestamps only: no payload, user, event name or error text leaves the table."""

    pending_count: int
    oldest_pending_created_at: datetime | None
    failed_count: int
    failed_recent_count: int
    published_recent_count: int
    last_published_at: datetime | None


class GmbEventOutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def enqueue(self, event: BaseEvent) -> GmbEventOutbox:
        if event.correlation_id is None:
            event.correlation_id = get_current_request_id()
        row = GmbEventOutbox(
            event_name=event.event_name,
            payload=event.model_dump(mode="json"),
            user_id=getattr(event, "user_id", None),
            status=OUTBOX_PENDING,
        )
        self._session.add(row)
        return row

    async def list_due(self, *, limit: int, now: datetime) -> list[GmbEventOutbox]:
        """Due PENDING rows, oldest first, locked so two publishers never send the same row."""
        stmt = (
            select(GmbEventOutbox)
            .where(
                GmbEventOutbox.status == OUTBOX_PENDING,
                (GmbEventOutbox.next_retry_at.is_(None)) | (GmbEventOutbox.next_retry_at <= now),
            )
            .order_by(GmbEventOutbox.created_at, GmbEventOutbox.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def mark_published(self, row: GmbEventOutbox, *, now: datetime) -> None:
        row.status = OUTBOX_PUBLISHED
        row.published_at = now
        row.publish_attempts += 1
        row.last_error = None
        row.next_retry_at = None
        await self._session.flush()

    async def schedule_retry(self, row: GmbEventOutbox, *, error: str, next_retry_at: datetime) -> None:
        row.publish_attempts += 1
        row.last_error = error[:1000]
        row.next_retry_at = next_retry_at
        await self._session.flush()

    async def mark_failed(self, row: GmbEventOutbox, *, error: str) -> None:
        row.status = OUTBOX_FAILED
        row.publish_attempts += 1
        row.last_error = error[:1000]
        row.next_retry_at = None
        await self._session.flush()

    async def prune_published(self, *, before: datetime, limit: int) -> int:
        """Deletes up to `limit` rows PUBLISHED before `before`. Ids first, then the delete, so one
        call never removes more than `limit` rows."""
        ids = (
            await self._session.execute(
                select(GmbEventOutbox.id)
                .where(GmbEventOutbox.status == OUTBOX_PUBLISHED, GmbEventOutbox.published_at < before)
                .order_by(GmbEventOutbox.published_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        if not ids:
            return 0
        await self._session.execute(delete(GmbEventOutbox).where(GmbEventOutbox.id.in_(ids)))
        return len(ids)

    async def metrics(self, *, failed_since: datetime, published_since: datetime) -> OutboxMetrics:
        """Phase 1.1 monitoring, read-only, no locks. PENDING and PUBLISHED are read through their
        partial indexes (`ix_gmb_event_outbox_pending`, `ix_gmb_event_outbox_published_at`). FAILED
        has no index of its own, so that count scans the table, which holds PENDING and FAILED rows
        plus at most `GMB_EVENT_OUTBOX_RETENTION_DAYS` of PUBLISHED ones. Callers cache the result."""
        pending_count, oldest_pending = (
            await self._session.execute(
                select(func.count(), func.min(GmbEventOutbox.created_at)).where(GmbEventOutbox.status == OUTBOX_PENDING)
            )
        ).one()
        failed_count, failed_recent = (
            await self._session.execute(
                select(func.count(), func.count().filter(GmbEventOutbox.updated_at >= failed_since)).where(
                    GmbEventOutbox.status == OUTBOX_FAILED
                )
            )
        ).one()
        published_recent = await self._session.scalar(
            select(func.count()).where(
                GmbEventOutbox.status == OUTBOX_PUBLISHED, GmbEventOutbox.published_at >= published_since
            )
        )
        last_published = await self._session.scalar(
            select(func.max(GmbEventOutbox.published_at)).where(GmbEventOutbox.status == OUTBOX_PUBLISHED)
        )
        return OutboxMetrics(
            pending_count=int(pending_count),
            oldest_pending_created_at=oldest_pending,
            failed_count=int(failed_count),
            failed_recent_count=int(failed_recent),
            published_recent_count=int(published_recent or 0),
            last_published_at=last_published,
        )

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Account deletion: every row of this user, whatever its status."""
        result = await self._session.execute(delete(GmbEventOutbox).where(GmbEventOutbox.user_id == str(user_id)))
        return result.rowcount or 0
