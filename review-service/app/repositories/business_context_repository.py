"""Persistence for `BusinessContextVersion`.

The active-version pointer is a single `is_active=true` row per
(business_id, source), guaranteed by the partial unique index
`uq_bcv_active_per_source`. `set_active` therefore always clears the
current active row for that source before flipping the new one, in one
transaction.
"""

import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business_context import BusinessContextVersion
from app.models.enums import ContextSource

_CONTENT_FIELDS = (
    "brand_tone",
    "language",
    "preferred_terminology",
    "services",
    "products",
    "areas_served",
    "emphasize",
    "avoid",
    "seo_keywords",
    "review_writing_preferences",
    "additional_instructions",
)


class BusinessContextRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_versions(self, business_id: uuid.UUID) -> list[BusinessContextVersion]:
        stmt = (
            select(BusinessContextVersion)
            .where(BusinessContextVersion.business_id == business_id)
            .order_by(
                BusinessContextVersion.source.asc(),
                BusinessContextVersion.version.desc(),
            )
        )
        return list(await self._session.scalars(stmt))

    async def get_version(
        self, *, business_id: uuid.UUID, version_id: uuid.UUID
    ) -> BusinessContextVersion | None:
        stmt = select(BusinessContextVersion).where(
            BusinessContextVersion.id == version_id,
            BusinessContextVersion.business_id == business_id,
        )
        return await self._session.scalar(stmt)

    async def get_active(
        self, *, business_id: uuid.UUID, source: ContextSource
    ) -> BusinessContextVersion | None:
        stmt = select(BusinessContextVersion).where(
            BusinessContextVersion.business_id == business_id,
            BusinessContextVersion.source == source,
            BusinessContextVersion.is_active.is_(True),
        )
        return await self._session.scalar(stmt)

    async def get_effective_context(self, business_id: uuid.UUID) -> dict:
        """Merge the active OWNER + SUPER_ADMIN context layers into one
        dict, SUPER_ADMIN winning per key (RC-1 precedence). Empty
        values (None / [] / {} / "") don't override a populated lower
        layer. Used as AI-generation input; never mutates anything."""
        merged: dict = {}
        for source in (ContextSource.BUSINESS_OWNER, ContextSource.SUPER_ADMIN):
            version = await self.get_active(business_id=business_id, source=source)
            if version is None:
                continue
            for field in _CONTENT_FIELDS:
                value = getattr(version, field, None)
                if value not in (None, [], {}, ""):
                    merged[field] = value
        return merged

    async def _max_version(self, *, business_id: uuid.UUID, source: ContextSource) -> int:
        stmt = select(BusinessContextVersion.version).where(
            BusinessContextVersion.business_id == business_id,
            BusinessContextVersion.source == source,
        )
        versions = list(await self._session.scalars(stmt))
        return max(versions, default=0)

    async def _clear_active(self, *, business_id: uuid.UUID, source: ContextSource) -> None:
        await self._session.execute(
            update(BusinessContextVersion)
            .where(
                BusinessContextVersion.business_id == business_id,
                BusinessContextVersion.source == source,
                BusinessContextVersion.is_active.is_(True),
            )
            .values(is_active=False)
        )
        await self._session.flush()

    async def add_active_version(
        self,
        *,
        business_id: uuid.UUID,
        source: ContextSource,
        created_by_user_id: uuid.UUID | None,
        created_by_admin_id: str | None,
        content: dict,
    ) -> BusinessContextVersion:
        """Insert a new version for `source` and make it the active one,
        demoting whatever was active before. Unknown keys in `content` are
        ignored (only the model's content columns are copied)."""
        await self._clear_active(business_id=business_id, source=source)
        next_version = await self._max_version(business_id=business_id, source=source) + 1

        row = BusinessContextVersion(
            business_id=business_id,
            source=source,
            version=next_version,
            is_active=True,
            created_by_user_id=created_by_user_id,
            created_by_admin_id=created_by_admin_id,
            **{k: v for k, v in content.items() if k in _CONTENT_FIELDS},
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def set_active(self, version: BusinessContextVersion) -> BusinessContextVersion:
        await self._clear_active(business_id=version.business_id, source=version.source)
        version.is_active = True
        await self._session.flush()
        return version
