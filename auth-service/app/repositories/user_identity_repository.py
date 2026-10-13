"""Persistence for `UserIdentity`. No token verification, no provider HTTP
calls — those are service-layer concerns. This layer only reads/writes rows.
"""

import uuid

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user_identity import UserIdentity


class UserIdentityRepository:
    """CRUD access to the `auth.user_identities` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_subject(self, *, provider: str, provider_subject: str) -> UserIdentity | None:
        stmt = select(UserIdentity).where(
            UserIdentity.provider == provider,
            UserIdentity.provider_subject == provider_subject,
        )
        return await self._session.scalar(stmt)

    async def get_for_user(self, *, user_id: uuid.UUID, provider: str) -> UserIdentity | None:
        stmt = select(UserIdentity).where(UserIdentity.user_id == user_id, UserIdentity.provider == provider)
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[UserIdentity]:
        stmt = select(UserIdentity).where(UserIdentity.user_id == user_id)
        return list(await self._session.scalars(stmt))

    async def has_any_for_user(self, user_id: uuid.UUID) -> bool:
        return bool(await self._session.scalar(select(exists().where(UserIdentity.user_id == user_id))))

    async def user_ids_with_provider(self, provider: str, user_ids: list[uuid.UUID] | None = None) -> set[uuid.UUID]:
        """Batch lookup for listing paths (admin user list, capability-cache
        rebuild) so they don't issue one query per user. `user_ids=None`
        means every user."""
        stmt = select(UserIdentity.user_id).where(UserIdentity.provider == provider)
        if user_ids is not None:
            if not user_ids:
                return set()
            stmt = stmt.where(UserIdentity.user_id.in_(user_ids))
        return set(await self._session.scalars(stmt))

    async def user_ids_with_any_identity(self, user_ids: list[uuid.UUID] | None = None) -> set[uuid.UUID]:
        stmt = select(UserIdentity.user_id)
        if user_ids is not None:
            if not user_ids:
                return set()
            stmt = stmt.where(UserIdentity.user_id.in_(user_ids))
        return set(await self._session.scalars(stmt))

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        provider: str,
        provider_subject: str,
        provider_client_id: str,
        email_at_link: str | None,
        is_private_email: bool | None,
        provider_refresh_token: str | None,
    ) -> UserIdentity:
        """Flushes immediately so a uniqueness violation surfaces here, inside
        the caller's savepoint (see `UserRepository.savepoint`)."""
        identity = UserIdentity(
            user_id=user_id,
            provider=provider,
            provider_subject=provider_subject,
            provider_client_id=provider_client_id,
            email_at_link=email_at_link,
            is_private_email=is_private_email,
            provider_refresh_token=provider_refresh_token,
        )
        self._session.add(identity)
        await self._session.flush()
        return identity

    async def set_refresh_token(self, identity: UserIdentity, *, refresh_token: str | None) -> None:
        identity.provider_refresh_token = refresh_token
        await self._session.flush()

    async def delete(self, identity: UserIdentity) -> None:
        await self._session.delete(identity)
        await self._session.flush()
