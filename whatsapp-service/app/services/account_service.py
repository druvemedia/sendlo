"""Business logic for the manual WhatsApp Business connection flow. Routes
call this; `WhatsAppClient` supplies raw Cloud API access, this class
supplies the actual "what does connecting a WhatsApp number mean" rules
(credential validation, persistence, disconnect).

Phase 1A only: manual entry, no OAuth/Embedded Signup state to manage — see
module docstring on `app/core/config.py`.
"""

import uuid

from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.whatsapp_client import WhatsAppClient
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("whatsapp-service.account")


class WhatsAppAccountService:
    def __init__(
        self,
        *,
        accounts_repo: WhatsAppAccountRepository,
        whatsapp_client: WhatsAppClient,
    ) -> None:
        self._accounts = accounts_repo
        self._whatsapp = whatsapp_client

    async def connect(
        self,
        *,
        user_id: uuid.UUID,
        waba_id: str,
        phone_number_id: str,
        access_token: str,
    ) -> WhatsAppAccount:
        """Validate the given credentials against the Cloud API before
        persisting anything — mirrors instagram-service/gmb-service's
        "fetch account details right after receiving credentials" step, so
        a successful connect always means the token genuinely has access to
        this phone number, not just that the user typed something
        plausible-looking. Raises `WhatsAppCredentialsInvalidError` (via
        `WhatsAppClient`) if Meta rejects the token/phone_number_id.
        """
        details = await self._whatsapp.get_phone_number_details(
            access_token=access_token, phone_number_id=phone_number_id
        )

        account = await self._accounts.upsert_by_phone_number_id(
            user_id=user_id,
            waba_id=waba_id,
            phone_number_id=phone_number_id,
            access_token=access_token,
            display_phone_number=details.get("display_phone_number"),
            verified_name=details.get("verified_name"),
        )

        logger.info(
            "whatsapp_account.connected",
            extra={"user_id": str(user_id), "whatsapp_account_id": str(account.id)},
        )
        return account

    async def list_accounts(self, *, user_id: uuid.UUID) -> list[WhatsAppAccount]:
        return await self._accounts.list_for_user(user_id)

    async def disconnect(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
        """Marks the account disconnected locally. Unlike OAuth-based
        channels (Instagram Login, Google), the WhatsApp Cloud API has no
        REST call to revoke a System User access token — that token was
        generated in Meta Business Manager and can only be revoked/rotated
        there. Disconnecting here stops Sendlo from using the stored token;
        it does not itself invalidate the token at Meta.
        """
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("WhatsApp account not found")

        await self._accounts.disconnect(account)
        logger.info(
            "whatsapp_account.disconnected",
            extra={"user_id": str(user_id), "whatsapp_account_id": str(account.id)},
        )
