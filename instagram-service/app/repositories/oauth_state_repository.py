"""Persistence for `OAuthState`. Pure CSRF-token bookkeeping — no Meta API
calls, no knowledge of what happens after the state is validated.
"""

import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.oauth_state import OAuthState


class OAuthStateRepository:
    """CRUD access to the `instagram.oauth_states` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, user_id: uuid.UUID, expires_in_minutes: int, platform: str = "web") -> OAuthState:
        record = OAuthState(
            user_id=user_id,
            state=secrets.token_urlsafe(32),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=expires_in_minutes),
            platform=platform,
        )
        self._session.add(record)
        await self._session.flush()
        return record

    async def get_valid_by_state(self, state: str) -> OAuthState | None:
        """A "valid" state is unexpired and not yet consumed by a callback."""
        stmt = select(OAuthState).where(
            OAuthState.state == state,
            OAuthState.used_at.is_(None),
            OAuthState.expires_at > datetime.now(timezone.utc),
        )
        return await self._session.scalar(stmt)

    async def get_platform_by_state(self, state: str) -> str | None:
        """Deliberately tolerant of expired/already-used rows — unlike
        `get_valid_by_state`, this is never used to authorize anything, only
        to pick which backend-configured URL to 302 a *failed* callback to.
        Knowing "this attempt was started by the mobile app" leaks nothing a
        forged/expired `state` guess doesn't already reveal about itself.
        """
        stmt = select(OAuthState.platform).where(OAuthState.state == state)
        return await self._session.scalar(stmt)

    async def mark_used(self, record: OAuthState) -> None:
        """Commits immediately (not just flush).

        Whatever the callback does next (Graph API calls) can fail; the
        state must be burned the instant it's read so a failed callback
        can't be retried with the same `state` (replay protection), even if
        the rest of the request's transaction later rolls back.
        """
        record.used_at = datetime.now(timezone.utc)
        await self._session.commit()
