"""Persistence for `Feature` — the DB-backed feature catalog. Pure CRUD; the
"no delete, deprecate instead" and key-validation rules live in
`FeatureService`, not here."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.feature import Feature


class FeatureRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, feature_id: uuid.UUID) -> Feature | None:
        return await self._session.get(Feature, feature_id)

    async def get_by_key(self, key: str) -> Feature | None:
        stmt = select(Feature).where(Feature.key == key)
        return await self._session.scalar(stmt)

    async def list_all(self) -> list[Feature]:
        stmt = select(Feature).order_by(Feature.key)
        return list(await self._session.scalars(stmt))

    async def list_active_keys(self) -> set[str]:
        """The validation-source equivalent of the old
        `feature_registry.FEATURE_PATHS` frozenset — every `key` currently
        `status=ACTIVE`. `DEPRECATED` keys are deliberately excluded here
        (rejected on new writes) but still resolve fine on read, since
        nothing reads through this method at resolution time."""
        stmt = select(Feature.key).where(Feature.status == "ACTIVE")
        return set(await self._session.scalars(stmt))

    async def create(self, feature: Feature) -> Feature:
        self._session.add(feature)
        await self._session.flush()
        return feature

    async def save(self, feature: Feature) -> None:
        await self._session.flush()
        await self._session.refresh(feature)
