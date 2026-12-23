"""One step of admin-service's cross-service user hard-delete saga (Super
Admin Control Plane project — see
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part C1/H5, and
`admin-service/app/services/user_deletion_service.py`). Phase 1C —
whatsapp-service was not part of the saga when it was originally built
(added after gmb-service, itself added after this saga), integrated now
per the explicit Phase 1A deferral.

WhatsApp accounts/conversations/messages are creator-owned, non-financial
content: SERVICE DELETE, not RETENTION — same category as Instagram
accounts/automations. Unlike instagram-service's purge (which best-effort
revokes the account's Meta-side webhook subscription first), there is no
Cloud API call to revoke a manually-entered System User access token — see
`WhatsAppAccountRepository.delete_for_user`'s docstring — so this purges
data only, plus the Redis account-resolution cache each account wrote (a
stale cache entry pointing at a deleted account would otherwise let a
future inbound webhook for that phone number resolve to a `whatsapp_account_id`
that no longer exists).

Ordering: `WhatsAppOutboundSend` before `ConversationMessage` before
`Conversation` before `WhatsAppAccount` (FKs, no `ondelete=CASCADE`) — see
each repository method's own docstring. `WhatsAppOutboundSend` was added
here in H3-6-P0: it has un-cascaded FKs into BOTH `ConversationMessage` and
`Conversation`, so it must be purged before either of those or this saga
step raises a Postgres FK `IntegrityError` for any user who has ever queued
a WhatsApp send (H3-5-B) — a real, previously-latent bug found during the
H3-6-A audit, not a hypothetical. Idempotent — repeating this for a user
with nothing left is a safe no-op, required for saga step retry.
"""

import uuid

from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from sendlo_shared.cache import whatsapp_account_cache_key
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.admin_purge_service")


class AdminPurgeService:
    def __init__(
        self,
        *,
        account_repo: WhatsAppAccountRepository,
        conversation_repo: ConversationRepository,
        message_repo: ConversationMessageRepository,
        redis_client: RedisClient,
        outbound_sends_repo: WhatsAppOutboundSendRepository,
    ) -> None:
        self._accounts = account_repo
        self._conversations = conversation_repo
        self._messages = message_repo
        self._redis = redis_client
        self._outbound_sends = outbound_sends_repo

    async def list_phone_number_ids(self, user_id: uuid.UUID) -> list[str]:
        """Sendlo V1.1.3: the user's WhatsApp phone-number ids — resolved by
        admin-service's worker BEFORE this purge so webhook-service can
        delete those numbers' raw inbound events."""
        return sorted({a.phone_number_id for a in await self._accounts.list_for_user(user_id)})

    async def purge_user(self, user_id: uuid.UUID) -> dict:
        accounts = await self._accounts.list_locked_for_user(user_id)

        # Sendlo V1.1.3: clear the shared routing cache FIRST and strictly.
        # Previously this ran after the account rows were deleted and was
        # best-effort: a Redis failure still reported success, and a retry
        # could never fix it (the phone-number ids were gone with the rows).
        # Now a failure raises before anything is deleted, the request's
        # transaction rolls back, and the saga step is retried.
        cache_cleared = 0
        for account in accounts:
            await self._redis.delete(whatsapp_account_cache_key(account.phone_number_id))
            cache_cleared += 1

        # H3-6-P0: must run before both message and conversation deletion —
        # see module docstring for the FK ordering reason.
        outbound_sends_deleted = await self._outbound_sends.delete_for_user(user_id)
        messages_deleted = await self._messages.delete_for_user(user_id)
        conversations_deleted = await self._conversations.delete_for_user(user_id)
        accounts_deleted = await self._accounts.delete_for_user(user_id)

        return {
            "whatsapp_accounts_found": len(accounts),
            "whatsapp_accounts_deleted": accounts_deleted,
            "conversations_deleted": conversations_deleted,
            "conversation_messages_deleted": messages_deleted,
            # H3-6-P0 — additive key, existing keys/order unchanged.
            "whatsapp_outbound_sends_deleted": outbound_sends_deleted,
            "account_cache_entries_cleared": cache_cleared,
            # Manually entered System User tokens: the Cloud API offers no
            # revocation call used by this integration; tokens are destroyed
            # locally with the account rows (see module docstring).
            "meta_token_revocation": "not_supported_by_integration",
        }
