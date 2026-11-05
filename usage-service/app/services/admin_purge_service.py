"""One step of admin-service's account-deletion saga (Sendlo V1.1.3,
docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §5.5): remove every usage
record linked to a user.

- `usage.usage_ledger` rows (deleted first: they reference periods),
- `usage.usage_periods` rows,
- the shared Redis usage counters `usage:{user_id}:{metric}:{period}`
  (`sendlo_shared.usage.gate.usage_counter_key`).

Idempotent: a repeat call for a user with nothing left returns zero counts
and succeeds. Fails (raises) rather than reporting success if Redis cannot
be cleaned — the saga then retries. Logs counts only.
"""

import uuid

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.usage_ledger import UsageLedger
from app.models.usage_period import UsagePeriod
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("usage-service.admin_purge_service")


class AdminPurgeService:
    def __init__(self, *, session: AsyncSession, redis_client: RedisClient) -> None:
        self._session = session
        self._redis = redis_client

    async def purge_user(self, user_id: uuid.UUID) -> dict[str, int]:
        ledger = await self._session.execute(delete(UsageLedger).where(UsageLedger.user_id == user_id))
        periods = await self._session.execute(delete(UsagePeriod).where(UsagePeriod.user_id == user_id))
        await self._session.flush()

        counters = 0
        # Exact prefix of `usage_counter_key` — never a broader pattern.
        async for key in self._redis.client.scan_iter(match=f"usage:{user_id}:*", count=500):
            counters += await self._redis.client.delete(key)

        result = {
            "usage_ledger_deleted": ledger.rowcount or 0,
            "usage_periods_deleted": periods.rowcount or 0,
            "usage_counters_deleted": counters,
        }
        logger.info("usage.user_purged", extra=result)
        return result
