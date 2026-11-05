"""gmb-service's step in admin-service's account-deletion saga (Sendlo V1.1,
product decision D6 of 2026-11-06).

D6: **account deletion removes the account and its access; it does not
delete historical business data.** Locations, synced Google reviews, review
replies, posts (drafts and published), post and reply generation attempts,
business context, audits, owner services, photos and every stored object
(logos, photos, thumbnails) are RETAINED.

What this step does (one request transaction; any failure → rollback → the
saga retries; idempotent):

1. REVOKE each Google grant (refresh token if held, else access token) via
   `revoke_token_for_deletion`, before anything else changes.
   "already_invalid" (revoked or expired) is an acceptable end state; any
   other failure raises.
2. DESTROY local credentials: access token blanked (the column is NOT NULL),
   refresh token, expiry, scope and the Google account email cleared,
   `connected=False`.
3. DETACH the retained account from the Google identity: `google_user_id`
   (the globally-unique natural key that `upsert_by_google_user_id` uses on
   connect) becomes `deleted-account:<row id>`. Without this, ANY Sendlo
   user later connecting the same Google identity (for example the same
   person re-registered with the same email) would take over this row
   (`account.user_id = user_id`) and with it every retained location,
   review, reply and post. After detaching, such a connect creates a NEW
   account row with new locations; the retained history stays keyed to the
   deleted identity and is reachable by nobody on the owner side.
4. STOP future actions: unrevoked reply and post automation consents are
   revoked (rows kept, as their model requires); automation settings
   disabled; SCHEDULED post schedules, live series, not-yet-claimed
   occurrences and audit schedules cancelled; QUEUED photo uploads failed
   (`ACCOUNT_DELETED`). In-flight PUBLISHING/UPLOADING/GENERATING work is left
   to its worker, which can no longer reach Google (no credentials).
5. Delete only transient OAuth `state` rows.
6. Report retained row counts and the content left on Google (posts,
   review replies) without claiming it was removed.

Logs counts only, never tokens, Google resource ids, keys or text.
"""

import uuid

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import Base
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.account_deletion")

_SCHEMA = Base.metadata.schema
DETACHED_GOOGLE_USER_PREFIX = "deleted-account:"
D6_DECISION = (
    "Product decision D6 (2026-11-06): account deletion removes the account and its access; historical "
    "business data is retained and is not reassigned to any other account"
)
D1_RETENTION_PERIOD = "open — pending legal decision D1 (no period has been set)"

#: Location-scoped tables whose rows are RETAINED (counted for the record).
_RETAINED_TABLES = [
    "gmb_reviews",
    "gmb_reply_generation_attempts",
    "gmb_post_generation_attempts",
    "gmb_post_google_actions",
    "gmb_post_schedules",
    "gmb_post_series",
    "gmb_post_series_occurrences",
    "gmb_business_context",
    "gmb_audits",
    "gmb_audit_actions",
    "gmb_audit_schedules",
    "gmb_location_photos",
    "gmb_owner_services",
    "gmb_reply_automation_consents",
    "gmb_post_automation_consents",
    "gmb_automation_settings",
]


def _t(name: str):
    return Base.metadata.tables[f"{_SCHEMA}.{name}"]


