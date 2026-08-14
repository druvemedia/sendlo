"""Usage & Limits Tracking, Phase 3: admin-facing mutation of a single
subscription's entitlement override. This is the ONLY write path to
`subscription_entitlement_overrides` — deliberately separate from
`AdminPlanService` (which edits `Plan` rows, shared across every
subscriber of that plan): setting an override here never touches the
underlying `Plan`, and removing one falls back to exactly the plan's own
defaults with nothing left behind (`EntitlementOverrideRepository.delete`
removes the row rather than zeroing its JSON columns).

Every mutation re-publishes `entitlement.changed` via
`SubscriptionService.republish_entitlement` so the new *effective* limits
reach Redis immediately — the override wouldn't do anything until the next
unrelated subscription transition otherwise (see that method's docstring).
"""

import uuid

from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.subscription_service import SubscriptionService
from sendlo_shared.exceptions import NotFoundException, ValidationException
from sendlo_shared.feature_registry import find_unknown_feature_paths
from sendlo_shared.usage import is_known_metric


def _validate_limits_override_keys(limits_override: dict) -> None:
    """Same registry check `AdminPlanService` applies to `Plan.limits` —
    an override key nothing downstream understands is exactly as
    unenforceable as an unknown key on the plan itself."""
    unknown = [key for key in limits_override if not is_known_metric(key)]
    if unknown:
        raise ValidationException(f"Unknown usage metric key(s) in limits_override: {sorted(unknown)}")


def _validate_features_override_keys(features_override: dict) -> None:
    """`features_override` counterpart — same reasoning as
    `_validate_limits_override_keys`, one level down."""
    unknown = find_unknown_feature_paths(features_override)
    if unknown:
        raise ValidationException(f"Unknown feature key(s) in features_override: {sorted(unknown)}")


class EntitlementOverrideService:
    def __init__(
        self,
        *,
        override_repo: EntitlementOverrideRepository,
        subscription_repo: SubscriptionRepository,
        subscription_service: SubscriptionService,
    ) -> None:
        self._overrides = override_repo
        self._subscriptions = subscription_repo
        self._subscription_service = subscription_service

    async def get_override(self, *, subscription_id: uuid.UUID) -> dict | None:
        override = await self._overrides.get_by_subscription_id(subscription_id)
        if override is None:
            return None
        return {
            "subscription_id": str(override.subscription_id),
            "limits_override": override.limits_override,
            "features_override": override.features_override,
            "note": override.note,
            "created_by_admin_id": override.created_by_admin_id,
            "updated_at": override.updated_at,
        }

    async def set_override(
        self,
        *,
        subscription_id: uuid.UUID,
        admin_user_id: str,
        limits_override: dict,
        features_override: dict,
        note: str | None,
    ) -> dict:
        if await self._subscriptions.get_by_id(subscription_id) is None:
            raise NotFoundException("Subscription not found")
        _validate_limits_override_keys(limits_override)
        _validate_features_override_keys(features_override)

        override = await self._overrides.upsert(
            subscription_id=subscription_id,
            limits_override=limits_override,
            features_override=features_override,
            note=note,
            created_by_admin_id=admin_user_id,
        )
        # Changing an override must never modify the underlying Plan row —
        # `upsert` above only ever touches `subscription_entitlement_overrides`.
        await self._subscription_service.republish_entitlement(subscription_id)
        return {
            "subscription_id": str(override.subscription_id),
            "limits_override": override.limits_override,
            "features_override": override.features_override,
            "note": override.note,
            "created_by_admin_id": override.created_by_admin_id,
            "updated_at": override.updated_at,
        }

    async def delete_override(self, *, subscription_id: uuid.UUID) -> bool:
        if await self._subscriptions.get_by_id(subscription_id) is None:
            raise NotFoundException("Subscription not found")

        deleted = await self._overrides.delete(subscription_id)
        if deleted:
            # Falls back to the plan's own defaults on the very next
            # publish — same republish call as set_override, so removal is
            # just as immediately effective as setting one was.
            await self._subscription_service.republish_entitlement(subscription_id)
        return deleted
