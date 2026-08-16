"""Usage & Limits Tracking, Phase 3 / Admin Control Plane project:
admin-facing mutation of a single user's entitlement override. This is the
ONLY write path to `subscription_entitlement_overrides` — deliberately
separate from `AdminPlanService` (which edits `Plan` rows, shared across
every subscriber of that plan): setting an override here never touches the
underlying `Plan`, and removing one falls back to exactly the plan's (or
free-tier's) own defaults with nothing left behind
(`EntitlementOverrideRepository.delete` removes the row rather than
zeroing its JSON columns).

User-keyed (generalized from subscription-keyed — see the model's own
docstring and docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §8a): an
override applies to a user regardless of their current plan or even
whether they have a subscription at all. There is deliberately no
"subscription must exist" check here anymore.

Every mutation re-publishes `entitlement.changed` via
`SubscriptionService.republish_entitlement_for_user`, unconditionally —
including for a user with no subscription — so the new *effective* limits
reach Redis immediately, and so a free-tier override doesn't sit as dead
database state (see that method's own docstring for why this is required,
not optional).
"""

import uuid

from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.feature_repository import FeatureRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.feature_validation import find_unknown_feature_paths
from app.services.subscription_service import SubscriptionService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.usage import is_known_metric


def _validate_limits_override_keys(limits_override: dict) -> None:
    """Same registry check `AdminPlanService` applies to `Plan.limits` —
    an override key nothing downstream understands is exactly as
    unenforceable as an unknown key on the plan itself."""
    unknown = [key for key in limits_override if not is_known_metric(key)]
    if unknown:
        raise ValidationException(f"Unknown usage metric key(s) in limits_override: {sorted(unknown)}")


class EntitlementOverrideService:
    def __init__(
        self,
        *,
        override_repo: EntitlementOverrideRepository,
        subscription_repo: SubscriptionRepository,
        subscription_service: SubscriptionService,
        feature_repo: FeatureRepository,
    ) -> None:
        self._overrides = override_repo
        self._subscriptions = subscription_repo
        self._subscription_service = subscription_service
        self._features = feature_repo

    async def _validate_features_override_keys(self, features_override: dict) -> None:
        known_keys = await self._features.list_active_keys()
        unknown = find_unknown_feature_paths(features_override, known_keys=known_keys)
        if unknown:
            raise ValidationException(f"Unknown feature key(s) in features_override: {sorted(unknown)}")

    def _to_dict(self, override) -> dict:
        return {
            "user_id": str(override.user_id),
            "subscription_id": str(override.subscription_id) if override.subscription_id else None,
            "limits_override": override.limits_override,
            "features_override": override.features_override,
            "note": override.note,
            "created_by_admin_id": override.created_by_admin_id,
            "updated_at": override.updated_at,
        }

    async def get_override(self, *, user_id: uuid.UUID) -> dict | None:
        override = await self._overrides.get_by_user_id(user_id)
        if override is None:
            return None
        return self._to_dict(override)

    async def set_override(
        self,
        *,
        user_id: uuid.UUID,
        admin_user_id: str,
        limits_override: dict,
        features_override: dict,
        note: str | None,
    ) -> dict:
        _validate_limits_override_keys(limits_override)
        await self._validate_features_override_keys(features_override)

        # Denormalized audit context only (model docstring) — not required
        # to exist; a free-tier user with no subscription is a fully valid
        # override target.
        current_subscription = await self._subscriptions.get_active_for_user(user_id)

        override = await self._overrides.upsert(
            user_id=user_id,
            subscription_id=current_subscription.id if current_subscription else None,
            limits_override=limits_override,
            features_override=features_override,
            note=note,
            created_by_admin_id=admin_user_id,
        )
        # Changing an override must never modify the underlying Plan row —
        # `upsert` above only ever touches `subscription_entitlement_overrides`.
        await self._subscription_service.republish_entitlement_for_user(user_id)
        return self._to_dict(override)

    async def delete_override(self, *, user_id: uuid.UUID) -> bool:
        deleted = await self._overrides.delete(user_id)
        if deleted:
            # Falls back to the plan's/free-tier's own defaults on the very
            # next publish — same republish call as set_override, so
            # removal is just as immediately effective as setting one was.
            await self._subscription_service.republish_entitlement_for_user(user_id)
        return deleted
