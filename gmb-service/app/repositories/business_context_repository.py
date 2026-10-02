"""Persistence for `GmbBusinessContext` — one row per location, admin-managed."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business_context import DEFAULT_LANGUAGE, GmbBusinessContext


class BusinessContextRepository:
    """CRUD access to the `gmb.gmb_business_context` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_location_id(self, gmb_location_id: uuid.UUID) -> GmbBusinessContext | None:
        stmt = select(GmbBusinessContext).where(GmbBusinessContext.gmb_location_id == gmb_location_id)
        return await self._session.scalar(stmt)

    async def upsert(self, *, gmb_location_id: uuid.UUID, admin_id: uuid.UUID | None, **fields) -> GmbBusinessContext:
        context = await self.get_by_location_id(gmb_location_id)
        if context is None:
            context = GmbBusinessContext(gmb_location_id=gmb_location_id)
            self._session.add(context)

        for field, value in fields.items():
            if field == "language" and value is None:
                # `language` is NOT NULL, and an explicit `null` is how a client says "clear it" (contract §5).
                # A cleared language means the persisted default — never NULL, which the column rejects
                # (on an existing row that was an IntegrityError → HTTP 500) and never "keep the old value".
                value = DEFAULT_LANGUAGE
            setattr(context, field, value)
        context.created_by_admin_id = admin_id

        await self._session.flush()
        # `updated_at` is `onupdate=func.now()` (a database-side value): after an UPDATE flush SQLAlchemy leaves it
        # expired, and the response serialiser reading it would then lazy-load inside a non-async frame
        # (MissingGreenlet → HTTP 500). Re-reading it here means the returned row is always fully loaded, so a
        # successful update of an EXISTING row can be returned at all. (An INSERT already returns it.)
        await self._session.refresh(context, attribute_names=["updated_at"])
        return context

    async def set_logo_object_key(
        self, *, gmb_location_id: uuid.UUID, key: str | None
    ) -> tuple[GmbBusinessContext, str | None]:
        """GMB-10D.2: sets/clears ONLY `logo_object_key` (creating the context
        row if the location has none yet) and returns `(context, previous_key)`.
        Deliberately not routed through `upsert()`: that helper stamps
        `created_by_admin_id` and treats every kwarg as an owner-editable
        field, neither of which applies to a storage reference. Flushes only —
        the caller owns the commit (the object of the previous key must not be
        deleted until this state is durable)."""
        context, previous, _previous_cutout = await self.replace_logo(gmb_location_id=gmb_location_id, key=key)
        return context, previous

    async def replace_logo(
        self,
        *,
        gmb_location_id: uuid.UUID,
        key: str | None,
        cutout_key: str | None = None,
        processing_status: str | None = None,
        luminance: float | None = None,
        content_box: dict | None = None,
    ) -> tuple[GmbBusinessContext, str | None, str | None]:
        """GMB-12G-2: sets (or, with `key=None`, clears) the logo AND every piece
        of its derived metadata in one write — a stale cutout/status can never
        outlive its original. Returns `(context, previous_key, previous_cutout_key)`.
        Same flush-only contract as `set_logo_object_key`: the caller commits,
        and only then deletes the previous objects."""
        context = await self.get_by_location_id(gmb_location_id)
        if context is None:
            context = GmbBusinessContext(gmb_location_id=gmb_location_id)
            self._session.add(context)
        previous, previous_cutout = context.logo_object_key, context.logo_cutout_object_key
        context.logo_object_key = key
        context.logo_cutout_object_key = cutout_key if key else None
        context.logo_processing_status = processing_status if key else None
        context.logo_luminance = luminance if key else None
        context.logo_content_box = content_box if key else None
        await self._session.flush()
        await self._session.refresh(context, attribute_names=["updated_at"])
        return context, previous, previous_cutout
