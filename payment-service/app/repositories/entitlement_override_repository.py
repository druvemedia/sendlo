"""Persistence for `SubscriptionEntitlementOverride` — user-keyed (Admin
Control Plane project; see the model's own docstring and
`docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` §8a for the full
rationale). Pure CRUD - the set/delete business rules (registry validation,
republishing the entitlement event) live in `EntitlementOverrideService`,
not here."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.subscription_entitlement_override import SubscriptionEntitlementOverride


class EntitlementOverrideRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_user_id(self, user_id: uuid.UUID) -> SubscriptionEntitlementOverride | None:
        stmt = select(SubscriptionEntitlementOverride).where(SubscriptionEntitlementOverride.user_id == user_id)
        return await self._session.scalar(stmt)

    async def get_by_subscription_id(self, subscription_id: uuid.UUID) -> SubscriptionEntitlementOverride | None:
        """Deprecation-window compatibility only — `subscription_id` is no
        longer unique or the join key (see model docstring); this now
        returns whichever override row was last written with this
        `subscription_id` as its denormalized context, which in practice is
        always the override for that subscription's own `user_id` today
        (nothing writes a mismatched pair). New code should call
        `get_by_user_id` instead."""
        stmt = select(SubscriptionEntitlementOverride).where(
            SubscriptionEntitlementOverride.subscription_id == subscription_id
        )
        return await self._session.scalar(stmt)

    async def upsert(
        self,
        *,
        user_id: uuid.UUID,
        subscription_id: uuid.UUID | None,
        limits_override: dict,
        features_override: dict,
        note: str | None,
        created_by_admin_id: str | None,
    ) -> SubscriptionEntitlementOverride:
        existing = await self.get_by_user_id(user_id)
        if existing is not None:
            existing.subscription_id = subscription_id
            existing.limits_override = limits_override
            existing.features_override = features_override
            existing.note = note
            existing.created_by_admin_id = created_by_admin_id
            await self._session.flush()
            await self._session.refresh(existing)
            return existing

        override = SubscriptionEntitlementOverride(
            user_id=user_id,
            subscription_id=subscription_id,
            limits_override=limits_override,
            features_override=features_override,
            note=note,
            created_by_admin_id=created_by_admin_id,
        )
        self._session.add(override)
        await self._session.flush()
        await self._session.refresh(override)
        return override

    async def delete(self, user_id: uuid.UUID) -> bool:
        """Returns whether a row actually existed to delete - lets the
        caller distinguish "removed" from "there was nothing to remove"."""
        existing = await self.get_by_user_id(user_id)
        if existing is None:
            return False
        await self._session.delete(existing)
        await self._session.flush()
        return True
