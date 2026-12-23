"""Business logic for the manual WhatsApp Business connection flow. Routes
call this; `WhatsAppClient` supplies raw Cloud API access, this class
supplies the actual "what does connecting a WhatsApp number mean" rules
(credential validation, persistence, disconnect).

Phase 1A only: manual entry, no OAuth/Embedded Signup state to manage — see
module docstring on `app/core/config.py`.
"""

import uuid

from redis.exceptions import RedisError

import app.core.account_restriction as account_restriction
from app.core.config import Settings, get_settings
from app.models.enums import AccountAuthStatus
from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.account_health import check_account, check_credentials
from app.services.whatsapp_client import WhatsAppClient, WhatsAppCredentialsInvalidError
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.exceptions import ConflictException, NotFoundException, RateLimitException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.account")


# Manual rechecks an owner may ask for, per account and hour. Each one makes several calls to Meta.
RECHECKS_PER_HOUR = 6

_REJECTIONS = {
    AccountAuthStatus.WRONG_APP: "This access token was issued for a different Meta app. Authorise Sendlo's app and use its token.",
    AccountAuthStatus.MISSING_PERMISSION: (
        "This access token does not give Sendlo the permissions it needs for this WhatsApp Business Account."
    ),
    AccountAuthStatus.WRONG_NUMBER: "This phone number does not belong to this WhatsApp Business Account.",
}


class WhatsAppAccountService:
    def __init__(
        self,
        *,
        accounts_repo: WhatsAppAccountRepository,
        whatsapp_client: WhatsAppClient,
        redis_client: RedisClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._accounts = accounts_repo
        self._whatsapp = whatsapp_client
        self._redis = redis_client

    async def _cache_account_mapping(self, account: WhatsAppAccount) -> None:
        """Lets webhook-service's outbox worker resolve a raw Meta webhook
        `phone_number_id` to this account without a synchronous HTTP call
        to whatsapp-service on the webhook hot path — see
        `sendlo_shared.cache.whatsapp_account` for why. `redis_client` is
        optional (same posture as instagram-service's `InstagramOAuthService`)
        so tests that don't care about cache side-effects don't need to
        wire one up.
        """
        # Commit first: an entry pointing at an account that isn't committed yet (or never will be) would make the
        # consumer drop messages for it as "account not found". If Redis then fails, the change itself is done and
        # must not be reported as failed; the inbound consumer's reconciliation writes the entry within a minute.
        await self._accounts.commit()
        if self._redis is None:
            return
        try:
            await self._accounts.sync_routing_cache(account.id, self._redis)
        except RedisError as exc:
            logger.warning(
                "whatsapp_account.cache_sync_failed",
                extra={"whatsapp_account_id": str(account.id), "exception_type": type(exc).__name__},
            )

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

        H1 / H-A (2026-11-24): a restricted account (open deletion request,
        locked by a hard delete, or deleted within auth-service's tombstone
        window) can't connect: 403 `ACCOUNT_RESTRICTED`, 503 while restriction
        state is unknown — checked BEFORE the credentials are sent to Meta or
        stored, so nothing is validated, created or refreshed for it.

        WA-3, only with Sendlo's Meta app configured: the token must belong to
        that app and cover this WABA, and the number must belong to the WABA;
        then the app is subscribed to the WABA. A subscription Meta does not
        confirm right away leaves the account connected and `PENDING`, because
        sending already works, and the worker finishes it.
        """
        await require_unrestricted(account_restriction.restriction_gate, user_id)
        managed = self._whatsapp.meta_app_id is not None
        if managed:
            auth_status, _ = await check_credentials(
                self._whatsapp, waba_id=waba_id, phone_number_id=phone_number_id, access_token=access_token
            )
            if auth_status is AccountAuthStatus.INVALID_TOKEN:
                raise WhatsAppCredentialsInvalidError("WhatsApp credentials rejected: the access token is not valid")
            if auth_status is not AccountAuthStatus.OK:
                message = _REJECTIONS[auth_status]
                raise ValidationException(message, errors=[{"code": auth_status.value, "message": message}])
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
            credentials_checked=managed,
        )

        await self._cache_account_mapping(account)
        logger.info(
            "whatsapp_account.connected",
            extra={"user_id": str(user_id), "whatsapp_account_id": str(account.id)},
        )
        if managed:
            await check_account(self._accounts, self._whatsapp, self._settings, account, credentials_checked=True)
        return account

    async def get_account(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> WhatsAppAccount:
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("WhatsApp account not found")
        return account

    async def recheck(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> WhatsAppAccount:
        """Ask Meta now, e.g. after the owner fixed something in Meta Business Manager."""
        account = await self.get_account(user_id=user_id, account_id=account_id)
        if self._whatsapp.meta_app_id is None:
            raise ConflictException("Connection checks are not available")
        if not account.connected:
            raise ConflictException("This WhatsApp account is disconnected")
        if self._redis is not None and await self._redis.is_rate_limited(
            f"whatsapp_recheck:{account_id}", limit=RECHECKS_PER_HOUR, window_seconds=3600
        ):
            raise RateLimitException(f"Too many checks. The limit is {RECHECKS_PER_HOUR} per hour for each account.")
        if await check_account(self._accounts, self._whatsapp, self._settings, account) is None:
            raise ConflictException("The connection changed during the check. Please reload.")
        return account

    async def list_accounts(self, *, user_id: uuid.UUID) -> list[WhatsAppAccount]:
        return await self._accounts.list_for_user(user_id)

    async def disconnect(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
        """Marks the account disconnected locally. Sendlo's app stays
        subscribed to the WABA on purpose (WA-3): messages that arrive
        meanwhile are held by webhook-service and delivered after a
        reconnection, and another number may share the WABA.

        Unlike OAuth-based
        channels (Instagram Login, Google), the WhatsApp Cloud API has no
        REST call to revoke a System User access token — that token was
        generated in Meta Business Manager and can only be revoked/rotated
        there. Disconnecting here stops Sendlo from using the stored token;
        it does not itself invalidate the token at Meta.
        """
        account = await self.get_account(user_id=user_id, account_id=account_id)
        await self._accounts.disconnect(account)
        await self._cache_account_mapping(account)
        logger.info(
            "whatsapp_account.disconnected",
            extra={"user_id": str(user_id), "whatsapp_account_id": str(account.id)},
        )