class AdminPurgeService:
    """Kept under its V1.1.3 name for wiring stability; the stores are no
    longer used (D6 retains every object)."""

    def __init__(self, *, session: AsyncSession, google_client, post_image_store=None, photo_store=None) -> None:
        self._session = session
        self._google = google_client

    async def purge_user(self, user_id: uuid.UUID) -> dict:
        accounts = list(await self._session.scalars(select(GmbAccount).where(GmbAccount.user_id == user_id)))
        account_ids = [a.id for a in accounts]
        location_ids = (
            list(await self._session.scalars(select(GmbLocation.id).where(GmbLocation.gmb_account_id.in_(account_ids))))
            if account_ids
            else []
        )

        # 1. Revoke Google grants (before any local change).
        revocation = {"revoked": 0, "already_invalid": 0, "no_token": 0}
        for account in accounts:
            token = account.refresh_token or account.access_token
            if not token:
                revocation["no_token"] += 1
                continue
            revocation[await self._google.revoke_token_for_deletion(token=token)] += 1

        # 2 + 3. Destroy credentials and detach from the Google identity.
        detached_now = 0
        for account in accounts:
            account.access_token = ""
            account.refresh_token = None
            account.token_expires_at = None
            account.scope = None
            account.email = None
            account.connected = False
            if not account.google_user_id.startswith(DETACHED_GOOGLE_USER_PREFIX):
                account.google_user_id = f"{DETACHED_GOOGLE_USER_PREFIX}{account.id}"
                detached_now += 1
        await self._session.flush()

        # 4. Stop future actions (conditional updates: idempotent).
        stopped: dict[str, int] = {}
        if location_ids:
            now = func.now()
            for name in ("gmb_reply_automation_consents", "gmb_post_automation_consents"):
                table = _t(name)
                stopped[f"{name}_revoked"] = (await self._session.execute(
                    update(table)
                    .where(table.c.gmb_location_id.in_(location_ids), table.c.revoked_at.is_(None))
                    .values(revoked_at=now, revoked_by_user_id=user_id)
                )).rowcount or 0
            settings = _t("gmb_automation_settings")
            stopped["automation_settings_disabled"] = (await self._session.execute(
                update(settings)
                .where(settings.c.gmb_location_id.in_(location_ids), settings.c.status != "AUTOMATION_DISABLED")
                .values(status="AUTOMATION_DISABLED")
            )).rowcount or 0
            schedules = _t("gmb_post_schedules")
            stopped["post_schedules_cancelled"] = (await self._session.execute(
                update(schedules)
                .where(schedules.c.gmb_location_id.in_(location_ids), schedules.c.status == "SCHEDULED")
                .values(status="CANCELLED", cancelled_at=now, version=schedules.c.version + 1)
            )).rowcount or 0
            series = _t("gmb_post_series")
            stopped["post_series_cancelled"] = (await self._session.execute(
                update(series)
                .where(series.c.gmb_location_id.in_(location_ids), series.c.status.in_(("ACTIVE", "PAUSED")))
                .values(status="CANCELLED", cancelled_at=now, next_materialize_at=None, version=series.c.version + 1)
            )).rowcount or 0
            occurrences = _t("gmb_post_series_occurrences")
            stopped["series_occurrences_cancelled"] = (await self._session.execute(
                update(occurrences)
                .where(
                    occurrences.c.gmb_location_id.in_(location_ids),
                    occurrences.c.status.in_(("PENDING_GENERATION", "AWAITING_APPROVAL", "SCHEDULED")),
                )
                .values(status="CANCELLED")
            )).rowcount or 0
            audit_schedules = _t("gmb_audit_schedules")
            stopped["audit_schedules_cancelled"] = (await self._session.execute(
                update(audit_schedules)
                .where(audit_schedules.c.gmb_location_id.in_(location_ids),
                       audit_schedules.c.status.in_(("ACTIVE", "PAUSED")))
                .values(status="CANCELLED", cancelled_at=now, version=audit_schedules.c.version + 1)
            )).rowcount or 0
            photos = _t("gmb_location_photos")
            stopped["photo_uploads_failed"] = (await self._session.execute(
                update(photos)
                .where(photos.c.gmb_location_id.in_(location_ids), photos.c.status == "QUEUED")
                .values(status="FAILED", failure_reason="ACCOUNT_DELETED", failure_retryable=False,
                        next_attempt_at=None, failure_message="The account was deleted; upload not attempted")
            )).rowcount or 0

        # 5. Transient OAuth state only.
        oauth_states = _t("oauth_states")
        oauth_deleted = (
            await self._session.execute(delete(oauth_states).where(oauth_states.c.user_id == user_id))
        ).rowcount or 0
        await self._session.flush()

        # 6. Retention record + what stays on Google.
        retained: dict[str, int] = {"gmb_accounts": len(accounts), "gmb_locations": len(location_ids)}
        published_posts = review_replies = 0
        if location_ids:
            for name in _RETAINED_TABLES:
                table = _t(name)
                retained[name] = int(await self._session.scalar(
                    select(func.count()).select_from(table).where(table.c.gmb_location_id.in_(location_ids))
                ) or 0) if "gmb_location_id" in table.c else 0
            attempts = _t("gmb_post_generation_attempts")
            published_posts = int(await self._session.scalar(
                select(func.count()).select_from(attempts)
                .where(attempts.c.gmb_location_id.in_(location_ids), attempts.c.published_at.is_not(None))
            ) or 0)
            reviews = _t("gmb_reviews")
            review_replies = int(await self._session.scalar(
                select(func.count()).select_from(reviews)
                .where(reviews.c.gmb_location_id.in_(location_ids), reviews.c.google_reply_comment.is_not(None))
            ) or 0)

        result = {
            "gmb_accounts_found": len(accounts),
            "gmb_locations_found": len(location_ids),
            "google_token_revocation": revocation,
            "credentials_destroyed": len(accounts),
            "google_identity_detached": {"now": detached_now, "total": len(accounts)},
            "future_actions_stopped": stopped,
            "deleted": {"oauth_states": oauth_deleted},
            "retained": {"counts": retained, "objects": "all retained (logos, photos, post images)",
                         "reason": D6_DECISION, "retention_period": D1_RETENTION_PERIOD},
            "left_on_google": {
                "published_posts": published_posts,
                "review_replies": review_replies,
                "reason": "content published to the Google Business Profile is not removed; unpublishing is an "
                "open policy decision (final audit §7 item 3)",
            },
        }
        logger.info(
            "gmb.account_access_removed",
            extra={
                "accounts": len(accounts),
                "locations": len(location_ids),
                "tokens_revoked": revocation["revoked"],
                "tokens_already_invalid": revocation["already_invalid"],
                "actions_stopped": sum(stopped.values()),
            },
        )
        return result
