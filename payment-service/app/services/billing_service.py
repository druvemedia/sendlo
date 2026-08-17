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
from app.models.plan import FREE_PLAN_SLUG
from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.billing import BillingStatusResponse
from app.schemas.plan import CurrentPlanResponse, PlanResponse
from app.services.effective_limits import compute_effective_features, compute_effective_limits


class BillingService:
    def __init__(
        self,
        *,
        subscription_repo: SubscriptionRepository,
        plan_repo: PlanRepository,
        entitlement_override_repo: EntitlementOverrideRepository | None = None,
    ) -> None:
        self._subscriptions = subscription_repo
        self._plans = plan_repo
        self._entitlement_overrides = entitlement_override_repo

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
        # Admin Control Plane project (L6 fix): the override lookup and
        # both merges (limits AND features — features previously fell
        # through unmerged here, see
        # docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §3/§8a) now run
        # for BOTH branches, subscribed or free-tier, since an admin
        # override is user-keyed and applies regardless of subscription
        # state (`SubscriptionEntitlementOverride.user_id`, generalized
        # from the previous subscription-keyed design).
        override_row = (
            await self._entitlement_overrides.get_by_user_id(user_id)
            if self._entitlement_overrides is not None
            else None
        )

        subscription = await self._subscriptions.get_active_for_user(user_id)
        if subscription is None:
            # Super Admin Control Plane project (Free Plan §6c): the base
            # layer is now the canonical Free `Plan` row (`slug="free"`),
            # not `settings.free_tier_limits`/`features` directly - so an
            # admin edit to the Free plan is reflected here immediately,
            # not just for automation-service/instagram-service's Redis
            # enforcement path. `settings.free_tier_*` remains only as a
            # disaster-recovery fallback for the extreme bootstrap case
            # where the seeding migration hasn't run yet.
            free_plan = await self._plans.get_by_slug(FREE_PLAN_SLUG)
            base_limits = free_plan.limits if free_plan is not None else settings.free_tier_limits
            base_features = free_plan.features if free_plan is not None else settings.free_tier_features
            limits = compute_effective_limits(
                plan_limits=base_limits,
                override=override_row.limits_override if override_row else None,
            )
            features = compute_effective_features(
                plan_features=base_features,
                override=override_row.features_override if override_row else None,
            )
            plan_response = PlanResponse.model_validate(free_plan) if free_plan is not None else None
            return CurrentPlanResponse(plan=plan_response, limits=limits, features=features)

        plan = await self._plans.get_by_id(subscription.plan_id)
        # Usage & Limits Tracking, Phase 2/3: same effective-limits/features
        # merge the entitlement event uses (`SubscriptionService._entitlement_event`),
        # so the billing portal never shows a different number than what's
        # actually enforced.
        limits = compute_effective_limits(
            plan_limits=plan.limits, override=override_row.limits_override if override_row else None
        )
        features = compute_effective_features(
            plan_features=plan.features, override=override_row.features_override if override_row else None
        )
        return CurrentPlanResponse(plan=PlanResponse.model_validate(plan), limits=limits, features=features)
