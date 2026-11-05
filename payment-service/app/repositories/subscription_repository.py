"""Persistence for `Subscription`. Pure CRUD — state-transition rules and
Razorpay calls live in `SubscriptionService`, not here."""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import RenewalMode, SubscriptionStatus
from app.models.payment import Payment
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

    async def list_page(
        self, *, offset: int, limit: int, status: SubscriptionStatus | None = None, plan_id: uuid.UUID | None = None
    ) -> tuple[list[Subscription], int]:
        """Admin-scoped, paginated, all-users listing — used by
        `app/api/v1/internal_subscription.py`. `plan_id` (Notification
        Platform project, Gate 7) is additive — admin-service's manual-
        campaign audience resolution needs "everyone on plan X," and
        server-side filtering here avoids paging through the entire
        subscriptions table client-side to get it."""
        filters = []
        if status is not None:
            filters.append(Subscription.status == status)
        if plan_id is not None:
            filters.append(Subscription.plan_id == plan_id)
        total = int(
            await self._session.scalar(select(func.count()).select_from(Subscription).where(*filters)) or 0
        )
        stmt = (
            select(Subscription).where(*filters).order_by(Subscription.created_at.desc()).offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def list_expiring_within(
        self, *, start: datetime, end: datetime, statuses: tuple[SubscriptionStatus, ...], limit: int = 1000
    ) -> list[Subscription]:
        """Notification Platform project, Gate 6: subscriptions whose
        `current_period_end` falls in `[start, end)` — the "expiring soon"
        scheduled-check's source query, one indexed range scan, no N+1
        (there is no existing method for this: every other query here
        matches an already-PASSED cutoff, e.g. `list_manual_active_period_
        ended`, never a future window). `limit` bounds a single poll tick's
        work the same way `notification_dispatch_batch_size` bounds the
        dispatch worker's — a defensive cap, not expected to bind in
        practice at this product's current scale."""
        stmt = (
            select(Subscription)
            .where(
                Subscription.status.in_(statuses),
                Subscription.current_period_end.is_not(None),
                Subscription.current_period_end >= start,
                Subscription.current_period_end < end,
            )
            .order_by(Subscription.current_period_end)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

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
        """`subscription_worker`'s missed-webhook sweep: non-terminal AUTO
        rows that haven't been touched since before `older_than` — a webhook
        that should plausibly have arrived by now, didn't.

        Excludes MANUAL rows on purpose: this sweep calls Razorpay's
        `fetch_subscription(provider_subscription_id=...)`, but a MANUAL
        row's `provider_subscription_id` is always NULL (no Razorpay
        Subscription object exists for it) — that call would 4xx and, with
        no per-item error handling in the sweep loop, break reconciliation
        for every other AUTO row in the same batch too. MANUAL's own stuck
        rows are handled by `list_manual_pending_abandoned` instead.
        """
        stmt = select(Subscription).where(
            Subscription.status.in_(
                (SubscriptionStatus.PENDING, SubscriptionStatus.TRIAL, SubscriptionStatus.PAST_DUE)
            ),
            Subscription.renewal_mode == RenewalMode.AUTO,
            Subscription.updated_at < older_than,
        )
        return list(await self._session.scalars(stmt))

    async def list_manual_active_period_ended(self, *, now: datetime) -> list[Subscription]:
        """A MANUAL subscription whose `current_period_end` has passed
        while still `ACTIVE` — enters the grace window (`ACTIVE` -> `PAST_DUE`
        + `grace_until` set), not straight to `EXPIRED`. MANUAL-only: an
        AUTO row's period-end handling is driven by Razorpay's own webhooks
        (`subscription.pending`/`.charged`/`.completed`), not a local sweep."""
        stmt = select(Subscription).where(
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.renewal_mode == RenewalMode.MANUAL,
            Subscription.current_period_end.is_not(None),
            Subscription.current_period_end <= now,
        )
        return list(await self._session.scalars(stmt))

    async def list_manual_grace_expired(self, *, now: datetime) -> list[Subscription]:
        """A MANUAL subscription still `PAST_DUE` once its own `grace_until`
        deadline has passed — Sendlo is the sole authority for a MANUAL
        row's expiry (no external provider will ever confirm it), so this is
        the thing that actually finalizes it to `EXPIRED`. Deliberately
        MANUAL-only: an AUTO row's `PAST_DUE` -> `EXPIRED` transition stays
        webhook-driven (`subscription.completed`/`.halted` -> `mark_expired`)
        even though `grace_until` is set on AUTO rows too (for the
        entitlement-window computation) — forcing an AUTO row to EXPIRED
        locally ahead of Razorpay's own confirmation risks disagreeing with
        the actual source of truth if a late retry charge succeeds."""
        stmt = select(Subscription).where(
            Subscription.status == SubscriptionStatus.PAST_DUE,
            Subscription.renewal_mode == RenewalMode.MANUAL,
            Subscription.grace_until.is_not(None),
            Subscription.grace_until <= now,
        )
        return list(await self._session.scalars(stmt))

    async def list_auto_plan_change_due(self, *, now: datetime) -> list[Subscription]:
        """Payment Service 2.0, Phase 5: an AUTO subscription with a
        scheduled plan change (`pending_plan_id` set) whose current period
        has ended — `subscription_worker`'s sweep applies it now (cancel
        the old Razorpay subscription, create a new one for the pending
        plan). Independent of `list_pending_cancellation_due` — a plan
        change is never a real cancellation."""
        stmt = select(Subscription).where(
            Subscription.renewal_mode == RenewalMode.AUTO,
            Subscription.pending_plan_id.is_not(None),
            Subscription.current_period_end.is_not(None),
            Subscription.current_period_end <= now,
            Subscription.status.in_(_NON_TERMINAL),
        )
        return list(await self._session.scalars(stmt))

    async def count_stale_manual_active(self, *, cutoff: datetime) -> int:
        """`GET /billing/health`'s dead-man's-switch signal for
        `subscription_worker`'s grace-period sweep — a MANUAL row still
        `ACTIVE` well past its own `current_period_end` (further back than
        `cutoff`, a generous multiple of the worker's poll interval) means
        the sweep isn't running, not just "hasn't gotten to it yet"."""
        stmt = select(func.count()).select_from(Subscription).where(
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.renewal_mode == RenewalMode.MANUAL,
            Subscription.current_period_end.is_not(None),
            Subscription.current_period_end < cutoff,
        )
        return await self._session.scalar(stmt) or 0

    async def list_manual_pending_abandoned(self, *, older_than: datetime) -> list[Subscription]:
        """A MANUAL checkout order that was created but never paid — stuck
        PENDING, occupying the one-non-terminal-subscription-per-user slot
        with nothing that will ever resolve it (no webhook is coming; there
        was never a Razorpay Subscription object to receive one for)."""
        stmt = select(Subscription).where(
            Subscription.status == SubscriptionStatus.PENDING,
            Subscription.renewal_mode == RenewalMode.MANUAL,
            Subscription.created_at < older_than,
        )
        return list(await self._session.scalars(stmt))

    async def count_referencing_plan(self, plan_id: uuid.UUID) -> int:
        """Admin Control Plane project: has ANY subscription, at ANY status
        (including cancelled/expired — historical integrity), ever pointed
        at this plan, either as `plan_id` or a scheduled `pending_plan_id`?
        Used by `AdminPlanService.delete_plan` to block a hard delete that
        would orphan historical subscription data — archive is the safe
        alternative for a plan with any references."""
        stmt = select(func.count()).select_from(Subscription).where(
            (Subscription.plan_id == plan_id) | (Subscription.pending_plan_id == plan_id)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def list_provider_subscriptions_for_user(self, user_id: uuid.UUID) -> list[Subscription]:
        """Sendlo V1.1.3: every subscription of `user_id` that has a Razorpay
        Subscription object (AUTO renewal), in ANY local status — account
        deletion verifies provider state even for rows already terminal
        locally (a missed webhook must not leave a live mandate)."""
        stmt = select(Subscription).where(
            Subscription.user_id == user_id,
            Subscription.renewal_mode == RenewalMode.AUTO,
            Subscription.provider_subscription_id.is_not(None),
        )
        return list(await self._session.scalars(stmt))

    async def list_ids_for_user(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        """Every subscription id this user has ever had, any status —
        used by `AdminPurgeService` to determine the purge candidate set."""
        stmt = select(Subscription.id).where(Subscription.user_id == user_id)
        return list(await self._session.scalars(stmt))

    async def list_ids_referenced_by_payments(self, subscription_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        """Which of `subscription_ids` have at least one `Payment` row
        pointing at them — used by `AdminPurgeService` (Super Admin
        Control Plane project, Part C1) to decide which subscriptions may
        be hard-deleted for a user being purged: `payments.subscription_id`
        FKs to this table with no `ondelete` clause (RESTRICT by default),
        and `Payment` rows are a financial record that must never be
        deleted, so a subscription with payment history is retained
        (orphaned reference, no FK to break since `subscriptions.user_id`
        has no FK to `auth.users` either) rather than force-deleted."""
        if not subscription_ids:
            return set()
        stmt = select(Payment.subscription_id).where(Payment.subscription_id.in_(subscription_ids)).distinct()
        return {row for row in await self._session.scalars(stmt) if row is not None}

    async def delete_by_ids(self, subscription_ids: list[uuid.UUID]) -> int:
        """Hard-delete exactly these rows — callers (`AdminPurgeService`)
        are responsible for having already excluded anything
        payment-referenced via `list_ids_referenced_by_payments`."""
        if not subscription_ids:
            return 0
        result = await self._session.execute(delete(Subscription).where(Subscription.id.in_(subscription_ids)))
        await self._session.flush()
        return result.rowcount or 0

    async def count_by_status(self) -> dict[str, int]:
        """Super Admin Control Plane project, Part J3: a live point-in-time
        snapshot of how many subscriptions sit in each status right now —
        `PENDING`/`TRIAL`/`ACTIVE`/`PAST_DUE`/`CANCELLED`/`EXPIRED`. Not a
        range query (there is no `date_from`/`date_to`): "how many are in
        each state right now" is inherently a current-moment question.
        Historical transition trends already exist via analytics-service's
        daily `new_subscriptions`/`cancelled_subscriptions`/
        `expired_subscriptions` counts and are untouched by this. Every
        enum value is present in the result even if its count is zero, so
        callers never need to special-case a missing key."""
        stmt = select(Subscription.status, func.count()).group_by(Subscription.status)
        rows = await self._session.execute(stmt)
        counts = {status.value: 0 for status in SubscriptionStatus}
        for status, count in rows.all():
            counts[status.value] = int(count)
        return counts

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
