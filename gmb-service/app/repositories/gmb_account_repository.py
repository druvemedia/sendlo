"""Persistence for `GmbAccount`. No Google API calls, no OAuth flow logic —
those are service-layer concerns (see `app/services/oauth_service.py`).
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select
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

    @property
    def session(self) -> AsyncSession:
        """The caller's session, for work that must commit together with a change to the account."""
        return self._session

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

        An unfinished revocation (audit XS-03) is dropped: the tokens it was
        for are replaced here, and revoking them now could end the new grant.
        `credential_generation` goes up by one, so a retry still running for
        the old tokens finds it is out of date and does nothing (Task 9B).

        When another user takes the row over, the caller must also stop the
        previous owner's work in the same transaction
        (`ownership_transition.stop_previous_owner_work`, audit XS-01).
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
        account.credential_generation = (account.credential_generation or 0) + 1
        self._clear_revocation(account)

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

    async def lock_unless_detached(self, account_id: uuid.UUID, *, user_id: uuid.UUID) -> tuple[str | None] | None:
        """Locks the row and says whether tokens may still be stored on it for `user_id`: None once account deletion
        detached it, its owner disconnected it (audit XS-03), another user took it over, or it is gone. Otherwise a
        one-tuple with the refresh token stored right now. Reads columns, so the caller's loaded account keeps its
        state."""
        row = (await self._session.execute(
            select(GmbAccount.google_user_id, GmbAccount.user_id, GmbAccount.connected, GmbAccount.refresh_token)
            .where(GmbAccount.id == account_id).with_for_update()
        )).first()
        if (row is None or not row.connected or row.user_id != user_id
                or row.google_user_id.startswith(DETACHED_GOOGLE_USER_PREFIX)):
            return None
        return (row.refresh_token or None,)

    async def connected_owner_id(self, account_id: uuid.UUID) -> uuid.UUID | None:
        """Who owns this account right now, always read from the database; None when it isn't connected."""
        return await self._session.scalar(
            select(GmbAccount.user_id).where(GmbAccount.id == account_id, GmbAccount.connected.is_(True))
        )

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

    # ------------------------------------------------------------------ revocation after a disconnect (audit XS-03)
    @staticmethod
    def _clear_revocation(account: GmbAccount) -> None:
        account.revocation_requested_at = None
        account.revocation_next_attempt_at = None
        account.revocation_attempts = 0
        account.revocation_generation = None

    async def request_revocation(self, account: GmbAccount, *, now: datetime, next_attempt_at: datetime) -> None:
        """Disconnected from this moment; the tokens stay until Google confirms they are revoked. The revocation is
        for the credentials stored now (`credential_generation`) and for no later ones."""
        account.connected = False
        account.revocation_requested_at = now
        account.revocation_next_attempt_at = next_attempt_at
        account.revocation_attempts = 0
        account.revocation_generation = account.credential_generation
        await self._session.flush()

    async def drop_revocation(self, account: GmbAccount) -> None:
        """Forgets a revocation whose credentials were replaced; the stored ones stay."""
        self._clear_revocation(account)
        await self._session.flush()

    async def finish_revocation(self, account: GmbAccount) -> None:
        """Google confirmed: removes both credentials. The column is NOT NULL, so the access token is blanked."""
        account.access_token = ""
        account.refresh_token = None
        account.token_expires_at = None
        self._clear_revocation(account)
        await self._session.flush()

    async def list_revocations_due(self, *, limit: int) -> list[tuple[uuid.UUID, int | None]]:
        """(account id, the credential generation the revocation is for) of each due retry."""
        stmt = (
            select(GmbAccount.id, GmbAccount.revocation_generation)
            .where(GmbAccount.revocation_next_attempt_at <= func.now(), GmbAccount.connected.is_(False))
            .order_by(GmbAccount.revocation_next_attempt_at).limit(limit)
        )
        return [(row[0], row[1]) for row in (await self._session.execute(stmt)).all()]

    async def save(self, account: GmbAccount) -> None:
        """Flush pending in-place attribute changes on an already-tracked
        account — used after an on-demand token refresh updates
        `access_token`/`token_expires_at`/`last_refreshed_at`.
        """
        await self._session.flush()
