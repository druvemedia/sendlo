"""H1 / M-1: `notification.purged_subjects` access (see `app/models/purged_subject.py`). Thin wrapper over
`sendlo_shared.purged_subjects` so every caller uses the same hash, the same advisory-lock discipline and the same
transaction as its own write."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.purged_subject import PurgedSubject
from sendlo_shared.purged_subjects import lock_and_tombstone, names_a_purged_subject


class PurgedSubjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def tombstone(self, user_id: uuid.UUID) -> bool:
        """Purge side: the subject's EXCLUSIVE advisory lock, then the marker, in the caller's transaction (call before
        the purge's deletes). Returns whether the marker is new."""
        return await lock_and_tombstone(self._session, PurgedSubject, user_id)

    async def is_purged(self, user_id: uuid.UUID | None) -> bool:
        """Write side: the subject's SHARED advisory lock, then the check, in the caller's transaction (call before
        creating anything for the user). A purge either committed before this (marker seen) or waits until this
        transaction commits (and then deletes what it wrote)."""
        if user_id is None:
            return False
        return await names_a_purged_subject(self._session, PurgedSubject, [user_id])
