"""Persistence for `SubscriptionEntitlementOverride`. Pure CRUD - the
set/delete business rules (registry validation, republishing the
entitlement event) live in `EntitlementOverrideService`, not here."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.subscription_entitlement_override import SubscriptionEntitlementOverride


class EntitlementOverrideRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_subscription_id(self, subscription_id: uuid.UUID) -> SubscriptionEntitlementOverride | None:
        stmt = select(SubscriptionEntitlementOverride).where(
            SubscriptionEntitlementOverride.subscription_id == subscription_id
        )
        return await self._session.scalar(stmt)

    async def upsert(
        self,
        *,
        subscription_id: uuid.UUID,
        limits_override: dict,
        features_override: dict,
        note: str | None,
        created_by_admin_id: str | None,
    ) -> SubscriptionEntitlementOverride:
        existing = await self.get_by_subscription_id(subscription_id)
        if existing is not None:
            existing.limits_override = limits_override
            existing.features_override = features_override
            existing.note = note
            existing.created_by_admin_id = created_by_admin_id
            await self._session.flush()
            await self._session.refresh(existing)
            return existing

        override = SubscriptionEntitlementOverride(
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

    async def delete(self, subscription_id: uuid.UUID) -> bool:
        """Returns whether a row actually existed to delete - lets the
        caller distinguish "removed" from "there was nothing to remove"."""
        existing = await self.get_by_subscription_id(subscription_id)
        if existing is None:
            return False
        await self._session.delete(existing)
        await self._session.flush()
        return True
