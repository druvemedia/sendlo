"""Subscription lifecycle. `status` never optimistically becomes `TRIAL`/
`ACTIVE` — a subscription starts `PENDING` and only a Razorpay webhook
(dispatched by `payment_outbox_worker` into the `mark_*` methods below)
moves it forward. Direct, synchronous user actions (`create_subscription`,
the immediate-cancel branch of `cancel_subscription`) publish events
themselves since Razorpay confirms those calls synchronously; the `mark_*`
methods are only ever called by `payment_outbox_worker`/`subscription_worker`
and return events for THEM to publish, mirroring how every event-publishing
worker in this codebase already works.

Cancel/resume: see the plan's "corrected design" — `cancel_at_period_end=True`
is local-only at the time of the call (Razorpay is never told), and
`subscription_worker`'s period-end sweep is what actually tells Razorpay to
stop auto-renewing once the period genuinely ends. This is what lets
`resume_subscription` be a pure local flag flip with zero Razorpay calls.
"""

import uuid
from datetime import datetime, timedelta

from app.core.config import Settings
from app.models.enums import BillingInterval, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.exceptions import SubscriptionAlreadyExists, SubscriptionAlreadyTerminal, SubscriptionNotFound
from app.services.razorpay_provider import RazorpayProvider
from sendlo_shared.event_bus import (
    BaseEvent,
    EntitlementChangedEvent,
    EventPublisher,
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionCreatedEvent,
    SubscriptionExpiredEvent,
    SubscriptionRenewedEvent,
    TrialEndedEvent,
    TrialStartedEvent,
)
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.utils import utcnow

_TERMINAL = (SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED)

_BILLING_INTERVAL_TO_RAZORPAY_PERIOD = {
    BillingInterval.MONTHLY: "monthly",
    BillingInterval.YEARLY: "yearly",
}


