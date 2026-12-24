"""Writes and drains `auth.session_event_outbox` (M-A Phase 2).

`enqueue` only adds rows to the caller's session; `SessionRepository.revoke*`
calls it just before committing the revocation, so the event and the
revocation commit together or not at all. Only `auth-session-event-publisher`
reads rows back.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.session_event_outbox import OUTBOX_FAILED, OUTBOX_PENDING, SessionEventOutbox
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.logging import get_current_request_id


@dataclass(frozen=True)
class OutboxBacklog:
    """Counts and a timestamp only: nothing about users or events leaves the table."""

    pending_count: int
    oldest_pending_created_at: datetime | None
    failed_count: int


class SessionEventOutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def enqueue(self, event: BaseEvent) -> SessionEventOutbox:
        if event.correlation_id is None:
            event.correlation_id = get_current_request_id()
        row = SessionEventOutbox(
            event_id=event.event_id, event_name=event.event_name, payload=event.model_dump(mode="json"),
            status=OUTBOX_PENDING,
        )
        self._session.add(row)
        return row

    async def list_due(self, *, limit: int, now: datetime) -> list[SessionEventOutbox]:
        """Due PENDING rows, oldest first, locked (SKIP LOCKED) so two publishers never send the same row."""
        stmt = (
            select(SessionEventOutbox)
            .where(
                SessionEventOutbox.status == OUTBOX_PENDING,
                (SessionEventOutbox.next_retry_at.is_(None)) | (SessionEventOutbox.next_retry_at <= now),
            )
            .order_by(SessionEventOutbox.seq)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def delete_published(self, row: SessionEventOutbox) -> None:
        await self._session.execute(delete(SessionEventOutbox).where(SessionEventOutbox.id == row.id))

    async def schedule_retry(self, row: SessionEventOutbox, *, error_type: str, next_retry_at: datetime) -> None:
        row.publish_attempts += 1
        row.last_error = error_type[:200]
        row.next_retry_at = next_retry_at
        await self._session.flush()

    async def mark_failed(self, row: SessionEventOutbox, *, error_type: str) -> None:
        """Kept, never deleted: an operator decides (runbook). Only for rows that can never be published."""
        row.status = OUTBOX_FAILED
        row.publish_attempts += 1
        row.last_error = error_type[:200]
        row.next_retry_at = None
        await self._session.flush()

    async def backlog(self) -> OutboxBacklog:
        pending_count, oldest = (
            await self._session.execute(
                select(func.count(), func.min(SessionEventOutbox.created_at)).where(
                    SessionEventOutbox.status == OUTBOX_PENDING
                )
            )
        ).one()
        failed = await self._session.scalar(
            select(func.count()).where(SessionEventOutbox.status == OUTBOX_FAILED)
        )
        return OutboxBacklog(
            pending_count=int(pending_count), oldest_pending_created_at=oldest, failed_count=int(failed or 0)
        )
