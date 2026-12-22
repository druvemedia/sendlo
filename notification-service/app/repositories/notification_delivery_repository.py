"""Persistence for `NotificationDelivery` — the delivery log AND the
durable dispatch outbox (see that model's docstring). `create_if_not_
duplicate` is this service's real idempotency guarantee (plan §13):
same `(event_id, notification_key, channel)`, no double-send, using the
exact nested-savepoint-plus-IntegrityError-catch idiom
`UsageLedgerRepository.record_if_not_duplicate` already established.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery


class NotificationDeliveryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        """H1 / M-1: the session this repository writes through, so the purged-subject guard runs in the SAME
        transaction as the delivery it protects."""
        return self._session

    async def get_by_id(self, delivery_id: uuid.UUID) -> NotificationDelivery | None:
        return await self._session.get(NotificationDelivery, delivery_id)

    async def create_if_not_duplicate(self, delivery: NotificationDelivery) -> NotificationDelivery | None:
        """Returns `None` on a duplicate `(triggering_event_id,
        notification_key, channel, recipient_user_id)` or `(campaign_id,
        channel, recipient_user_id)` — a safe no-op, not a raised error,
        matching `UsageLedgerRepository.record_if_not_duplicate`'s exact
        redelivery-tolerance idiom (a nested savepoint means one duplicate
        insert doesn't roll back anything else in the same transaction)."""
        try:
            async with self._session.begin_nested():
                self._session.add(delivery)
                await self._session.flush()
        except IntegrityError:
            return None
        return delivery

    async def save(self, delivery: NotificationDelivery) -> None:
        await self._session.flush()
        # See `NotificationRuleRepository.save()`'s comment — same
        # `onupdate=func.now()` MissingGreenlet hazard on `updated_at`
        # after an UPDATE (e.g. the dispatch worker marking SENT/FAILED,
        # or `retry` resetting the row to PENDING).
        await self._session.refresh(delivery)

    async def list_dispatchable(
        self, *, channel: Channel, limit: int, restricted_user_ids: set[str] | frozenset | None = frozenset(),
        lock: bool = False, exclude_ids: set[uuid.UUID] | None = None,
    ) -> list[NotificationDelivery]:
        """The dispatch worker's sweep query — PENDING rows whose backoff
        window (if any) has elapsed. `FAILED` is always terminal in this
        service's state machine (either a permanent-provider-failure or an
        exhausted-retries outcome) and is never picked up here; a human
        retry (`POST /deliveries/{id}/retry`) resets a `FAILED` row back to
        `PENDING` first, per plan §6a/§13.

        Sendlo V1.1 §5.7 (`restricted_user_ids`): a set → end-user rows of
        those users are excluded IN the query (left PENDING, untouched);
        `None` (restriction state UNKNOWN) → only rows with no end-user
        recipient (admin recipients) are returned: fail closed for users,
        admin alerting keeps working. Empty (default) → no restriction filter.

        Unified Notifications Phase 0 (`lock=True`): `FOR UPDATE SKIP LOCKED`,
        so concurrent dispatch workers each claim different rows; a row stays
        locked until the claiming transaction ends."""
        now = datetime.now(timezone.utc)
        if restricted_user_ids is None:
            restriction_filter = NotificationDelivery.recipient_user_id.is_(None)
        elif not restricted_user_ids:
            restriction_filter = true()
        else:
            restriction_filter = or_(
                NotificationDelivery.recipient_user_id.is_(None),
                NotificationDelivery.recipient_user_id.not_in([uuid.UUID(u) for u in restricted_user_ids]),
            )
        stmt = (
            select(NotificationDelivery)
            .where(
                NotificationDelivery.channel == channel,
                NotificationDelivery.status == DeliveryStatus.PENDING,
                or_(NotificationDelivery.next_retry_at.is_(None), NotificationDelivery.next_retry_at <= now),
                restriction_filter,
                NotificationDelivery.id.not_in(exclude_ids) if exclude_ids else true(),
            )
            .order_by(NotificationDelivery.created_at)
            .limit(limit)
        )
        if lock:
            stmt = stmt.with_for_update(skip_locked=True)
        return list(await self._session.scalars(stmt))

    async def claim_next_dispatchable(
        self, *, channel: Channel, restricted_user_ids: set[str] | frozenset | None,
        exclude_ids: set[uuid.UUID] | None = None,
    ) -> NotificationDelivery | None:
        """Unified Notifications Phase 0: the dispatch worker's per-row claim
        (one row, locked, skipping rows another worker holds and rows this
        tick already handled)."""
        rows = await self.list_dispatchable(
            channel=channel, limit=1, restricted_user_ids=restricted_user_ids, lock=True, exclude_ids=exclude_ids
        )
        return rows[0] if rows else None

    async def get_for_update(self, delivery_id: uuid.UUID) -> NotificationDelivery | None:
        stmt = select(NotificationDelivery).where(NotificationDelivery.id == delivery_id).with_for_update()
        return await self._session.scalar(stmt)

    async def list_page(
        self,
        *,
        offset: int,
        limit: int,
        status: DeliveryStatus | None = None,
        channel: Channel | None = None,
        notification_key: str | None = None,
        recipient_user_id: uuid.UUID | None = None,
        campaign_id: uuid.UUID | None = None,
    ) -> tuple[list[NotificationDelivery], int]:
        filters = []
        if status is not None:
            filters.append(NotificationDelivery.status == status)
        if channel is not None:
            filters.append(NotificationDelivery.channel == channel)
        if notification_key is not None:
            filters.append(NotificationDelivery.notification_key == notification_key)
        if recipient_user_id is not None:
            filters.append(NotificationDelivery.recipient_user_id == recipient_user_id)
        if campaign_id is not None:
            filters.append(NotificationDelivery.campaign_id == campaign_id)

        total = int(
            await self._session.scalar(select(func.count()).select_from(NotificationDelivery).where(*filters)) or 0
        )
        stmt = (
            select(NotificationDelivery).where(*filters).order_by(NotificationDelivery.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def count_by_status_for_campaign(self, campaign_id: uuid.UUID) -> dict[str, int]:
        """Gate 7 — the campaign detail view's "sent/failed/suppressed/
        pending counts" data source, one grouped query (never a per-
        recipient count), matching `SubscriptionRepository.count_by_
        status`'s exact shape. Deliberately live-computed, never a stored
        counter column — the model's own docstring already establishes
        `notification_deliveries` as the single source of truth for a
        campaign's outcome."""
        stmt = (
            select(NotificationDelivery.status, func.count())
            .where(NotificationDelivery.campaign_id == campaign_id)
            .group_by(NotificationDelivery.status)
        )
        rows = await self._session.execute(stmt)
        return {status.value: count for status, count in rows.all()}

    async def list_recipient_ids_for_campaign(self, campaign_id: uuid.UUID) -> set[uuid.UUID]:
        """Every `recipient_user_id` already covered by at least one
        delivery row for this campaign — used only for test/diagnostic
        assertions and the campaign detail view, never for the worker's
        own progress tracking (that's `NotificationCampaign.next_batch_
        offset`, an O(1) cursor rather than a set-difference query)."""
        stmt = (
            select(NotificationDelivery.recipient_user_id)
            .where(NotificationDelivery.campaign_id == campaign_id, NotificationDelivery.recipient_user_id.is_not(None))
            .distinct()
        )
        return set(await self._session.scalars(stmt))

    async def count_by_status(self) -> dict[str, int]:
        """Gate 8 dashboard: platform-wide delivery status breakdown, live
        point-in-time, ALL channels/triggers combined — the un-scoped
        counterpart to `count_by_status_for_campaign`. Same "every enum
        value present, even at zero" convention."""
        stmt = select(NotificationDelivery.status, func.count()).group_by(NotificationDelivery.status)
        rows = await self._session.execute(stmt)
        counts = {status.value: 0 for status in DeliveryStatus}
        for status, count in rows.all():
            counts[status.value] = int(count)
        return counts

    async def count_by_channel_and_status(
        self, *, date_from: datetime | None = None, date_to: datetime | None = None
    ) -> list[tuple[str, str, int]]:
        """Gate 8 channel-statistics view: `(channel, status, count)` rows
        for every combination that actually occurred, one grouped query —
        never per-channel or per-recipient. `date_from`/`date_to` (both
        optional; UTC-aware, matching this codebase's platform-wide UTC
        convention) scope to `created_at`; omitting both returns the
        all-time breakdown, same "no range means everything" shape
        `sum_by_day_in_range`-style methods elsewhere use for their own
        optional bounds."""
        filters = []
        if date_from is not None:
            filters.append(NotificationDelivery.created_at >= date_from)
        if date_to is not None:
            filters.append(NotificationDelivery.created_at <= date_to)
        stmt = (
            select(NotificationDelivery.channel, NotificationDelivery.status, func.count())
            .where(*filters)
            .group_by(NotificationDelivery.channel, NotificationDelivery.status)
        )
        rows = await self._session.execute(stmt)
        return [(channel.value, status.value, int(count)) for channel, status, count in rows.all()]

    async def get_backlog_stats(self) -> dict:
        """Gate 8 worker-health signal: how many deliveries are waiting
        (`PENDING`) or permanently stuck (`FAILED`), and how old the
        OLDEST pending row is — a genuine, already-queryable proxy for
        "is the dispatch worker keeping up," since there is no cross-
        network worker-heartbeat mechanism in this codebase (see
        `NotificationCampaignRepository.count_overdue_scheduled`'s
        identical reasoning for the campaign loop). Two cheap aggregate
        queries, never a per-row scan."""
        pending_count = int(
            await self._session.scalar(
                select(func.count()).select_from(NotificationDelivery)
                .where(NotificationDelivery.status == DeliveryStatus.PENDING)
            ) or 0
        )
        failed_count = int(
            await self._session.scalar(
                select(func.count()).select_from(NotificationDelivery)
                .where(NotificationDelivery.status == DeliveryStatus.FAILED)
            ) or 0
        )
        oldest_pending_created_at = await self._session.scalar(
            select(func.min(NotificationDelivery.created_at))
            .where(NotificationDelivery.status == DeliveryStatus.PENDING)
        )
        return {
            "pending_count": pending_count, "failed_count": failed_count,
            "oldest_pending_created_at": oldest_pending_created_at,
        }

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Gate 9 hard-delete saga step. Must run AFTER `InAppNotification
        Repository.delete_for_user` (removes the FK references into this
        table first) and BEFORE `DeviceTokenRepository.delete_all_for_user`
        (this table's `device_token_id` FK has no `ondelete`, so a still-
        referencing delivery row would block deleting the device token it
        points to). Scoped to `recipient_user_id` only — `recipient_admin_
        user_id` rows are test-sends to an ADMIN's own account (a different
        id space entirely, see that column's docstring), never touched by a
        creator-user purge."""
        result = await self._session.execute(
            delete(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id)
        )
        await self._session.flush()
        return result.rowcount or 0
