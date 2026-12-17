"""Persistence for `GmbAccount`. No Google API calls, no OAuth flow logic —
those are service-layer concerns (see `app/services/oauth_service.py`).
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_account import GmbAccount
from sendlo_shared.exceptions import ConflictException

_ALREADY_CONNECTED_MESSAGE = "This Google account is already connected to another Sendlo workspace."


#: `google_user_id` of an account whose owner was deleted (`admin_purge_service`): no credentials may be stored on it.
DETACHED_GOOGLE_USER_PREFIX = "deleted-account:"


class GmbAccountRepository:
    """CRUD access to the `gmb.gmb_accounts` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session_bind(self):
        """The engine (production) or connection (tests) this repository's
        session is bound to — what `GmbOAuthService` opens its independent
        grant-retirement transaction against."""
        return self._session.bind

    async def upsert_by_google_user_id(
        self,
        *,
        user_id: uuid.UUID,
        google_user_id: str,
        access_token: str,
        refresh_token: str | None,
        token_expires_at: datetime | None,
        scope: str | None,
        email: str | None,
    ) -> GmbAccount:
        """Create or refresh the row for `google_user_id` (idempotent OAuth
        connect/reconnect for the SAME owner, or reconnect of a currently-
        disconnected account by ANY owner) — raises `ConflictException` if
        the account is actively connected to a *different* `user_id`. Same
        row-lock-then-upsert shape as
        `InstagramAccountRepository.upsert_by_instagram_user_id` — see that
        method's docstring for the full race-condition reasoning.

        `refresh_token` is only overwritten when Google actually returned a
        new one on this exchange (see `GoogleBusinessProfileClient
        .build_authorization_url`'s docstring for why Google sometimes
        omits it). When Google omits it:
          - a currently CONNECTED account keeps its stored refresh_token
            (its grant is healthy — re-consent does not invalidate it);
          - a DISCONNECTED account has it CLEARED: that token belongs to a
            grant that was revoked (Sendlo disconnect) or rejected by Google
            (`invalid_grant` retirement), so keeping it would only defer the
            same `invalid_grant` to the next refresh. With none stored, the
            next refresh fails locally as "reconnect required" instead.
        """
        account = await self.get_locked_by_google_user_id(google_user_id)

        if account is not None and account.connected and account.user_id != user_id:
            raise ConflictException(_ALREADY_CONNECTED_MESSAGE)

        is_new = account is None
        was_connected = account.connected if account is not None else False
        if is_new:
            account = GmbAccount(user_id=user_id, google_user_id=google_user_id)
            self._session.add(account)

        account.user_id = user_id
        account.access_token = access_token
        if refresh_token is not None:
            account.refresh_token = refresh_token
        elif not is_new and not was_connected:
            account.refresh_token = None
        account.token_expires_at = token_expires_at
        account.scope = scope
        account.email = email
        account.connected = True

        if is_new:
            try:
                await self._session.flush()
            except IntegrityError as exc:
                await self._session.rollback()
                raise ConflictException(_ALREADY_CONNECTED_MESSAGE) from exc
        else:
            await self._session.flush()
        return account

    async def get_by_id(self, account_id: uuid.UUID) -> GmbAccount | None:
        return await self._session.get(GmbAccount, account_id)

    async def get_locked_by_id(self, account_id: uuid.UUID) -> GmbAccount | None:
        """`SELECT ... FOR UPDATE` by primary key, always read from the
        database (never a stale identity-map copy)."""
        stmt = (
            select(GmbAccount)
            .where(GmbAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def lock_all_for_user(self, user_id: uuid.UUID) -> list[GmbAccount]:
        """Every account of this user, locked until the transaction ends and read as committed right now. In id
        order, so two callers can't deadlock."""
        stmt = (
            select(GmbAccount)
            .where(GmbAccount.user_id == user_id)
            .order_by(GmbAccount.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(await self._session.scalars(stmt))

    async def lock_unless_detached(self, account_id: uuid.UUID) -> bool:
        """Locks the row and says whether tokens may still be stored on it: False once account deletion detached it,
        or if it is gone. Reads one column, so the caller's loaded account keeps its state."""
        google_user_id = await self._session.scalar(
            select(GmbAccount.google_user_id).where(GmbAccount.id == account_id).with_for_update()
        )
        return google_user_id is not None and not google_user_id.startswith(DETACHED_GOOGLE_USER_PREFIX)

    async def get_locked_by_google_user_id(self, google_user_id: str) -> GmbAccount | None:
        stmt = (
            select(GmbAccount)
            .where(GmbAccount.google_user_id == google_user_id)
            .with_for_update()
        )
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[GmbAccount]:
        stmt = select(GmbAccount).where(GmbAccount.user_id == user_id)
        return list(await self._session.scalars(stmt))

    async def disconnect(self, account: GmbAccount) -> None:
        account.connected = False
        await self._session.flush()

    async def save(self, account: GmbAccount) -> None:
        """Flush pending in-place attribute changes on an already-tracked
        account — used after an on-demand token refresh updates
        `access_token`/`token_expires_at`/`last_refreshed_at`.
        """
        await self._session.flush()
