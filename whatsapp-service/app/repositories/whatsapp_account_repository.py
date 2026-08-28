"""Persistence for `WhatsAppAccount`. No Cloud API calls, no connect-flow
logic — those are service-layer concerns (see `app/services/account_service.py`).
"""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.whatsapp_account import WhatsAppAccount
from sendlo_shared.exceptions import ConflictException

_ALREADY_CONNECTED_MESSAGE = "This WhatsApp phone number is already connected to another Sendlo workspace."


class WhatsAppAccountRepository:
    """CRUD access to the `whatsapp.whatsapp_accounts` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_by_phone_number_id(
        self,
        *,
        user_id: uuid.UUID,
        waba_id: str,
        phone_number_id: str,
        access_token: str,
        display_phone_number: str | None,
        verified_name: str | None,
    ) -> WhatsAppAccount:
        """Create or update the row for `phone_number_id` (idempotent
        connect/reconnect for the SAME owner, or reconnect of a currently-
        disconnected number by ANY owner) — raises `ConflictException` if the
        number is actively connected to a *different* `user_id`. Same
        row-lock-then-upsert shape as
        `GmbAccountRepository.upsert_by_google_user_id` — see that method's
        docstring for the full race-condition reasoning.
        """
        account = await self.get_locked_by_phone_number_id(phone_number_id)

        if account is not None and account.connected and account.user_id != user_id:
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
