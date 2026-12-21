"""Audit XS-01: a Google account that was disconnected by one Sendlo user and is now connected by another.

The row keeps its locations and history, but nothing the previous owner authorised or queued may act for the new one.
`stop_previous_owner_work` runs in the SAME transaction that changes `gmb_accounts.user_id`, under that row's lock, so
the new owner and the stopped work become visible together or not at all. For every location of the account it:

  * revokes unrevoked reply and post automation consents (kept as records; `revoked_by_user_id` stays NULL because no
    user revoked them) and turns automatic replies and posts off like a revoke does: their modes go back to "approval
    required". The location's general switch is left alone, because off would also refuse the new owner's own drafts;
  * cancels live post series, their open occurrences and every waiting post schedule; returns system-approved posts to
    draft. Posts the previous owner approved stay approved, but only an explicit publish by the new owner sends them;
  * cancels audit schedules and withdraws their not yet started run;
  * fails QUEUED photo uploads (`OWNERSHIP_CHANGED`);
  * deletes the stored Google performance data (Task 16; a temporary copy that the next sync fetches again).

Work a worker has already claimed is left to that worker, which compares the owner again before it calls Google
(`LocationPhotoPublisher.run`, `GmbPostScheduleService._execute_claimed`); fixes have had such a check all along
(`fix/executor.py`). No other row is deleted except a queued audit run, which holds no data. Whether the new owner should see
the previous owner's history is a product decision that this module doesn't touch.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import (
    OPEN_OCCURRENCE_STATUSES,
    GmbAuditScheduleStatus,
    GmbLocationPhotoStatus,
    GmbPostAutomationHoldReason,
    GmbPostAutomationMode,
    GmbPostScheduleStatus,
    GmbPostSeriesOccurrenceStatus,
    GmbPostSeriesStatus,
    GmbReplyMode,
)
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.models.gmb_location import GmbLocation
from app.models.gmb_location_photo import GmbLocationPhoto
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.models.reply_automation_consent import GmbReplyAutomationConsent
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_performance_repository import GmbPerformanceRepository
from app.services.location_photo_service import FAILURES
from app.services.post_automation_service import withdraw_auto_approvals
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.ownership_transition")

OWNERSHIP_CHANGED = "OWNERSHIP_CHANGED"
_CANCELLED_MESSAGE = "The Google account moved to another Sendlo user, so this was cancelled"


async def stop_previous_owner_work(session: AsyncSession, *, account_id: uuid.UUID) -> dict[str, int]:
    """See the module docstring. Doesn't commit. Returns counts per kind of work."""
    location_ids = list(await session.scalars(select(GmbLocation.id).where(GmbLocation.gmb_account_id == account_id)))
    if not location_ids:
        return {}
    now = func.now()
    counts: dict[str, int] = {}

    async def apply(name: str, model, *where, **values) -> list[uuid.UUID]:
        rows = list(await session.scalars(
            update(model).where(model.gmb_location_id.in_(location_ids), *where).values(**values, updated_at=now)
            .returning(model.id).execution_options(synchronize_session=False)
        ))
        counts[name] = len(rows)
        return rows

    # Lock order: series -> occurrences -> settings -> consents -> posts/schedules, as pause/cancel and the
    # auto-approval gate take them.
    await apply(
        "post_series_cancelled", GmbPostSeries,
        GmbPostSeries.status.in_((GmbPostSeriesStatus.ACTIVE.value, GmbPostSeriesStatus.PAUSED.value)),
        status=GmbPostSeriesStatus.CANCELLED.value, cancelled_at=now, next_materialize_at=None,
        version=GmbPostSeries.version + 1,
    )
    open_statuses = [s for s in OPEN_OCCURRENCE_STATUSES if s != GmbPostSeriesOccurrenceStatus.PUBLISHING.value]
    await apply(  # clearing the token makes a generation in flight lose its claim
        "series_occurrences_cancelled", GmbPostSeriesOccurrence, GmbPostSeriesOccurrence.status.in_(open_statuses),
        status=GmbPostSeriesOccurrenceStatus.CANCELLED.value, failure_reason=OWNERSHIP_CHANGED,
        failure_message=_CANCELLED_MESSAGE, generation_lock_token=None,
    )
    await apply(
        "automatic_replies_disabled", GmbAutomationSettings,
        GmbAutomationSettings.reply_mode == GmbReplyMode.AUTO_4_5.value,
        reply_mode=GmbReplyMode.APPROVAL_REQUIRED.value,
    )
    await apply(
        "automatic_posts_disabled", GmbAutomationSettings,
        GmbAutomationSettings.post_mode == GmbPostAutomationMode.AUTO_SERIES.value,
        post_mode=GmbPostAutomationMode.APPROVAL_REQUIRED.value,
    )
    for name, model in (("reply_consents_revoked", GmbReplyAutomationConsent),
                        ("post_consents_revoked", GmbPostAutomationConsent)):
        await apply(name, model, model.revoked_at.is_(None), revoked_at=now)
    counts["auto_approvals_withdrawn"] = 0
    for location_id in location_ids:
        withdrawn = await withdraw_auto_approvals(
            session, location_id=location_id, reason=GmbPostAutomationHoldReason.CONSENT_REVOKED.value
        )
        counts["auto_approvals_withdrawn"] += withdrawn["withdrawn"]
    await apply(
        "post_schedules_cancelled", GmbPostSchedule, GmbPostSchedule.status == GmbPostScheduleStatus.SCHEDULED.value,
        status=GmbPostScheduleStatus.CANCELLED.value, cancelled_at=now, failure_reason=OWNERSHIP_CHANGED,
        failure_message=_CANCELLED_MESSAGE, version=GmbPostSchedule.version + 1,
    )
    audit_schedule_ids = await apply(
        "audit_schedules_cancelled", GmbAuditSchedule,
        GmbAuditSchedule.status.in_((GmbAuditScheduleStatus.ACTIVE.value, GmbAuditScheduleStatus.PAUSED.value)),
        status=GmbAuditScheduleStatus.CANCELLED.value, cancelled_at=now, next_run_at=None,
        version=GmbAuditSchedule.version + 1,
    )
    audits = GmbAuditRepository(session)
    counts["queued_audit_runs_withdrawn"] = sum(
        [await audits.withdraw_queued_for_schedule(schedule_id) for schedule_id in audit_schedule_ids]
    )
    message, retryable = FAILURES[OWNERSHIP_CHANGED]
    await apply(
        "photo_uploads_failed", GmbLocationPhoto, GmbLocationPhoto.status == GmbLocationPhotoStatus.QUEUED.value,
        status=GmbLocationPhotoStatus.FAILED.value, next_attempt_at=None, failure_reason=OWNERSHIP_CHANGED,
        failure_message=message, failure_retryable=retryable,
    )
    # Task 16: Google performance data read with the previous owner's access is not shown to the new one.
    deleted = await GmbPerformanceRepository(session).delete_for_locations(location_ids)
    counts["performance_rows_deleted"] = sum(deleted.values())
    logger.warning("gmb_account.ownership_changed", extra={
        "gmb_account_id": str(account_id), "locations": len(location_ids), **counts,
    })
    return counts
