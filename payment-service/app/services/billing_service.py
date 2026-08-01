"""Read composition for the billing portal (`GET /billing/status`,
`GET /plans/current`) — Payment Service 2.0, Phase 3. Pure reads over
`Subscription`/`Plan` rows that already exist; writes nothing, no Razorpay
calls. Deliberately simpler than the original plan's cross-service usage
tracking: this only exposes what a plan *allows* (data payment-service
already owns); usage *counts* are composed by the frontend from
automation-service's/instagram-service's own existing endpoints.
"""

import uuid

from app.core.config import Settings
from app.models.enums import SubscriptionStatus
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.billing import BillingStatusResponse
from app.schemas.plan import CurrentPlanResponse, PlanResponse

_FREE_PLAN_NAME = "Free"


class BillingService:
    def __init__(self, *, subscription_repo: SubscriptionRepository, plan_repo: PlanRepository) -> None:
        self._subscriptions = subscription_repo
        self._plans = plan_repo

    async def get_status(self, *, user_id: uuid.UUID) -> BillingStatusResponse:
        subscription = await self._subscriptions.get_active_for_user(user_id)
        if subscription is None:
            return BillingStatusResponse(
                payment_pending=False, subscription_status="NONE", renewal_mode=None, next_billing=None, plan=None
            )

        # `subscriptions.plan_id` is a NOT NULL, FK-enforced column — a
        # Subscription row is never left pointing at a nonexistent Plan.
        plan = await self._plans.get_by_id(subscription.plan_id)
        return BillingStatusResponse(
            # A subscription is only ever PENDING while its checkout hasn't
            # been confirmed yet (AUTO: mandate not authenticated; MANUAL:
            # order not captured) — a real "something is in flight" signal,
            # not derived from a separate Payment-table lookup.
            payment_pending=subscription.status == SubscriptionStatus.PENDING,
            subscription_status=subscription.status.value,
            renewal_mode=subscription.renewal_mode.value,
            next_billing=subscription.current_period_end,
            plan=PlanResponse.model_validate(plan),
        )

    async def get_current_plan(self, *, user_id: uuid.UUID, settings: Settings) -> CurrentPlanResponse:
        subscription = await self._subscriptions.get_active_for_user(user_id)
        if subscription is None:
            return CurrentPlanResponse(
                plan=_FREE_PLAN_NAME, limits=settings.free_tier_limits, features=settings.free_tier_features
            )

        plan = await self._plans.get_by_id(subscription.plan_id)
        return CurrentPlanResponse(plan=plan.name, limits=plan.limits, features=plan.features)
