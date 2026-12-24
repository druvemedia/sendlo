"""Task 9B: READ-ONLY report of work left behind by a previous owner of a Google account.

Before Task 9 (audit XS-01), a disconnected Google account reconnected by ANOTHER Sendlo user moved to the new user
with everything the previous user had set up still in place. Task 9 stops that work at the moment of a transfer; this
report finds what earlier transfers left. Sendlo keeps no record of past owners, so it compares who authorised or
created each piece of pending work with the account's CURRENT owner.

    python -m app.scripts.ownership_history_report            # counts per account and in total (JSON)
    python -m app.scripts.ownership_history_report --details  # also the id of every item

It only reads: the transaction is READ ONLY and is rolled back. It changes, deletes and stops nothing. The cleanup
it informs is a separate procedure that needs the owner's explicit approval (docs/operations/runbook.md §5.5).
The runtime safeguards already keep every kind listed here from running for the new owner (§5.5 lists them).

Kinds:
  reply_consents / post_consents  unrevoked automation consents granted by someone other than the current owner
  audit_schedules                 ACTIVE or PAUSED recurring audits set up by someone else
  audits                          audits not finished yet (QUEUED .. AI_ANALYZING) requested by someone else
  photos                          QUEUED or UPLOADING photo uploads by someone else
  post_schedules                  SCHEDULED or PUBLISHING one-time post schedules created by someone else
  post_series                     ACTIVE or PAUSED recurring post series created by someone else
  series_occurrences              open occurrences of such series
  audit_fixes                     fixes still in an active status, requested by someone else
  automatic_replies_without_owner_consent / automatic_posts_without_owner_consent
                                  locations whose automatic mode is on but no unrevoked consent of the current owner
                                  exists (nothing runs automatically for them; listed so the mode can be reviewed)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections import defaultdict

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.log_privacy import install_log_privacy
from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import (
    OPEN_OCCURRENCE_STATUSES,
    GmbAuditScheduleStatus,
    GmbLocationPhotoStatus,
    GmbPostAutomationMode,
    GmbPostScheduleStatus,
    GmbPostSeriesStatus,
    GmbReplyMode,
)
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_fix import ACTIVE_STATUSES as FIX_ACTIVE_STATUSES
from app.models.gmb_audit_fix import GmbAuditFix
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.models.gmb_location import GmbLocation
from app.models.gmb_location_photo import GmbLocationPhoto
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.models.reply_automation_consent import GmbReplyAutomationConsent

_UNFINISHED_AUDIT = ("QUEUED", "COLLECTING", "ANALYZING", "AI_ANALYZING")

KINDS = (
    "reply_consents", "post_consents", "audit_schedules", "audits", "photos", "post_schedules", "post_series",
    "series_occurrences", "audit_fixes", "automatic_replies_without_owner_consent",
    "automatic_posts_without_owner_consent",
)


def _owned_by_other(model, user_column, *where):
    """(account id, current owner, location id, item id, the other user) for each matching row."""
    return (
        select(GmbAccount.id, GmbAccount.user_id, GmbLocation.id, model.id, user_column)
        .join(GmbLocation, GmbLocation.id == model.gmb_location_id)
        .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
        .where(user_column != GmbAccount.user_id, *where)
    )


def _auto_without_owner_consent(mode_column, mode_value, consent_model):
    owner_consent = exists().where(
        consent_model.gmb_location_id == GmbAutomationSettings.gmb_location_id,
        consent_model.revoked_at.is_(None),
        consent_model.granted_by_user_id == GmbAccount.user_id,
    )
    return (
        select(GmbAccount.id, GmbAccount.user_id, GmbLocation.id, GmbAutomationSettings.id, text("NULL::uuid"))
        .join(GmbLocation, GmbLocation.id == GmbAutomationSettings.gmb_location_id)
        .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
        .where(mode_column == mode_value, ~owner_consent)
    )


def _queries() -> dict:
    return {
        "reply_consents": _owned_by_other(
            GmbReplyAutomationConsent, GmbReplyAutomationConsent.granted_by_user_id,
            GmbReplyAutomationConsent.revoked_at.is_(None)),
        "post_consents": _owned_by_other(
            GmbPostAutomationConsent, GmbPostAutomationConsent.granted_by_user_id,
            GmbPostAutomationConsent.revoked_at.is_(None)),
        "audit_schedules": _owned_by_other(
            GmbAuditSchedule, GmbAuditSchedule.user_id,
            GmbAuditSchedule.status.in_((GmbAuditScheduleStatus.ACTIVE.value, GmbAuditScheduleStatus.PAUSED.value))),
        "audits": _owned_by_other(GmbAudit, GmbAudit.user_id, GmbAudit.status.in_(_UNFINISHED_AUDIT)),
        "photos": _owned_by_other(
            GmbLocationPhoto, GmbLocationPhoto.uploaded_by_user_id,
            GmbLocationPhoto.status.in_((GmbLocationPhotoStatus.QUEUED.value, GmbLocationPhotoStatus.UPLOADING.value))),
        "post_schedules": _owned_by_other(
            GmbPostSchedule, GmbPostSchedule.created_by_user_id,
            GmbPostSchedule.status.in_((GmbPostScheduleStatus.SCHEDULED.value, GmbPostScheduleStatus.PUBLISHING.value))),
        "post_series": _owned_by_other(
            GmbPostSeries, GmbPostSeries.created_by_user_id,
            GmbPostSeries.status.in_((GmbPostSeriesStatus.ACTIVE.value, GmbPostSeriesStatus.PAUSED.value))),
        "series_occurrences": _owned_by_other(
            GmbPostSeriesOccurrence, GmbPostSeries.created_by_user_id,
            GmbPostSeriesOccurrence.status.in_(OPEN_OCCURRENCE_STATUSES),
        ).join(GmbPostSeries, GmbPostSeries.id == GmbPostSeriesOccurrence.series_id),
        "audit_fixes": _owned_by_other(GmbAuditFix, GmbAuditFix.user_id, GmbAuditFix.status.in_(FIX_ACTIVE_STATUSES)),
        "automatic_replies_without_owner_consent": _auto_without_owner_consent(
            GmbAutomationSettings.reply_mode, GmbReplyMode.AUTO_4_5.value, GmbReplyAutomationConsent),
        "automatic_posts_without_owner_consent": _auto_without_owner_consent(
            GmbAutomationSettings.post_mode, GmbPostAutomationMode.AUTO_SERIES.value, GmbPostAutomationConsent),
    }


async def collect(session: AsyncSession, *, details: bool = False) -> dict:
    """The report. Runs in `session`'s current transaction after making it READ ONLY; the caller rolls it back."""
    await session.execute(text("SET TRANSACTION READ ONLY"))
    per_account: dict[uuid.UUID, dict] = {}
    totals = dict.fromkeys(KINDS, 0)
    for kind, stmt in _queries().items():
        for account_id, owner_id, location_id, item_id, other_user in (await session.execute(stmt)).all():
            entry = per_account.setdefault(account_id, {
                "gmb_account_id": str(account_id), "current_owner_id": str(owner_id),
                "other_user_ids": set(), "counts": dict.fromkeys(KINDS, 0), "items": defaultdict(list),
            })
            entry["counts"][kind] += 1
            totals[kind] += 1
            if other_user is not None:
                entry["other_user_ids"].add(str(other_user))
            if details:
                entry["items"][kind].append({"id": str(item_id), "gmb_location_id": str(location_id)})
    accounts = []
    for entry in per_account.values():
        entry["other_user_ids"] = sorted(entry["other_user_ids"])
        entry["counts"] = {k: v for k, v in entry["counts"].items() if v}
        if details:
            entry["items"] = dict(entry["items"])
        else:
            del entry["items"]
        accounts.append(entry)
    accounts.sort(key=lambda e: e["gmb_account_id"])
    return {"read_only": True, "affected_accounts": len(accounts), "totals": totals, "accounts": accounts}


async def run(*, details: bool) -> dict:
    from app.db.session import database

    async with database.session_factory() as session:
        try:
            return await collect(session, details=details)
        finally:
            await session.rollback()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--details", action="store_true", help="list the id of every item")
    args = parser.parse_args()
    install_log_privacy()  # a crash prints its traceback without values
    print(json.dumps(asyncio.run(run(details=args.details)), indent=2))


if __name__ == "__main__":
    main()
