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

import app.core.account_restriction as account_restriction
from app.core.config import Settings
from app.models.enums import BillingInterval, RenewalMode, SubscriptionStatus
from app.models.plan import FREE_PLAN_SLUG, Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.effective_limits import compute_effective_features, compute_effective_limits
from app.services.exceptions import (
    PlanChangeNotAllowed,
    SubscriptionAlreadyExists,
    SubscriptionAlreadyTerminal,
    SubscriptionNotFound,
)
from app.services.razorpay_provider import RazorpayProvider
from sendlo_shared.cache import WatermarkConfig
from sendlo_shared.event_bus import (
    BaseEvent,
    EntitlementChangedEvent,
    EventPublisher,
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionCreatedEvent,
    SubscriptionExpiredEvent,
    SubscriptionPastDueEvent,
    SubscriptionRenewedEvent,
    TrialEndedEvent,
    TrialStartedEvent,
)
from sendlo_shared.account_restrictions import RestrictionState, RestrictionUnknown
from sendlo_shared.exceptions import ConflictException, ExternalServiceException
from sendlo_shared.utils import add_billing_period, utcnow

_TERMINAL = (SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED)

#: Razorpay subscription statuses after which no further charge can occur.
#: Anything else (created / authenticated / active / pending / halted /
#: paused) is cancelled for account deletion.
_PROVIDER_ENDED = frozenset({"cancelled", "completed", "expired"})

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
        entitlement_override_repo: EntitlementOverrideRepository | None = None,
        payment_repo: PaymentRepository | None = None,
        restriction_gate=None,
    ) -> None:
        self._plans = plan_repo
        # H1 (2026-11-25): None = payment-service's module-level gate, looked up at call time.
        self._restriction_gate = restriction_gate
        self._subscriptions = subscription_repo
        self._audit = audit_log_repo
        self._razorpay = razorpay
        self._event_publisher = event_publisher
        self._settings = settings
        # Optional purely so any existing caller/test that builds a
        # SubscriptionService without knowing about Phase 3 keeps working
        # unchanged - `None` here means "no override lookup," same
        # behavior as before this repo existed. See `_entitlement_event`.
        self._entitlement_overrides = entitlement_override_repo
        # Optional, same reasoning - only `admin_cancel_and_refund` (Admin
        # Cancel + Refund) needs payment lookups; every existing caller/test
        # keeps working unchanged without it.
        self._payments = payment_repo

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
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=subscription.renewal_mode.value,
            )
        )
        await self._event_publisher.publish(await self._entitlement_event(subscription))
        return subscription

    async def create_manual_subscription(self, *, user_id: uuid.UUID, plan: Plan) -> Subscription:
        """Payment Service 2.0: the MANUAL counterpart to `create_subscription`
        — no Razorpay Subscription object, no `provider_subscription_id`,
        and no trial: `plan.trial_days` exists to defer Razorpay's `start_at`
        on a mandate, which has no equivalent meaning for "pay first, then
        get access." Reuses the same `subscriptions` table and the same
        one-non-terminal-subscription-per-user guard as AUTO, for free.

        `status` starts `PENDING` here too, for the same reason as AUTO:
        the row exists the moment checkout starts, but nothing is actually
        entitled until `CheckoutService`'s Razorpay order is actually paid
        (`payment.captured` -> `handle_manual_payment_captured` below).
        """
        existing = await self._subscriptions.get_active_for_user(user_id)
        if existing is not None:
            raise SubscriptionAlreadyExists()

        subscription = Subscription(
            user_id=user_id,
            plan_id=plan.id,
            provider_subscription_id=None,
            status=SubscriptionStatus.PENDING,
            renewal_mode=RenewalMode.MANUAL,
        )
        await self._subscriptions.create(subscription)
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.created",
            payload={"plan_id": str(plan.id), "status": subscription.status.value, "renewal_mode": "MANUAL"},
        )

        await self._event_publisher.publish(
            SubscriptionCreatedEvent(
                user_id=str(user_id),
                subscription_id=str(subscription.id),
                plan_id=str(plan.id),
                status=subscription.status.value,
                trial_end=None,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=subscription.renewal_mode.value,
            )
        )
        await self._event_publisher.publish(await self._entitlement_event(subscription))
        return subscription

    async def handle_manual_payment_captured(
        self, *, subscription_id: uuid.UUID, payment_id: uuid.UUID, plan_id: uuid.UUID, amount: int, currency: str
    ) -> list[BaseEvent]:
        """Called by `payment_outbox_worker`'s `payment.captured` handler
        whenever the captured payment is linked to a subscription — the
        single entry point for every shape a captured MANUAL payment can
        take: the *first* payment (activation), an ordinary renewal (same
        plan), a scheduled next-cycle plan change landing (renewal charges
        `pending_plan_id`'s amount instead — see `CheckoutService.create_manual_renewal`),
        or an immediate upgrade order (a fresh order for a *different* plan,
        created outside the normal renewal flow — see `CheckoutService._create_immediate_upgrade`).
        `plan_id` (the captured payment's own plan, via `PaymentSucceededEvent.plan_id`)
        is what distinguishes these without needing a separate signal.

        A no-op (not an error) for anything that isn't a PENDING or
        ACTIVE/PAST_DUE MANUAL subscription — an AUTO subscription's
        payments never reach here (they're matched via `subscription.charged`
        -> `record_subscription_charge`, a different webhook entirely, see
        `payment_outbox_worker`), and a stray capture against an already
        CANCELLED/EXPIRED subscription has nothing left to do.
        """
        subscription = await self._subscriptions.get_by_id(subscription_id)
        if subscription is None or subscription.renewal_mode != RenewalMode.MANUAL:
            return []
        if subscription.status == SubscriptionStatus.PENDING:
            if await self._owner_is_restricted(subscription):
                return await self._refuse_activation_for_restricted_owner(subscription, webhook="payment.captured")
            return await self._mark_manual_activated(subscription)
        if subscription.status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE):
            if subscription.pending_plan_id is not None and plan_id == subscription.pending_plan_id:
                # The scheduled next-cycle change landing on an ordinary
                # renewal charge — additive extension, like any renewal,
                # just applying the new plan as part of it.
                return await self._mark_manual_renewed(
                    subscription, payment_id=payment_id, amount=amount, currency=currency,
                    new_plan_id=plan_id, reset_period=False,
                )
            if plan_id != subscription.plan_id:
                # A different plan with no scheduled change pending — only
                # `_create_immediate_upgrade`'s order path does this. Resets
                # the period fresh from now (the confirmed "immediate
                # upgrade forfeits remaining time" decision), not additive.
                return await self._mark_manual_renewed(
                    subscription, payment_id=payment_id, amount=amount, currency=currency,
                    new_plan_id=plan_id, reset_period=True,
                )
            return await self._mark_manual_renewed(
                subscription, payment_id=payment_id, amount=amount, currency=currency,
            )
        return []

    async def _mark_manual_activated(self, subscription: Subscription) -> list[BaseEvent]:
        plan = await self._plans.get_by_id(subscription.plan_id)
        previous_status = subscription.status.value
        period_start = utcnow()
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.current_period_start = period_start
        subscription.current_period_end = add_billing_period(period_start, interval=plan.billing_interval.value)

        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.manual_activated",
            payload={"current_period_end": subscription.current_period_end.isoformat()},
        )
        await self._subscriptions.save(subscription)

        return [
            SubscriptionActivatedEvent(
                user_id=str(subscription.user_id),
                subscription_id=str(subscription.id),
                plan_id=str(subscription.plan_id),
                current_period_end=subscription.current_period_end,
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=subscription.renewal_mode.value,
            ),
            await self._entitlement_event(subscription),
        ]

    async def _mark_manual_renewed(
        self,
        subscription: Subscription,
        *,
        payment_id: uuid.UUID,
        amount: int,
        currency: str,
        new_plan_id: uuid.UUID | None = None,
        reset_period: bool = False,
    ) -> list[BaseEvent]:
        """Covers three shapes of a MANUAL captured payment, unified into
        one method (see `handle_manual_payment_captured`'s docstring for
        which caller passes what):
          - ordinary renewal (`new_plan_id=None`) — additive from the old
            end date, same plan.
          - a scheduled next-cycle change landing (`new_plan_id` set,
            `reset_period=False`) — still additive, just applying the new
            plan as part of the normal renewal.
          - an immediate upgrade (`new_plan_id` set, `reset_period=True`) —
            resets the period fresh from now instead of extending, per the
            confirmed "immediate upgrade forfeits remaining time" decision.

        Additive-from-the-old-end (not from `now()`) is what makes renewing
        early never lose already-paid-for time. `current_period_end` is
        always set once a MANUAL subscription has been activated at least
        once, so it's never None in the additive branch in practice.
        """
        effective_plan_id = new_plan_id or subscription.plan_id
        plan = await self._plans.get_by_id(effective_plan_id)

        base = utcnow() if reset_period else (subscription.current_period_end or utcnow())
        subscription.status = SubscriptionStatus.ACTIVE  # clears PAST_DUE if this arrived during grace
        subscription.grace_until = None
        subscription.current_period_start = base if reset_period else subscription.current_period_end
        subscription.current_period_end = add_billing_period(base, interval=plan.billing_interval.value)
        if new_plan_id is not None:
            subscription.plan_id = new_plan_id
        if subscription.pending_plan_id == new_plan_id:
            subscription.pending_plan_id = None  # consumed, whether it matched or is simply stale

        action = (
            "subscription.manual_upgraded_immediate"
            if reset_period
            else "subscription.manual_plan_changed" if new_plan_id else "subscription.manual_renewed"
        )
        audit_payload = {
            "payment_id": str(payment_id), "amount": amount,
            "current_period_end": subscription.current_period_end.isoformat(),
        }
        if new_plan_id is not None:
            audit_payload["new_plan_id"] = str(new_plan_id)
        await self._audit.record(entity_type="subscription", entity_id=subscription.id, action=action, payload=audit_payload)
        await self._subscriptions.save(subscription)

        return [
            SubscriptionRenewedEvent(
                user_id=str(subscription.user_id),
                subscription_id=str(subscription.id),
                plan_id=str(subscription.plan_id),
                payment_id=str(payment_id),
                amount=amount,
                currency=currency,
                current_period_end=subscription.current_period_end,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                renewal_mode=subscription.renewal_mode.value,
            ),
            await self._entitlement_event(subscription),
        ]

    async def mark_manual_abandoned(self, subscription: Subscription) -> list[BaseEvent]:
        """`subscription_worker`'s sweep for a MANUAL checkout order that was
        created but never paid (see `SubscriptionRepository.list_manual_pending_abandoned`).
        No Razorpay call — there was never a Razorpay Subscription object
        for this row to begin with."""
        plan = await self._plans.get_by_id(subscription.plan_id)
        previous_status = subscription.status.value
        subscription.status = SubscriptionStatus.EXPIRED
        await self._audit.record(
            entity_type="subscription", entity_id=subscription.id, action="subscription.manual_abandoned", payload={}
        )
        await self._subscriptions.save(subscription)

        return [
            SubscriptionExpiredEvent(
                user_id=str(subscription.user_id),
                subscription_id=str(subscription.id),
                plan_id=str(subscription.plan_id),
                expired_at=utcnow(),
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=subscription.renewal_mode.value,
            ),
            await self._entitlement_event(subscription),
        ]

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

    # ------------------------------------------------------------------
    # Sendlo V1.1.3 — account deletion
    # (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.5)
    # ------------------------------------------------------------------
    async def _provider_status(self, provider_subscription_id: str) -> str:
        """Razorpay's authoritative status. Raises ExternalServiceException
        on timeout/5xx — never guesses."""
        data = await self._razorpay.fetch_subscription(provider_subscription_id=provider_subscription_id)
        return str(data.get("status") or "").lower()

    async def cancel_for_account_deletion(
        self, *, user_id: uuid.UUID, phase: str, renewal_before: datetime | None = None
    ) -> dict:
        """Stop every Razorpay AUTO mandate of `user_id`, VERIFIED with the
        provider. `phase`:
          - "renewal_protection": at deletion-request submission (§4.5 rule)
            — only subscriptions whose next charge (`current_period_end`)
            falls before `renewal_before`;
          - "deletion": when the request has entered DELETING — all of them.

        For each subscription: read Razorpay's status first; if it has not
        ended, cancel immediately (`cancel_at_cycle_end=False`) and confirm
        the provider now reports it ended. A timeout or ambiguous response
        is resolved by re-reading the provider; if still unconfirmed this
        RAISES so the caller retries — it never reports success on an
        unverified cancellation. Payments are never touched; no refund is
        issued here (refund policy is a separate, open decision).
        Idempotent: an already-ended provider subscription is a no-op."""
        subscriptions = await self._subscriptions.list_provider_subscriptions_for_user(user_id)
        result = {"provider_subscriptions_found": len(subscriptions), "cancelled": 0, "already_ended": 0,
                  "skipped_not_due": 0}
        for sub in subscriptions:
            if phase == "renewal_protection":
                if sub.status in _TERMINAL and sub.cancelled_at is not None:
                    result["already_ended"] += 1
                    continue
                if renewal_before is None or sub.current_period_end is None or sub.current_period_end >= renewal_before:
                    result["skipped_not_due"] += 1
                    continue

            locally_terminal = sub.status in _TERMINAL
            status, cancelled_now = await self._cancel_at_provider_verified(sub.provider_subscription_id)
            if cancelled_now:
                result["cancelled"] += 1
            else:
                result["already_ended"] += 1
                if locally_terminal:
                    continue  # verified; nothing changed, nothing to record

            events = await self._apply_cancelled(sub, cancelled_at=utcnow())
            await self._audit.record(
                entity_type="subscription",
                entity_id=sub.id,
                action="subscription.account_deletion_cancelled",
                payload={"phase": phase, "provider_status_before": status},
            )
            await self._subscriptions.save(sub)
            for event in events:
                await self._event_publisher.publish(event)
        return result

    async def _cancel_at_provider_verified(self, provider_subscription_id: str) -> tuple[str, bool]:
        """Stop one Razorpay subscription NOW, verified with the provider: returns (provider status before, whether
        this call cancelled it). Already ended -> no call. A timeout or ambiguous answer is resolved by re-reading the
        provider; still unconfirmed -> raises (the caller retries) — never reports an unverified cancellation."""
        status = await self._provider_status(provider_subscription_id)
        if status in _PROVIDER_ENDED:
            return status, False
        try:
            response = await self._razorpay.cancel_subscription(
                provider_subscription_id=provider_subscription_id, cancel_at_cycle_end=False
            )
            confirmed = str(response.get("status") or "").lower() in _PROVIDER_ENDED
        except ExternalServiceException:
            confirmed = False  # ambiguous (timeout / error) — resolve by reading
        if not confirmed and await self._provider_status(provider_subscription_id) not in _PROVIDER_ENDED:
            raise ExternalServiceException("Razorpay subscription cancellation could not be confirmed; will retry")
        return status, True

    async def _owner_is_restricted(self, sub: Subscription) -> bool:
        """H1 (2026-11-25): is the subscription's owner restricted (open deletion request, locked by a manual hard
        delete, or deleted within auth-service's tombstone window)? UNKNOWN raises `RestrictionUnknown`, so the
        webhook row is retried with backoff by `payment_outbox_worker` — never a silent activation."""
        state = await (self._restriction_gate or account_restriction.restriction_gate).state(sub.user_id)
        if state is RestrictionState.UNKNOWN:
            raise RestrictionUnknown(str(sub.user_id))
        return state is RestrictionState.RESTRICTED

    async def _refuse_activation_for_restricted_owner(self, sub: Subscription, *, webhook: str) -> list[BaseEvent]:
        """H1: a webhook would activate a subscription for a restricted owner — typically a checkout opened with a
        pre-lock token and paid after the deletion's `subscription-cancel` step. It is NOT activated: an AUTO mandate
        is cancelled at Razorpay (verified) and the row ends CANCELLED; a MANUAL row (no mandate) ends CANCELLED
        locally. Payments already captured stay recorded (they are never deleted; refunds are a separate decision).
        A row that never gave access (PENDING) emits no downstream event; one that did (TRIAL) emits the usual
        cancellation so entitlements are withdrawn."""
        previous_status = sub.status
        provider_status_before = None
        if sub.provider_subscription_id:
            provider_status_before, _ = await self._cancel_at_provider_verified(sub.provider_subscription_id)
        events = await self._apply_cancelled(sub, cancelled_at=utcnow())
        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.activation_refused_account_restricted",
            payload={"webhook": webhook, "previous_status": previous_status.value,
                     "provider_status_before": provider_status_before},
        )
        await self._subscriptions.save(sub)
        return [] if previous_status == SubscriptionStatus.PENDING else events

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
        plan = await self._plans.get_by_id(sub.plan_id)
        previous_status = sub.status.value
        cancel_at_period_end = sub.cancel_at_period_end
        sub.status = SubscriptionStatus.CANCELLED
        sub.cancelled_at = cancelled_at
        sub.grace_until = None  # a terminal row shouldn't carry a stale grace deadline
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
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=sub.renewal_mode.value,
            ),
            await self._entitlement_event(sub),
        ]

    # ------------------------------------------------------------------
    # Plan change (Payment Service 2.0, Phase 5) — upgrade or downgrade.
    # Deferred-to-next-cycle covers both directions and both renewal
    # modes; immediate is upgrade-only (validated by CheckoutService
    # before either of these is reached) and is composed entirely from
    # already-existing primitives — see the plan's Phase 5 for why no new,
    # unverified Razorpay proration/plan-update API is needed at all.
    # ------------------------------------------------------------------
    async def request_plan_change(self, *, user_id: uuid.UUID, new_plan: Plan) -> Subscription:
        """Schedules `new_plan` effective at the next billing cycle.
        MANUAL: consulted by `CheckoutService.create_manual_renewal` for
        the next renewal order's amount, then applied on capture (see
        `handle_manual_payment_captured`). AUTO: applied by
        `subscription_worker`'s `list_auto_plan_change_due` sweep once the
        current period actually ends (`apply_auto_plan_change`, below)."""
        subscription = await self.get_current_subscription(user_id=user_id)
        if new_plan.id == subscription.plan_id:
            raise PlanChangeNotAllowed("Already on this plan")

        subscription.pending_plan_id = new_plan.id
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.plan_change_scheduled",
            payload={"new_plan_id": str(new_plan.id)},
        )
        await self._subscriptions.save(subscription)
        return subscription

    async def apply_auto_plan_change(self, subscription: Subscription) -> list[BaseEvent]:
        """`subscription_worker`'s sweep for an AUTO subscription whose
        scheduled plan change is now due (period has ended): cancels the
        old Razorpay subscription for real, then creates a new one for the
        pending plan — the exact same two primitives an immediate upgrade
        composes synchronously, just fired here once the deferral window
        has actually elapsed.

        `create_subscription` publishes its own events synchronously (see
        its own docstring) — this method's return value is only the
        cancellation side's events; the new subscription's events already
        went out from inside the nested `create_subscription` call.
        """
        new_plan_id = subscription.pending_plan_id
        user_id = subscription.user_id

        await self._razorpay.cancel_subscription(
            provider_subscription_id=subscription.provider_subscription_id, cancel_at_cycle_end=False
        )
        cancel_events = await self._apply_cancelled(subscription, cancelled_at=utcnow())
        subscription.pending_plan_id = None
        await self._subscriptions.save(subscription)

        new_plan = await self._plans.get_by_id(new_plan_id)
        await self.create_subscription(user_id=user_id, plan=new_plan)
        return cancel_events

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
        if await self._owner_is_restricted(sub):
            return await self._refuse_activation_for_restricted_owner(sub, webhook="subscription.authenticated")

        previous_status = sub.status.value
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
            plan = await self._plans.get_by_id(sub.plan_id)
            sub.status = SubscriptionStatus.ACTIVE
            events.append(
                SubscriptionActivatedEvent(
                    user_id=str(sub.user_id),
                    subscription_id=str(sub.id),
                    plan_id=str(sub.plan_id),
                    current_period_end=sub.current_period_end,
                    previous_status=previous_status,
                    plan_name=plan.name,
                    billing_interval=plan.billing_interval.value,
                    amount=plan.amount,
                    currency=plan.currency,
                    renewal_mode=sub.renewal_mode.value,
                )
            )

        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.authenticated",
            payload={"status": sub.status.value},
        )
        await self._subscriptions.save(sub)
        events.append(await self._entitlement_event(sub))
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
        if sub.status in _TERMINAL:
            # H1 (2026-11-25): a late `subscription.activated` (webhooks can arrive out of order, e.g. after the
            # account-deletion cancellation) must never bring a CANCELLED/EXPIRED row back to life.
            await self._audit.record(
                entity_type="subscription", entity_id=sub.id, action="subscription.activation_ignored_terminal",
                payload={"status": sub.status.value},
            )
            return []
        if await self._owner_is_restricted(sub):
            return await self._refuse_activation_for_restricted_owner(sub, webhook="subscription.activated")

        plan = await self._plans.get_by_id(sub.plan_id)
        previous_status = sub.status.value
        was_trial = sub.status == SubscriptionStatus.TRIAL
        sub.status = SubscriptionStatus.ACTIVE
        sub.grace_until = None  # clears a PAST_DUE grace window this reactivation resolves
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
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=sub.renewal_mode.value,
            )
        )

        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.activated",
            payload={"status": sub.status.value},
        )
        await self._subscriptions.save(sub)
        events.append(await self._entitlement_event(sub))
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

        plan = await self._plans.get_by_id(sub.plan_id)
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
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                renewal_mode=sub.renewal_mode.value,
            ),
            await self._entitlement_event(sub),
        ]

    async def mark_past_due(self, *, provider_subscription_id: str) -> list[BaseEvent]:
        """Razorpay's `subscription.pending` webhook: a renewal charge
        attempt failed; Razorpay will retry a few times before halting.
        Publishes the entitlement snapshot and (Unified Notifications)
        `subscription.past_due`, so the user can be told the renewal is
        unpaid. A repeat `subscription.pending` for a row already
        `PAST_DUE` publishes nothing.

        Sets `grace_until` here too (Phase 4), even though AUTO's own
        `PAST_DUE` -> `EXPIRED` transition stays webhook-driven, not swept
        locally (see `SubscriptionRepository.list_manual_grace_expired`) —
        this is what lets `_entitlement_event` extend AUTO's access through
        the grace window using the same field/logic MANUAL uses, rather
        than a second, AUTO-specific grace computation.
        """
        sub = await self._get_by_provider_subscription_id_or_raise(provider_subscription_id)
        if sub.status == SubscriptionStatus.PAST_DUE:
            return []

        previous_status = sub.status.value
        sub.status = SubscriptionStatus.PAST_DUE
        if sub.current_period_end is not None:
            sub.grace_until = sub.current_period_end + timedelta(days=self._settings.subscription_grace_period_days)
        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.pending",
            payload={"status": sub.status.value},
        )
        await self._subscriptions.save(sub)
        # Entitlement first, as before `subscription.past_due` existed: the access snapshot is never held back
        # by the notification event.
        return [await self._entitlement_event(sub), *await self._past_due_events(sub, previous_status=previous_status)]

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

        plan = await self._plans.get_by_id(sub.plan_id)
        previous_status = sub.status.value
        sub.status = SubscriptionStatus.EXPIRED
        sub.grace_until = None  # a terminal row shouldn't carry a stale grace deadline
        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.expired",
            payload={"expired_at": expired_at.isoformat()},
        )
        await self._subscriptions.save(sub)
        return [
            SubscriptionExpiredEvent(
                user_id=str(sub.user_id),
                subscription_id=str(sub.id),
                plan_id=str(sub.plan_id),
                expired_at=expired_at,
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=sub.renewal_mode.value,
            ),
            await self._entitlement_event(sub),
        ]

    async def _get_by_provider_subscription_id_or_raise(self, provider_subscription_id: str) -> Subscription:
        sub = await self._subscriptions.get_by_provider_subscription_id(provider_subscription_id)
        if sub is None:
            raise SubscriptionNotFound(
                f"No local subscription found for provider_subscription_id={provider_subscription_id!r}"
            )
        return sub

    async def _entitlement_event(self, sub: Subscription) -> EntitlementChangedEvent:
        # `plan_id` is NOT NULL, FK-enforced — this always finds a row.
        # Payment Service 2.0.2: the watermark config travels on this event
        # so instagram-service's watermark_cache_consumer never needs a
        # synchronous call back to payment-service on the DM-send path.
        plan = await self._plans.get_by_id(sub.plan_id)
        watermark_data = plan.features.get("branding", {}).get("watermark")
        watermark = WatermarkConfig.model_validate(watermark_data) if watermark_data else None

        active = sub.status in (SubscriptionStatus.TRIAL, SubscriptionStatus.ACTIVE) or (
            # A charge failing (or a MANUAL renewal being late) doesn't cut
            # access off instantly — only once the grace window genuinely
            # elapses. Applies uniformly to AUTO and MANUAL, since both set
            # `grace_until` on entering PAST_DUE (see `mark_past_due` /
            # `enter_manual_grace`) even though only MANUAL's row eventually
            # gets locally force-expired by a sweep — AUTO's row stays
            # webhook-driven either way. Fails CLOSED (not entitled) if
            # `grace_until` is unset — should be unreachable in practice
            # (`mark_past_due`/`enter_manual_grace` always set it), but an
            # unknown deadline defaulting to "active forever" would be the
            # wrong direction to fail in.
            sub.status == SubscriptionStatus.PAST_DUE
            and sub.grace_until is not None
            and sub.grace_until > utcnow()
        )
        trial = sub.status == SubscriptionStatus.TRIAL
        effective_until = sub.trial_end if trial else (sub.grace_until or sub.current_period_end)
        # Usage & Limits Tracking, Phase 3 / Admin Control Plane project:
        # the override, if any, is what makes this an *effective* limits
        # snapshot rather than a raw copy of Plan.limits - this is one of
        # the two places a user-level entitlement override actually takes
        # effect (the other being `republish_entitlement_for_user`'s
        # free-tier branch, below). `override=None` (no repo wired, or no
        # row exists for this user) means "effective == plan defaults,"
        # never "unlimited" or "no limits published."
        override_row = (
            await self._entitlement_overrides.get_by_user_id(sub.user_id)
            if self._entitlement_overrides is not None
            else None
        )
        limits = compute_effective_limits(
            plan_limits=plan.limits, override=override_row.limits_override if override_row else None
        )
        # Follow Gate / Phase 2: same override-merge treatment as limits
        # above, just a deep merge instead of shallow (see
        # compute_effective_features's own docstring for why) - this is
        # what makes SubscriptionEntitlementOverride.features_override
        # actually take effect, generically, not just for Follow Gate.
        features = compute_effective_features(
            plan_features=plan.features, override=override_row.features_override if override_row else None
        )
        return EntitlementChangedEvent(
            user_id=str(sub.user_id),
            subscription_id=str(sub.id),
            plan_id=str(sub.plan_id),
            subscription_active=active,
            trial=trial,
            effective_until=effective_until,
            watermark=watermark,
            limits=limits,
            features=features,
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
        )

    async def republish_entitlement(self, subscription_id: uuid.UUID) -> None:
        """Usage & Limits Tracking, Phase 3: re-publish `entitlement.changed`
        for a subscription with no other state actually transitioning —
        the caller for this is `EntitlementOverrideService`, right after
        setting/removing an override. Every other `_entitlement_event` call
        site rides along with a real status/period change already
        happening; an override edit is the one case where the entitlement
        genuinely changed but nothing else on the `Subscription` row did,
        so without this the new effective limits would only reach Redis at
        the next unrelated transition (the next renewal, cancellation,
        etc.) — silently stale in the meantime.
        """
        sub = await self._subscriptions.get_by_id(subscription_id)
        if sub is None:
            raise SubscriptionNotFound()
        await self._event_publisher.publish(await self._entitlement_event(sub))

    async def republish_entitlement_for_user(self, user_id: uuid.UUID) -> None:
        """Admin Control Plane project — the user-keyed counterpart to
        `republish_entitlement`, and the fix for the free-tier propagation
        gap documented in `docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`
        §8a: `EntitlementOverrideService` calls this, unconditionally, on
        every override set/delete, REGARDLESS of whether `user_id` has a
        `Subscription` row. Without this, an override written for a
        never-subscribed (true free-tier) user would sit in the database
        correctly but no consumer would ever see it — `entitlement.changed`
        today only fires on a subscription lifecycle transition, and a
        user with no subscription never has one.

        If the user has a non-terminal subscription, this is exactly
        `republish_entitlement` (delegates to the same `_entitlement_event`
        construction). If not, synthesizes an `EntitlementChangedEvent`
        from the free-tier defaults (`Settings.free_tier_limits`/
        `free_tier_features` — the same fallback `BillingService.get_current_plan`
        uses) merged with the override, publishing with
        `subscription_id=None`/`plan_id=None`/`subscription_active=False` —
        fields the event schema already supports (`EntitlementChangedEvent`
        was deliberately designed to allow "entitlements from a source
        other than a subscription"). Consumers need no changes: they
        already treat `subscription_active=False` as their free-tier
        signal for a cancelled/expired subscription, and don't read
        `subscription_id` at all (`capability_cache_consumer.py`'s
        `handle_entitlement_changed` only reads `plan_id`/`limits`/
        `features`/`period_start`/`period_end`/`subscription_active`).
        """
        sub = await self._subscriptions.get_active_for_user(user_id)
        if sub is not None:
            await self._event_publisher.publish(await self._entitlement_event(sub))
            return

        override_row = (
            await self._entitlement_overrides.get_by_user_id(user_id)
            if self._entitlement_overrides is not None
            else None
        )
        # Super Admin Control Plane project (Free Plan §6c): the base
        # layer is now the canonical Free `Plan` row (`slug="free"`), not
        # `self._settings.free_tier_limits`/`features` directly -
        # `settings.free_tier_*` remains only as a disaster-recovery
        # fallback for the extreme bootstrap case where the seeding
        # migration hasn't run yet. Mirrors `BillingService.get_current_plan`'s
        # identical change so the two never disagree.
        free_plan = await self._plans.get_by_slug(FREE_PLAN_SLUG)
        base_limits = free_plan.limits if free_plan is not None else self._settings.free_tier_limits
        base_features = free_plan.features if free_plan is not None else self._settings.free_tier_features
        limits = compute_effective_limits(
            plan_limits=base_limits,
            override=override_row.limits_override if override_row else None,
        )
        features = compute_effective_features(
            plan_features=base_features,
            override=override_row.features_override if override_row else None,
        )
        watermark_data = base_features.get("branding", {}).get("watermark")
        watermark = WatermarkConfig.model_validate(watermark_data) if watermark_data else None

        await self._event_publisher.publish(
            EntitlementChangedEvent(
                user_id=str(user_id),
                subscription_id=None,
                plan_id=str(free_plan.id) if free_plan is not None else None,
                subscription_active=False,
                trial=False,
                effective_until=None,
                watermark=watermark,
                limits=limits,
                features=features,
                period_start=None,
                period_end=None,
            )
        )

    # ------------------------------------------------------------------
    # Admin-initiated assignment (Usage & Limits Tracking, Phase 3) — the
    # "Enterprise can be manually assigned" path. Deliberately separate
    # from `create_subscription`: no Razorpay involvement at all (a
    # negotiated deal is invoiced outside Razorpay), immediately ACTIVE
    # (no PENDING-until-webhook step, since there is no webhook), and
    # MANUAL renewal (Sendlo, not a payment gateway, is the sole authority
    # over this row's lifecycle). Reuses the exact same
    # one-non-terminal-subscription-per-user guard `create_subscription`
    # already enforces — an Enterprise assignment for a user who already
    # has a subscription must go through cancelling that one first, same
    # as any other plan change would.
    # ------------------------------------------------------------------
    async def admin_assign_plan(
        self, *, user_id: uuid.UUID, plan: Plan, admin_user_id: str
    ) -> Subscription:
        existing = await self._subscriptions.get_active_for_user(user_id)
        if existing is not None:
            raise SubscriptionAlreadyExists()

        now = utcnow()
        period_end = add_billing_period(now, interval=plan.billing_interval.value)
        subscription = Subscription(
            user_id=user_id,
            plan_id=plan.id,
            provider_subscription_id=None,
            status=SubscriptionStatus.ACTIVE,
            renewal_mode=RenewalMode.MANUAL,
            current_period_start=now,
            current_period_end=period_end,
        )
        await self._subscriptions.create(subscription)
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.admin_assigned",
            payload={"plan_id": str(plan.id), "admin_user_id": admin_user_id, "user_id": str(user_id)},
        )

        await self._event_publisher.publish(
            SubscriptionCreatedEvent(
                user_id=str(user_id),
                subscription_id=str(subscription.id),
                plan_id=str(plan.id),
                status=subscription.status.value,
                trial_end=None,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=subscription.renewal_mode.value,
            )
        )
        await self._event_publisher.publish(await self._entitlement_event(subscription))
        return subscription

    async def admin_cancel_and_refund(
        self, *, subscription_id: uuid.UUID, admin_user_id: str, refund: bool, reason: str | None = None
    ) -> Subscription:
        """Admin Cancel + Refund: the deferred admin-panel capability
        `internal_subscription.py`'s own docstring flagged as MVP-deferred.
        Admin-scoped (no creator-ownership check, same as `admin_assign_plan`
        above) and always cancels IMMEDIATELY - there is no
        `cancel_at_period_end` option here, unlike the creator-facing
        `cancel_subscription`.

        Only calls Razorpay's cancel-subscription API when this row actually
        has one (`provider_subscription_id is not None`, i.e. AUTO renewal
        mode) - an admin-assigned Enterprise subscription is MANUAL with no
        Razorpay subscription object, same "Sendlo is the sole authority for
        MANUAL rows, no Razorpay call" reasoning `enter_manual_grace`/
        `mark_manual_abandoned` already apply elsewhere in this file.

        Writes its own single audit entry (mirrors `admin_assign_plan`'s own
        shape) rather than going through `_apply_cancelled` (which would add
        a second, redundant `subscription.cancelled` entry) - one admin
        action, one audit record, with the admin-specific context
        (`admin_user_id`, `refund`, `reason`) `_apply_cancelled` has no way
        to carry.
        """
        sub = await self._subscriptions.get_by_id(subscription_id)
        if sub is None:
            raise SubscriptionNotFound(f"No subscription found for id={subscription_id!r}")
        if sub.status in _TERMINAL:
            raise SubscriptionAlreadyTerminal()

        if sub.provider_subscription_id is not None:
            await self._razorpay.cancel_subscription(
                provider_subscription_id=sub.provider_subscription_id, cancel_at_cycle_end=False
            )

        plan = await self._plans.get_by_id(sub.plan_id)
        cancelled_at = utcnow()
        previous_status = sub.status.value
        cancel_at_period_end = sub.cancel_at_period_end
        sub.status = SubscriptionStatus.CANCELLED
        sub.cancelled_at = cancelled_at
        sub.grace_until = None

        refund_initiated = False
        refunded_payment_id: uuid.UUID | None = None
        if refund and self._payments is not None:
            payment = await self._payments.get_latest_captured_for_subscription(sub.id)
            if payment is not None:
                await self._razorpay.create_refund(provider_payment_id=payment.provider_payment_id)
                refund_initiated = True
                refunded_payment_id = payment.id
            # No captured payment at all: not an error, nothing to refund -
            # cancellation still proceeds. The refund's actual completion is
            # confirmed later by the existing `refund.processed` webhook ->
            # `PaymentService.record_refunded`, not by this call.

        await self._audit.record(
            entity_type="subscription",
            entity_id=sub.id,
            action="subscription.admin_cancelled",
            payload={
                "admin_user_id": admin_user_id,
                "reason": reason,
                "refund_requested": refund,
                "refund_initiated": refund_initiated,
                "refunded_payment_id": str(refunded_payment_id) if refunded_payment_id else None,
            },
        )
        await self._subscriptions.save(sub)

        await self._event_publisher.publish(
            SubscriptionCancelledEvent(
                user_id=str(sub.user_id),
                subscription_id=str(sub.id),
                plan_id=str(sub.plan_id),
                cancelled_at=cancelled_at,
                cancel_at_period_end=cancel_at_period_end,
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=sub.renewal_mode.value,
            )
        )
        await self._event_publisher.publish(await self._entitlement_event(sub))
        return sub

    # ------------------------------------------------------------------
    # Grace period (Payment Service 2.0, Phase 4) — see
    # `SubscriptionRepository.list_manual_active_period_ended`/
    # `list_manual_grace_expired` for why the row-status-flipping sweep is
    # MANUAL-only while `grace_until`/entitlement apply to both modes.
    # ------------------------------------------------------------------
    async def enter_manual_grace(self, subscription: Subscription) -> list[BaseEvent]:
        """`subscription_worker`'s sweep for a MANUAL subscription whose
        `current_period_end` has passed while still `ACTIVE` — enters the
        grace window rather than expiring immediately."""
        previous_status = subscription.status.value
        subscription.status = SubscriptionStatus.PAST_DUE
        subscription.grace_until = subscription.current_period_end + timedelta(
            days=self._settings.subscription_grace_period_days
        )
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.manual_grace_started",
            payload={"grace_until": subscription.grace_until.isoformat()},
        )
        await self._subscriptions.save(subscription)
        return [
            await self._entitlement_event(subscription),
            *await self._past_due_events(subscription, previous_status=previous_status),
        ]

    async def _past_due_events(self, sub: Subscription, *, previous_status: str) -> list[SubscriptionPastDueEvent]:
        """Unified Notifications: the user-facing "renewal unpaid" fact for one transition into `PAST_DUE`
        (`mark_past_due` for AUTO, `enter_manual_grace` for MANUAL). Built after the row is saved, so
        `grace_until` is the same deadline the entitlement snapshot uses.

        None for a subscription the owner already set to end at period end: they chose not to renew, so
        "payment due" would be wrong (it can still reach PAST_DUE, e.g. a charge attempted before the
        period-end cancellation sweep ran, or that sweep failing for the row)."""
        if sub.cancel_at_period_end:
            return []
        plan = await self._plans.get_by_id(sub.plan_id)  # NOT NULL, FK-enforced: see `_entitlement_event`
        return [SubscriptionPastDueEvent(
            user_id=str(sub.user_id),
            subscription_id=str(sub.id),
            plan_id=str(sub.plan_id),
            previous_status=previous_status,
            current_period_end=sub.current_period_end,
            grace_until=sub.grace_until,
            plan_name=plan.name,
            billing_interval=plan.billing_interval.value,
            amount=plan.amount,
            currency=plan.currency,
            renewal_mode=sub.renewal_mode.value,
        )]

    async def mark_manual_expired_after_grace(self, subscription: Subscription) -> list[BaseEvent]:
        """`subscription_worker`'s sweep for a MANUAL subscription whose
        `grace_until` deadline has passed with no renewal payment — Sendlo
        is the sole authority for this transition (no external provider
        will ever confirm it)."""
        plan = await self._plans.get_by_id(subscription.plan_id)
        previous_status = subscription.status.value
        subscription.status = SubscriptionStatus.EXPIRED
        subscription.grace_until = None
        await self._audit.record(
            entity_type="subscription", entity_id=subscription.id, action="subscription.manual_grace_expired", payload={}
        )
        await self._subscriptions.save(subscription)
        return [
            SubscriptionExpiredEvent(
                user_id=str(subscription.user_id),
                subscription_id=str(subscription.id),
                plan_id=str(subscription.plan_id),
                expired_at=utcnow(),
                previous_status=previous_status,
                plan_name=plan.name,
                billing_interval=plan.billing_interval.value,
                amount=plan.amount,
                currency=plan.currency,
                renewal_mode=subscription.renewal_mode.value,
            ),
            await self._entitlement_event(subscription),
        ]

    # ------------------------------------------------------------------
    # Hard delete (Super Admin Control Plane project, Part C2) — distinct
    # from `admin_cancel_and_refund` (a state transition; the row and its
    # payment history remain). This physically removes the row, and is
    # deliberately narrow:
    #
    #   1. Must already be CANCELLED/EXPIRED — a live/PAST_DUE subscription
    #      must be cancelled first, same "don't hard-delete something still
    #      in use" principle as `AdminPlanService.delete_plan`.
    #   2. Blocked (409) if ANY `Payment` row references it — mirrors that
    #      same plan-delete precedent exactly (reference-protection, not a
    #      cascade). Local DB deletion never implies deleting the
    #      Razorpay-side object; by the time a subscription reaches
    #      CANCELLED/EXPIRED, Razorpay's own webhook has already confirmed
    #      the provider-side state independently of this action.
    # ------------------------------------------------------------------
    async def hard_delete_subscription(self, *, subscription_id: uuid.UUID, admin_user_id: str) -> None:
        subscription = await self._subscriptions.get_by_id(subscription_id)
        if subscription is None:
            raise SubscriptionNotFound()
        if subscription.status not in _TERMINAL:
            raise ConflictException(
                f"Cannot hard-delete a subscription with status '{subscription.status.value}'. "
                "Cancel it first — only CANCELLED/EXPIRED subscriptions can be hard-deleted."
            )

        referenced = await self._subscriptions.list_ids_referenced_by_payments([subscription_id])
        if subscription_id in referenced:
            raise ConflictException(
                "Cannot hard-delete this subscription: referenced by payment history. "
                "Financial records must be retained — the subscription row stays as their billing context."
            )

        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.hard_deleted",
            payload={
                "admin_user_id": admin_user_id,
                "plan_id": str(subscription.plan_id),
                "status": subscription.status.value,
                "provider_subscription_id": subscription.provider_subscription_id,
            },
        )
        await self._subscriptions.delete_by_ids([subscription_id])
