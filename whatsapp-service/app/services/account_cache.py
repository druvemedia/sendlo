"""Writes the `whatsapp_account:by_phone_number_id:*` Redis mapping
webhook-service's outbox worker resolves incoming WhatsApp webhook events
against (see `sendlo_shared.cache.whatsapp_account`).

`whatsapp_accounts` is the authority; Redis is a copy that can be lost.
`sync_account_mapping` writes one entry from the committed row (connect,
disconnect), and `reconcile_account_cache` repairs every missing or wrong
entry. The inbound consumer runs the latter every minute, far inside the
~2 hours webhook-service keeps retrying an event it can't route, so a lost
cache delays messages instead of losing them (WA-2, audit I-3).

No TTL on entries — an account left untouched must not drop out of Redis by
itself (see instagram-service's own module docstring for why a TTL here was
tried and reverted).
"""

import json
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.whatsapp_account import WhatsAppAccount
from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.database import Database
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.account_cache")

_BATCH_SIZE = 500


def _entry(*, user_id: uuid.UUID, account_id: uuid.UUID, connected: bool) -> dict:
    return WhatsAppAccountCacheEntry(
        user_id=str(user_id), whatsapp_account_id=str(account_id), connected=connected
    ).model_dump()


async def sync_account_mapping(session: AsyncSession, redis_client: RedisClient, account_id: uuid.UUID) -> bool:
    """Copy one account's committed state to Redis. Returns False if the account no longer exists.

    The row stays share-locked while Redis is written (until the caller commits), so a concurrent connect,
    disconnect or purge can't change the account in between and leave an older state in the cache.
    """
    account = await session.scalar(
        select(WhatsAppAccount)
        .where(WhatsAppAccount.id == account_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if account is None:
        return False
    await redis_client.set_json(
        whatsapp_account_cache_key(account.phone_number_id),
        _entry(user_id=account.user_id, account_id=account.id, connected=account.connected),
    )
    return True


def _matches(raw: str | None, expected: dict) -> bool:
    try:
        return raw is not None and json.loads(raw) == expected
    except ValueError:
        return False


async def reconcile_account_cache(database: Database, redis_client: RedisClient) -> dict[str, int]:
    """Repair every missing, stale or unreadable entry. Only reads when nothing is wrong."""
    checked = repaired = 0
    last_id: uuid.UUID | None = None
    while True:
        stmt = (
            select(
                WhatsAppAccount.id, WhatsAppAccount.phone_number_id, WhatsAppAccount.user_id, WhatsAppAccount.connected
            )
            .order_by(WhatsAppAccount.id)
            .limit(_BATCH_SIZE)
        )
        if last_id is not None:
            stmt = stmt.where(WhatsAppAccount.id > last_id)
        async with database.session_scope() as session:
            rows = (await session.execute(stmt)).all()
        if not rows:
            break
        last_id = rows[-1].id
        checked += len(rows)

        cached = await redis_client.client.mget([whatsapp_account_cache_key(row.phone_number_id) for row in rows])
        for row, raw in zip(rows, cached, strict=True):
            if _matches(raw, _entry(user_id=row.user_id, account_id=row.id, connected=row.connected)):
                continue
            async with database.session_scope() as session:
                repaired += await sync_account_mapping(session, redis_client, row.id)

    if repaired:
        logger.warning("whatsapp_account_cache.repaired", extra={"checked": checked, "repaired": repaired})
    return {"checked": checked, "repaired": repaired}
