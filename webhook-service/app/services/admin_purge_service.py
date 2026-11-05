"""One step of admin-service's account-deletion saga (Sendlo V1.1.3,
docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md B11 / §5.5).

`webhook.events` stores raw Meta webhook payloads (Instagram comments, DMs,
postbacks; WhatsApp inbound messages/statuses) — including third parties'
message text — keyed by the receiving account, never by Sendlo user id:
  - `instagram_user_id` (Instagram professional account id),
  - `whatsapp_phone_number_id` (WhatsApp Business phone number id).

webhook-service has no way to map a Sendlo user to those ids on its own,
so the caller (admin-service's worker) resolves them from
instagram-service / whatsapp-service BEFORE those services purge their
accounts, and passes them here. Every event for those receiving accounts
is deleted — including still-unpublished outbox rows (the outbox worker's
later update simply matches nothing).

Safety: an empty selector deletes nothing (never "everything"); a request
with no ids is a successful no-op. Idempotent; logs counts only — never
ids, payloads or message text.
"""

from sqlalchemy import delete, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event import Event
from sendlo_shared.logging import get_logger

logger = get_logger("webhook-service.admin_purge_service")


class AdminPurgeService:
    def __init__(self, *, session: AsyncSession) -> None:
        self._session = session

    async def purge_events(self, *, instagram_user_ids: list[str], whatsapp_phone_number_ids: list[str]) -> dict:
        instagram_ids = sorted({i for i in instagram_user_ids if i})
        phone_ids = sorted({i for i in whatsapp_phone_number_ids if i})
        conditions = []
        if instagram_ids:
            conditions.append(Event.instagram_user_id.in_(instagram_ids))
        if phone_ids:
            conditions.append(Event.whatsapp_phone_number_id.in_(phone_ids))
        deleted = 0
        if conditions:
            result = await self._session.execute(delete(Event).where(or_(*conditions)))
            await self._session.flush()
            deleted = result.rowcount or 0
        summary = {
            "webhook_events_deleted": deleted,
            "instagram_accounts_matched": len(instagram_ids),
            "whatsapp_numbers_matched": len(phone_ids),
        }
        logger.info("webhook.events_purged", extra=summary)
        return summary
