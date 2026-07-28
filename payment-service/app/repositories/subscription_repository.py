"""Persistence for `Subscription`. Pure CRUD — state-transition rules and
Razorpay calls live in `SubscriptionService`, not here."""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import SubscriptionStatus
from app.models.subscription import Subscription

_NON_TERMINAL = (
    SubscriptionStatus.PENDING,
    SubscriptionStatus.TRIAL,
    SubscriptionStatus.ACTIVE,
    SubscriptionStatus.PAST_DUE,
)


class SubscriptionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, subscription_id: uuid.UUID) -> Subscription | None:
        return await self._session.get(Subscription, subscription_id)

    async def get_by_provider_subscription_id(self, provider_subscription_id: str) -> Subscription | None:
        stmt = select(Subscription).where(Subscription.provider_subscription_id == provider_subscription_id)
        return await self._session.scalar(stmt)

    async def get_active_for_user(self, user_id: uuid.UUID) -> Subscription | None:
        """The user's current non-terminal subscription, if any (enforces
        the one-non-terminal-subscription-per-user rule alongside the DB's
        own partial unique index)."""
        stmt = select(Subscription).where(
            Subscription.user_id == user_id,
            Subscription.status.in_(_NON_TERMINAL),
        )
        return await self._session.scalar(stmt)

    async def get_latest_for_user(self, user_id: uuid.UUID) -> Subscription | None:
        """Most recent subscription regardless of status — used by `GET
        /subscription` so a user can see a just-cancelled/expired
        subscription rather than a bare 404 the instant it terminates."""
        stmt = (
            select(Subscription)
            .where(Subscription.user_id == user_id)
            .order_by(Subscription.created_at.desc())
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def create(self, subscription: Subscription) -> Subscription:
        self._session.add(subscription)
        await self._session.flush()
        return subscription

    async def save(self, subscription: Subscription) -> None:
        await self._session.flush()
        # `updated_at`'s `onupdate=func.now()` is DB-computed, not known
        # client-side — after an UPDATE flush, SQLAlchemy marks it expired
        # pending a re-SELECT. If the caller immediately serializes this
        # object in the same request (e.g. cancel/resume returning a
        # `SubscriptionResponse`), a synchronous Pydantic attribute access
        # can't perform that lazy async re-SELECT itself and raises
        # `MissingGreenlet`. Refreshing here, inside an active `await`,
        # avoids ever hitting that path downstream.
        await self._session.refresh(subscription)

    async def list_stuck_for_reconciliation(self, *, older_than: datetime) -> list[Subscription]:
        """`subscription_worker`'s missed-webhook sweep: non-terminal rows
        that haven't been touched since before `older_than` — a webhook
        that should plausibly have arrived by now, didn't."""
        stmt = select(Subscription).where(
            Subscription.status.in_(
                (SubscriptionStatus.PENDING, SubscriptionStatus.TRIAL, SubscriptionStatus.PAST_DUE)
            ),
            Subscription.updated_at < older_than,
        )
        return list(await self._session.scalars(stmt))

    async def list_pending_cancellation_due(self, *, now: datetime) -> list[Subscription]:
        """`subscription_worker`'s period-end cancellation enforcement sweep
        (see the plan's corrected cancel/resume design): rows flagged
        `cancel_at_period_end` whose period has actually ended, that Razorpay
        was never told to stop auto-renewing."""
        stmt = select(Subscription).where(
            Subscription.cancel_at_period_end.is_(True),
            Subscription.current_period_end.is_not(None),
            Subscription.current_period_end <= now,
            Subscription.status.in_(_NON_TERMINAL),
        )
        return list(await self._session.scalars(stmt))