class SubscriptionService:
    def __init__(
        self,
        *,
        plan_repo: PlanRepository,
        subscription_repo: SubscriptionRepository,
        audit_log_repo: AuditLogRepository,
        razorpay: RazorpayProvider,
        event_publisher: EventPublisher,
        settings: Settings,
    ) -> None:
        self._plans = plan_repo
        self._subscriptions = subscription_repo
        self._audit = audit_log_repo
        self._razorpay = razorpay
        self._event_publisher = event_publisher
        self._settings = settings

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def get_current_subscription(self, *, user_id: uuid.UUID) -> Subscription:
        """The user's non-terminal subscription — 404 if none (a
        cancelled/expired subscription is not "current")."""
        sub = await self._subscriptions.get_active_for_user(user_id)
        if sub is None:
            raise SubscriptionNotFound()
        return sub

    async def _get_own_subscription_or_404(self, user_id: uuid.UUID) -> Subscription:
        """Latest subscription regardless of status — used by cancel/resume
        so a terminal subscription gets the more informative
        `SubscriptionAlreadyTerminal`, not a generic 404."""
        sub = await self._subscriptions.get_latest_for_user(user_id)
        if sub is None:
            raise SubscriptionNotFound()
        return sub

    # ------------------------------------------------------------------
    # Creation
    # ------------------------------------------------------------------
    async def create_subscription(self, *, user_id: uuid.UUID, plan: Plan) -> Subscription:
        existing = await self._subscriptions.get_active_for_user(user_id)
        if existing is not None:
            raise SubscriptionAlreadyExists()

        provider_plan_id = await self._get_or_create_provider_plan(plan)
        trial_end = utcnow() + timedelta(days=plan.trial_days) if plan.trial_days > 0 else None

        razorpay_sub = await self._razorpay.create_subscription(
            plan_id=provider_plan_id,
            total_count=self._settings.subscription_total_count,
            start_at=int(trial_end.timestamp()) if trial_end else None,
            notes={"user_id": str(user_id), "plan_id": str(plan.id)},
        )

        subscription = Subscription(
            user_id=user_id,
            plan_id=plan.id,
            provider_subscription_id=razorpay_sub["id"],
            status=SubscriptionStatus.PENDING,
            trial_end=trial_end,
            short_url=razorpay_sub.get("short_url"),
        )
        await self._subscriptions.create(subscription)
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.created",
            payload={
                "plan_id": str(plan.id),
                "status": subscription.status.value,
                "trial_end": trial_end.isoformat() if trial_end else None,
            },
        )

        await self._event_publisher.publish(
            SubscriptionCreatedEvent(
                user_id=str(user_id),
                subscription_id=str(subscription.id),
                plan_id=str(plan.id),
                status=subscription.status.value,
                trial_end=trial_end,
            )
        )
        await self._event_publisher.publish(self._entitlement_event(subscription))
        return subscription

    async def _get_or_create_provider_plan(self, plan: Plan) -> str:
        if plan.provider_plan_id:
            return plan.provider_plan_id
        razorpay_plan = await self._razorpay.create_plan(
            name=plan.name,
            amount=plan.amount,
            currency=plan.currency,
            period=_BILLING_INTERVAL_TO_RAZORPAY_PERIOD[plan.billing_interval],
        )
        plan.provider_plan_id = razorpay_plan["id"]
        await self._plans.save(plan)
        return plan.provider_plan_id

    # ------------------------------------------------------------------
    # Cancel / resume
    # ------------------------------------------------------------------
    async def cancel_subscription(self, *, user_id: uuid.UUID, cancel_at_period_end: bool = True) -> Subscription:
        sub = await self._get_own_subscription_or_404(user_id)
        if sub.status in _TERMINAL:
            raise SubscriptionAlreadyTerminal()

        if cancel_at_period_end:
            sub.cancel_at_period_end = True
            await self._audit.record(
                entity_type="subscription",
                entity_id=sub.id,
                action="subscription.cancel_scheduled",
                payload={"cancel_at_period_end": True},
            )
            await self._subscriptions.save(sub)
        else:
            await self._razorpay.cancel_subscription(
                provider_subscription_id=sub.provider_subscription_id, cancel_at_cycle_end=False
            )
            events = await self._apply_cancelled(sub, cancelled_at=utcnow())
            for event in events:
                await self._event_publisher.publish(event)
        return sub

    async def resume_subscription(self, *, user_id: uuid.UUID) -> Subscription:
        sub = await self._get_own_subscription_or_404(user_id)
        if sub.status in _TERMINAL:
            raise SubscriptionAlreadyTerminal()
        if not sub.cancel_at_period_end:
            raise ConflictException("No pending cancellation to resume")

        sub.cancel_at_period_end = False
        await self._audit.record(
            entity_type="subscription", entity_id=sub.id, action="subscription.resumed", payload={}
        )
        await self._subscriptions.save(sub)
        return sub

    async def enforce_period_end_cancellation(self, *, subscription: Subscription) -> list[BaseEvent]:
        """Called only by `subscription_worker`'s sweep: `subscription`'s
        period has genuinely ended while `cancel_at_period_end=True`, and
        Razorpay was never told to stop auto-renewing (see module
        docstring) — tell it now, immediately."""
        await self._razorpay.cancel_subscription(
            provider_subscription_id=subscription.provider_subscription_id, cancel_at_cycle_end=False
        )
        return await self._apply_cancelled(subscription, cancelled_at=utcnow())

    async def _apply_cancelled(self, sub: Subscription, *, cancelled_at: datetime) -> list[BaseEvent]:
        if sub.status in _TERMINAL:
            return []
        cancel_at_period_end = sub.cancel_at_period_end
        sub.status = SubscriptionStatus.CANCELLED
        sub.cancelled_at = cancelled_at
        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.cancelled",
            payload={"cancel_at_period_end": cancel_at_period_end},
        )
        await self._subscriptions.save(sub)
        return [
            SubscriptionCancelledEvent(
                user_id=str(sub.user_id),
                subscription_id=str(sub.id),
                plan_id=str(sub.plan_id),
                cancelled_at=cancelled_at,
                cancel_at_period_end=cancel_at_period_end,
            ),
            self._entitlement_event(sub),
        ]

    # ------------------------------------------------------------------
    # Provider-driven transitions — called only by payment_outbox_worker /
    # subscription_worker. Return events for the CALLER to publish; never
    # publish directly (these are reacting to an async webhook, not a
    # synchronous user request).
    # ------------------------------------------------------------------
    async def mark_authenticated(self, *, provider_subscription_id: str) -> list[BaseEvent]:
        """Razorpay's `subscription.authenticated` webhook: the customer
        completed the hosted mandate-authorization checkout (`short_url`).
        `PENDING` -> `TRIAL` (if the plan has a trial) or `ACTIVE`.
        """
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        if sub.status != SubscriptionStatus.PENDING:
            return []  # idempotent no-op: already processed

        events: list[BaseEvent] = []
        if sub.trial_end is not None and sub.trial_end > utcnow():
            sub.status = SubscriptionStatus.TRIAL
            events.append(
                TrialStartedEvent(
                    user_id=str(sub.user_id),
                    subscription_id=str(sub.id),
                    plan_id=str(sub.plan_id),
                    trial_end=sub.trial_end,
                )
            )
        else:
            sub.status = SubscriptionStatus.ACTIVE
            events.append(
                SubscriptionActivatedEvent(
                    user_id=str(sub.user_id),
                    subscription_id=str(sub.id),
                    plan_id=str(sub.plan_id),
                    current_period_end=sub.current_period_end,
                )
            )

        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.authenticated",
            payload={"status": sub.status.value},
        )
        await self._subscriptions.save(sub)
        events.append(self._entitlement_event(sub))
        return events

    async def mark_activated(
        self, *, provider_subscription_id: str, current_period_end: datetime | None
    ) -> list[BaseEvent]:
        """Razorpay's `subscription.activated` webhook. Guarded: if already
        `ACTIVE` (e.g. `mark_authenticated` already handled a no-trial
        activation), this is an idempotent no-op — it never re-publishes
        `SubscriptionActivatedEvent` for the same transition twice, since
        this webhook may or may not overlap with `subscription.authenticated`
        (see the plan's Open Questions on delivery ordering)."""
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        if sub.status == SubscriptionStatus.ACTIVE:
            return []

        was_trial = sub.status == SubscriptionStatus.TRIAL
        sub.status = SubscriptionStatus.ACTIVE
        if current_period_end is not None:
            sub.current_period_end = current_period_end

        events: list[BaseEvent] = []
        if was_trial:
            events.append(
                TrialEndedEvent(
                    user_id=str(sub.user_id), subscription_id=str(sub.id), plan_id=str(sub.plan_id), converted=True
                )
            )
        events.append(
            SubscriptionActivatedEvent(
                user_id=str(sub.user_id),
                subscription_id=str(sub.id),
                plan_id=str(sub.plan_id),
                current_period_end=sub.current_period_end,
            )
        )

        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.activated",
            payload={"status": sub.status.value},
        )
        await self._subscriptions.save(sub)
        events.append(self._entitlement_event(sub))
        return events

    async def mark_renewed(
        self,
        *,
        provider_subscription_id: str,
        payment_id: uuid.UUID,
        amount: int,
        currency: str,
        current_period_end: datetime | None,
    ) -> list[BaseEvent]:
        """Razorpay's `subscription.charged` webhook, cycle 2+. Guarded so
        cycle-1's simultaneous `subscription.charged` (which can arrive
        before/alongside `subscription.authenticated`/`.activated`) doesn't
        double up with those handlers' own entitlement-changing events —
        skip until the subscription is genuinely `ACTIVE`."""
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        if sub.status != SubscriptionStatus.ACTIVE:
            return []

        if current_period_end is not None:
            sub.current_period_end = current_period_end

        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.renewed",
            payload={"payment_id": str(payment_id), "amount": amount},
        )
        await self._subscriptions.save(sub)
        return [
            SubscriptionRenewedEvent(
                user_id=str(sub.user_id),
                subscription_id=str(sub.id),
                plan_id=str(sub.plan_id),
                payment_id=str(payment_id),
                amount=amount,
                currency=currency,
                current_period_end=sub.current_period_end,
            ),
            self._entitlement_event(sub),
        ]

    async def mark_past_due(self, *, provider_subscription_id: str) -> list[BaseEvent]:
        """Razorpay's `subscription.pending` webhook: a renewal charge
        attempt failed; Razorpay will retry a few times before halting.
        No granular event exists for this transition in the 9-event list —
        only the entitlement snapshot changes."""
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        if sub.status == SubscriptionStatus.PAST_DUE:
            return []

        sub.status = SubscriptionStatus.PAST_DUE
        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.pending",
            payload={"status": sub.status.value},
        )
        await self._subscriptions.save(sub)
        return [self._entitlement_event(sub)]

    async def mark_cancelled(self, *, provider_subscription_id: str, cancelled_at: datetime) -> list[BaseEvent]:
        """Razorpay's `subscription.cancelled` webhook."""
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        return await self._apply_cancelled(sub, cancelled_at=cancelled_at)

    async def mark_expired(self, *, provider_subscription_id: str, expired_at: datetime) -> list[BaseEvent]:
        """Razorpay's `subscription.completed`/`subscription.halted` webhooks —
        Razorpay has given up on this subscription entirely."""
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        if sub.status in _TERMINAL:
            return []

        sub.status = SubscriptionStatus.EXPIRED
        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.expired",
            payload={"expired_at": expired_at.isoformat()},
        )
        await self._subscriptions.save(sub)
        return [
            SubscriptionExpiredEvent(
                user_id=str(sub.user_id), subscription_id=str(sub.id), plan_id=str(sub.plan_id), expired_at=expired_at
            ),
            self._entitlement_event(sub),
        ]

    async def _get_by_provider_subscription_id_or_raise(self, provider_subscription_id: str) -> Subscription:
        sub = await self._subscriptions.get_by_provider_subscription_id(provider_subscription_id)
        if sub is None:
            raise SubscriptionNotFound(
                f"No local subscription found for provider_subscription_id={provider_subscription_id!r}"
            )
        return sub

    def _entitlement_event(self, sub: Subscription) -> EntitlementChangedEvent:
        active = sub.status in (SubscriptionStatus.TRIAL, SubscriptionStatus.ACTIVE)
        trial = sub.status == SubscriptionStatus.TRIAL
        effective_until = sub.trial_end if trial else sub.current_period_end
        return EntitlementChangedEvent(
            user_id=str(sub.user_id),
            subscription_id=str(sub.id),
            plan_id=str(sub.plan_id),
            subscription_active=active,
            trial=trial,
            effective_until=effective_until,
        )
