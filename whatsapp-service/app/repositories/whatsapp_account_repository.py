"""Persistence for `WhatsAppAccount`. No Cloud API calls, no connect-flow
logic — those are service-layer concerns (see `app/services/account_service.py`).
"""

import uuid
from collections.abc import Collection
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import AccountAuthStatus, SubscriptionStatus
from app.models.whatsapp_account import WhatsAppAccount
from app.services.account_cache import sync_account_mapping
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.redis import RedisClient

# Covers both an actively connected number AND a previously-connected-but-
# now-disconnected one (WA-1, C2) — the wording deliberately doesn't say
# "is connected", since it's also raised when it currently isn't.
_ALREADY_CONNECTED_MESSAGE = (
    "This WhatsApp phone number is already connected to another Sendlo workspace, or was previously."
)


class WhatsAppAccountRepository:
    """CRUD access to the `whatsapp.whatsapp_accounts` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        await self._session.commit()

    async def sync_routing_cache(self, account_id: uuid.UUID, redis_client: RedisClient) -> None:
        """Copy the committed account to Redis — see `sync_account_mapping`. Commits to release its row lock."""
        await sync_account_mapping(self._session, redis_client, account_id)
        await self._session.commit()

    async def upsert_by_phone_number_id(
        self,
        *,
        user_id: uuid.UUID,
        waba_id: str,
        phone_number_id: str,
        access_token: str,
        display_phone_number: str | None,
        verified_name: str | None,
        credentials_checked: bool = False,
    ) -> WhatsAppAccount:
        """Create or update the row for `phone_number_id` (idempotent
        connect/reconnect for the SAME owner) — raises `ConflictException`
        if the number was ever connected to a *different* `user_id`, whether
        currently connected or not. Same row-lock-then-upsert shape as
        `GmbAccountRepository.upsert_by_google_user_id` — see that method's
        docstring for the full race-condition reasoning.

        WA-1 (C2): this used to only block a reconnect by a different user
        while the number was still `connected=True`, which let a
        DISCONNECTED number silently change `user_id` to a brand new owner
        — the number's existing `Conversation` rows (looked up only by
        `(whatsapp_account_id, contact_wa_id)`, never by `user_id`, see
        `ConversationRepository.get_or_create`) stayed attributed to the OLD
        owner, who then kept receiving the new owner's customer's messages
        indefinitely, while the new owner's own realtime notifications
        pointed at a conversation their own REST calls 404 on. Blocking ANY
        cross-user reconnect — connected or not — closes that hole. This
        does not implement number transfer between accounts; that remains a
        deliberate, unbuilt product decision (see the WA-1 plan's open
        questions), not something this method silently allows.
        """
        account = await self.get_locked_by_phone_number_id(phone_number_id)

        if account is not None and account.user_id != user_id:
            raise ConflictException(_ALREADY_CONNECTED_MESSAGE)

        is_new = account is None
        if is_new:
            account = WhatsAppAccount(user_id=user_id, phone_number_id=phone_number_id)
            self._session.add(account)

        account.user_id = user_id
        account.waba_id = waba_id
        account.access_token = access_token
        account.display_phone_number = display_phone_number
        account.verified_name = verified_name
        account.connected = True

        # New credentials: what was known about the old ones no longer counts. With `credentials_checked` the caller
        # goes on to the subscription itself; the worker takes over in a minute if that never finishes (WA-3).
        now = datetime.now(timezone.utc)
        account.connected_at = now
        account.auth_status = (AccountAuthStatus.OK if credentials_checked else AccountAuthStatus.UNKNOWN).value
        account.subscription_status = (
            SubscriptionStatus.PENDING if credentials_checked else SubscriptionStatus.UNKNOWN
        ).value
        account.health_error_code = None
        account.health_failures = 0
        account.health_checked_at = None
        account.health_next_check_at = now + timedelta(minutes=1) if credentials_checked else None

        if is_new:
            try:
                await self._session.flush()
            except IntegrityError as exc:
                await self._session.rollback()
                raise ConflictException(_ALREADY_CONNECTED_MESSAGE) from exc
        else:
            await self._session.flush()
        return account

    async def get_by_id(self, account_id: uuid.UUID) -> WhatsAppAccount | None:
        return await self._session.get(WhatsAppAccount, account_id)

    async def get_locked_by_phone_number_id(self, phone_number_id: str) -> WhatsAppAccount | None:
        stmt = (
            select(WhatsAppAccount)
            .where(WhatsAppAccount.phone_number_id == phone_number_id)
            .with_for_update()
        )
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[WhatsAppAccount]:
        stmt = select(WhatsAppAccount).where(WhatsAppAccount.user_id == user_id)
        return list(await self._session.scalars(stmt))

    async def list_locked_for_user(self, user_id: uuid.UUID) -> list[WhatsAppAccount]:
        """For the purge: holds the rows until its commit, so a cache repair running at the same time can't write
        back the routing entry the purge just removed."""
        stmt = select(WhatsAppAccount).where(WhatsAppAccount.user_id == user_id).with_for_update()
        return list(await self._session.scalars(stmt))

    # --- Connection health (WA-3, `app/services/account_health.py`) ---

    async def lock_unchanged_connection(
        self, account_id: uuid.UUID, *, connected_at: datetime | None
    ) -> WhatsAppAccount | None:
        """The account, locked, if it is still connected with the same credentials."""
        stmt = (
            select(WhatsAppAccount)
            .where(
                WhatsAppAccount.id == account_id,
                WhatsAppAccount.connected,
                WhatsAppAccount.connected_at.is_not_distinct_from(connected_at),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def claim_due_checks(
        self, *, until: datetime, exclude_user_ids: Collection[uuid.UUID], limit: int
    ) -> list[WhatsAppAccount]:
        """Connected accounts whose check is due (or never happened), reserved for the caller until `until`."""
        stmt = (
            select(WhatsAppAccount)
            .where(
                WhatsAppAccount.connected,
                or_(
                    WhatsAppAccount.health_next_check_at.is_(None),
                    WhatsAppAccount.health_next_check_at <= func.now(),
                ),
            )
            .order_by(WhatsAppAccount.health_next_check_at.nulls_first(), WhatsAppAccount.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        if exclude_user_ids:
            stmt = stmt.where(WhatsAppAccount.user_id.not_in(exclude_user_ids))
        accounts = list(await self._session.scalars(stmt))
        for account in accounts:
            account.health_next_check_at = until
        await self._session.flush()
        return accounts

    async def request_check(self, phone_number_id: str) -> None:
        """Meta just rejected this number's credentials: check soon. At most one early check in five minutes."""
        now = datetime.now(timezone.utc)
        await self._session.execute(
            update(WhatsAppAccount)
            .where(
                WhatsAppAccount.phone_number_id == phone_number_id,
                WhatsAppAccount.connected,
                WhatsAppAccount.health_next_check_at > now,
                WhatsAppAccount.health_checked_at < now - timedelta(minutes=5),
            )
            .values(health_next_check_at=now)
            .execution_options(synchronize_session=False)
        )

    async def waba_has_other_owner(self, waba_id: str, *, user_id: uuid.UUID) -> bool:
        stmt = select(WhatsAppAccount.id).where(
            WhatsAppAccount.waba_id == waba_id, WhatsAppAccount.user_id != user_id
        )
        return await self._session.scalar(stmt.limit(1)) is not None

    async def disconnect(self, account: WhatsAppAccount) -> None:
        account.connected = False
        await self._session.flush()

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Deletion saga step (Phase 1C) — must run LAST among whatsapp-
        service's own three purge steps (FK: `conversations.whatsapp_account_id`
        has no `ondelete=CASCADE`). No token-revocation call is possible
        first (unlike instagram-service's best-effort webhook-unsubscribe):
        a manually-entered System User access token has no Cloud API
        revoke endpoint — see `WhatsAppAccountService.disconnect`'s
        docstring. Idempotent — a repeat call for a user with nothing left
        is a safe no-op.
        """
        stmt = delete(WhatsAppAccount).where(WhatsAppAccount.user_id == user_id)
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.rowcount or 0
