"""Test support for `gmb.gmb_event_outbox` (Unified Notifications Phase 1).

Most tests run inside the rolled-back `db_session`, so the outbox rows they cause disappear with
it. Committed-data tests (workers, races) clean up by hand instead, and the outbox has no foreign
key to cascade from: their cleanup must call `delete_outbox_for_location` for every location they
seeded, or the rows they caused outlive them and show up in later tests.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models.gmb_event_outbox import GmbEventOutbox


async def delete_outbox_for_location(session: AsyncSession, location_id: uuid.UUID) -> None:
    """Every outbox row about this location. Each gmb outbox event carries `gmb_location_id`."""
    await session.execute(delete(GmbEventOutbox).where(GmbEventOutbox.payload["gmb_location_id"].astext == str(location_id)))


async def committed_outbox_count() -> int:
    """Outbox rows committed to the database, read on a connection of its own (so a test's own
    uncommitted rows are never counted)."""
    engine = create_async_engine(get_settings().database_url)
    try:
        async with engine.connect() as connection:
            return await connection.scalar(select(func.count()).select_from(GmbEventOutbox))
    finally:
        await engine.dispose()
