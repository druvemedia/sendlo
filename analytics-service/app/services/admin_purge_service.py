"""One step of admin-service's account-deletion saga (Sendlo V1.1.3,
docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md B11 / §5.5): remove every
analytics row linked to a user.

`raw_events.properties` holds each event's FULL payload — including the
email and phone of `user.registered` and the login IP of
`user.logged_in` — so personal data is removed by deleting every raw event
the user is linked to, matched on:
  - `workspace_id` (= user id for every user-scoped event today),
  - `actor_id`, `entity_id` (user as actor / as the entity itself),
  - `properties->>'user_id'` (defensive: payload-level user id).

Per-user aggregates are deleted too: `daily_workspace_metrics` and
`daily_active_entities` (both keyed by `workspace_id`).

Retained, with the reason recorded in the result: `daily_platform_metrics`
— platform-wide daily totals with no user, workspace or account column; a
deleted user's past contribution is not identifiable in them.

Late events (Sendlo V1.1, release-readiness §8): BEFORE deleting, a
pseudonymous tombstone of the user id is written to `purged_subjects`
under the subject's exclusive advisory lock, and every `raw_events` write
path refuses events naming it — so events that arrive after this step
(queued, published by a later saga step, or replayed from a DLQ) cannot
recreate the user's personal data. The tombstone is reported as retained;
its retention period is legal decision D1 (open).

Idempotent; logs counts only.
"""

import uuid

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_active_entity import DailyActiveEntity
from app.models.daily_platform_metric import DailyPlatformMetric
from app.models.daily_workspace_metric import DailyWorkspaceMetric
from app.models.raw_event import RawEvent
from app.services.purged_subjects import lock_and_tombstone
from sendlo_shared.logging import get_logger

logger = get_logger("analytics-service.admin_purge_service")


class AdminPurgeService:
    def __init__(self, *, session: AsyncSession) -> None:
        self._session = session

    async def purge_user(self, user_id: uuid.UUID) -> dict:
        uid = str(user_id)
        # Late-event guard FIRST, under the subject's exclusive lock: any
        # ingest racing with this purge either finished before (its row is
        # deleted below) or waits and then sees the tombstone.
        tombstone_new = await lock_and_tombstone(self._session, user_id)
        raw = await self._session.execute(
            delete(RawEvent).where(
                or_(
                    RawEvent.workspace_id == uid,
                    RawEvent.actor_id == uid,
                    RawEvent.entity_id == uid,
                    RawEvent.properties["user_id"].astext == uid,
                )
            )
        )
        workspace = await self._session.execute(delete(DailyWorkspaceMetric).where(DailyWorkspaceMetric.workspace_id == uid))
        active = await self._session.execute(delete(DailyActiveEntity).where(DailyActiveEntity.workspace_id == uid))
        await self._session.flush()
        platform_rows = await self._session.scalar(select(func.count()).select_from(DailyPlatformMetric))

        result = {
            "raw_events_deleted": raw.rowcount or 0,
            "daily_workspace_metrics_deleted": workspace.rowcount or 0,
            "daily_active_entities_deleted": active.rowcount or 0,
            "retained": {
                "daily_platform_metrics": {
                    "rows_in_table": int(platform_rows or 0),
                    "reason": "anonymous platform-wide daily totals; no user, workspace or account identifier",
                },
                "purged_subject_tombstone": {
                    "new": tombstone_new,
                    "reason": "one-way hash of the user id that blocks late or replayed events from recreating "
                    "this user's analytics data; pseudonymous (recomputable from the UUID), no contact data",
                    "retention_period": "open — pending legal decision D1 (no period has been set)",
                },
            },
        }
        logger.info(
            "analytics.user_purged",
            extra={k: v for k, v in result.items() if k != "retained"},
        )
        return result
