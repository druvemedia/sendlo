"""Persistence for `NotificationCampaign` (plan §5/H2, Gate 7)."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import CampaignStatus
from app.models.notification_campaign import NotificationCampaign


class NotificationCampaignRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, campaign_id: uuid.UUID) -> NotificationCampaign | None:
        return await self._session.get(NotificationCampaign, campaign_id)

    async def get_by_idempotency_key(self, idempotency_key: str) -> NotificationCampaign | None:
        stmt = select(NotificationCampaign).where(NotificationCampaign.idempotency_key == idempotency_key)
        return await self._session.scalar(stmt)

    async def create(self, campaign: NotificationCampaign) -> NotificationCampaign:
        self._session.add(campaign)
        await self._session.flush()
        return campaign

    async def save(self, campaign: NotificationCampaign) -> NotificationCampaign:
        await self._session.flush()
        # Same `onupdate=func.now()` MissingGreenlet hazard as every other
        # repository's `save()` in this codebase — see
        # `NotificationRuleRepository.save()`'s comment.
        await self._session.refresh(campaign)
        return campaign

    async def list_page(
        self, *, offset: int, limit: int, status: CampaignStatus | None = None
    ) -> tuple[list[NotificationCampaign], int]:
        filters = [NotificationCampaign.status == status] if status is not None else []
        total = int(
            await self._session.scalar(select(func.count()).select_from(NotificationCampaign).where(*filters)) or 0
        )
        stmt = (
            select(NotificationCampaign).where(*filters).order_by(NotificationCampaign.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def list_due_scheduled(self, *, now: datetime, limit: int = 100) -> list[NotificationCampaign]:
        """SCHEDULED campaigns whose `scheduled_for` has arrived — the
        worker's own cutoff query, mirrors `InstagramAccountRepository.
        get_by_token_expiring_before`'s shape."""
        stmt = (
            select(NotificationCampaign)
            .where(
                NotificationCampaign.status == CampaignStatus.SCHEDULED,
                NotificationCampaign.scheduled_for.is_not(None),
                NotificationCampaign.scheduled_for <= now,
            )
            .order_by(NotificationCampaign.scheduled_for)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_sending(self, *, limit: int = 100) -> list[NotificationCampaign]:
        stmt = (
            select(NotificationCampaign).where(NotificationCampaign.status == CampaignStatus.SENDING)
            .order_by(NotificationCampaign.created_at).limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def count_by_status(self) -> dict[str, int]:
        """Gate 8 dashboard — exact same "every enum value present, even
        at zero" convention as `SubscriptionRepository.count_by_status`."""
        stmt = select(NotificationCampaign.status, func.count()).group_by(NotificationCampaign.status)
        rows = await self._session.execute(stmt)
        counts = {status.value: 0 for status in CampaignStatus}
        for status, count in rows.all():
            counts[status.value] = int(count)
        return counts

    async def count_overdue_scheduled(self, *, now: datetime, overdue_after_seconds: int) -> int:
        """Gate 8 worker-health signal: SCHEDULED campaigns whose
        `scheduled_for` passed more than `overdue_after_seconds` ago —
        the campaign-fan-out loop should have already flipped these to
        SENDING by now. A nonzero count is a genuine, data-driven proxy
        for "the campaign loop looks stalled," since there is no
        cross-network worker-heartbeat mechanism in this codebase to
        check directly (see `sendlo_shared.health.run_heartbeat`'s own
        docstring — filesystem-local, for Docker's own HEALTHCHECK only)."""
        cutoff = now - timedelta(seconds=overdue_after_seconds)
        stmt = select(func.count()).select_from(NotificationCampaign).where(
            NotificationCampaign.status == CampaignStatus.SCHEDULED,
            NotificationCampaign.scheduled_for.is_not(None),
            NotificationCampaign.scheduled_for <= cutoff,
        )
        return int(await self._session.scalar(stmt) or 0)

    async def remove_recipient_for_user(self, user_id: uuid.UUID) -> int:
        """Gate 9 hard-delete saga step. `resolved_recipient_ids` is a
        frozen audience SNAPSHOT (see this model's own docstring) — the
        campaign row itself is a shared/global definition and is never
        deleted here, only this one user's reference stripped out of it.

        `next_batch_offset` is a positional CURSOR into this same list (see
        that column's docstring), so a naive removal would desync it:
        removing an entry BEFORE the cursor shifts every already-counted
        entry left by one without the cursor knowing, silently skipping
        whichever recipient now sits at the old offset. Removing an entry
        AT-OR-AFTER the cursor is always safe (the cursor still correctly
        points at "next unprocessed" once the list shifts). Decrementing
        the offset exactly when the removed index was before it keeps the
        cursor correct in both cases — required so an in-flight SENDING/
        SCHEDULED campaign's batch loop neither skips nor re-sends to
        anyone else after this purge runs."""
        user_id_str = str(user_id)
        stmt = select(NotificationCampaign).where(
            NotificationCampaign.resolved_recipient_ids.isnot(None),
            NotificationCampaign.resolved_recipient_ids.contains([user_id_str]),
        )
        campaigns = list(await self._session.scalars(stmt))
        for campaign in campaigns:
            ids = list(campaign.resolved_recipient_ids)
            idx = ids.index(user_id_str)
            del ids[idx]
            campaign.resolved_recipient_ids = ids
            if idx < campaign.next_batch_offset:
                campaign.next_batch_offset -= 1
            await self._session.flush()
        return len(campaigns)
