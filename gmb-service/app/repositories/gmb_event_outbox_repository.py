"""Writes and drains `gmb.gmb_event_outbox` (Unified Notifications Phase 1).

`enqueue` only adds the row to the caller's session: it is committed (or rolled back) together
with the outcome it announces. Only `gmb-event-publisher` reads it back.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_event_outbox import OUTBOX_FAILED, OUTBOX_PENDING, OUTBOX_PUBLISHED, GmbEventOutbox
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.logging import get_current_request_id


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

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Account deletion: every row of this user, whatever its status."""
        result = await self._session.execute(delete(GmbEventOutbox).where(GmbEventOutbox.user_id == str(user_id)))
        return result.rowcount or 0
