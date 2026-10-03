"""Persistence for the GMB-12H-1 append-only `gmb_post_google_actions`
audit trail. Insert-only, plus the retention clearing of the one Google
Content field a row carries (see the model's docstring)."""

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_post_google_action import GmbPostGoogleActionRecord
from sendlo_shared.utils import utcnow


class GmbPostGoogleActionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        user_id: uuid.UUID,
        post_id: uuid.UUID,
        google_post_resource_id: str | None,
        google_resource_expires_at: datetime | None,
        action: str,
        outcome: str,
        reason: str | None = None,
        safe_error: str | None = None,
    ) -> GmbPostGoogleActionRecord:
        row = GmbPostGoogleActionRecord(
            # application clock, not the transaction-start `now()` default, so
            # the stages of one action always order correctly
            created_at=utcnow(),
            user_id=user_id,
            post_id=post_id,
            # never keep the Google id without its retention bound
            google_post_resource_id=google_post_resource_id if google_resource_expires_at else None,
            google_resource_expires_at=google_resource_expires_at if google_post_resource_id else None,
            action=action,
            outcome=outcome,
            reason=reason,
            safe_error=safe_error[:500] if safe_error else None,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def list_for_post(self, post_id: uuid.UUID) -> list[GmbPostGoogleActionRecord]:
        stmt = (
            select(GmbPostGoogleActionRecord)
            .where(GmbPostGoogleActionRecord.post_id == post_id)
            .order_by(GmbPostGoogleActionRecord.created_at, GmbPostGoogleActionRecord.id)
        )
        return list(await self._session.scalars(stmt))

    async def clear_expired_content(self, *, now: datetime) -> int:
        """Clears expired Google resource ids (idempotent; nothing else on the
        row changes)."""
        result = await self._session.execute(
            update(GmbPostGoogleActionRecord)
            .where(
                GmbPostGoogleActionRecord.google_resource_expires_at.is_not(None),
                GmbPostGoogleActionRecord.google_resource_expires_at <= now,
            )
            .values(google_post_resource_id=None, google_resource_expires_at=None)
        )
        return result.rowcount or 0
