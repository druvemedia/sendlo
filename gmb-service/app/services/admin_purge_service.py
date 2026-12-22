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
   `connected=False`. The account rows are locked from the first read to the
   commit, and read back afterwards: a row that still holds anything fails the
   step (audit AD-08). A token refresh that was already talking to Google
   finds the row detached and discards its token
   (`GmbAccountRepository.lock_unless_detached`).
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
   (`ACCOUNT_DELETED`); GMB-AUTOFIX-P2: open description fixes (GENERATING,
   PROPOSED, APPROVED, STALE, UNKNOWN) CANCELLED with `ACCOUNT_DELETED`, one
   append-only event each. In-flight PUBLISHING/UPLOADING/GENERATING work, and
   EXECUTING / ACCEPTED_PENDING_GOOGLE fixes, are left to their worker, which
   can no longer reach Google (no credentials) and fails them safely.
5. Delete only transient OAuth `state` rows, (Task 16) the temporary copy of Google performance data and
   (Unified Notifications Phase 1) the user's rows in the event outbox.
6. Report retained row counts and the content left on Google (posts,
   review replies, and — H1, 2026-11-24 — business descriptions and, counted
   separately (audit AD-08), services written by Sendlo fixes) without
   claiming it was removed. A fix whose Google outcome
   was never confirmed is reported as `outcome_unknown`, never as resolved.

Logs counts only, never tokens, Google resource ids, keys or text.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, delete, exists, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.base import Base
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit_fix import FIX_KIND_DESCRIPTION, FIX_KIND_SERVICE_ITEMS
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import DETACHED_GOOGLE_USER_PREFIX, GmbAccountRepository
from sendlo_shared.exceptions import AppException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.account_deletion")

_SCHEMA = Base.metadata.schema
D6_DECISION = (
    "Product decision D6 (2026-11-06): account deletion removes the account and its access; historical "
    "business data is retained and is not reassigned to any other account"
)
D1_RETENTION_PERIOD = "open — pending legal decision D1 (no period has been set)"

#: GMB-AUTOFIX-P2: fix statuses the deletion step cancels. EXECUTING / ACCEPTED_PENDING_GOOGLE are left to the
#: fix worker, whose pre-write checks fail them once credentials are gone (no Google write is possible).
_OPEN_FIX_STATUSES = ("GENERATING", "PROPOSED", "APPROVED", "STALE", "UNKNOWN")

#: Report key per kind of fix. A kind added later is reported under its own name, never mixed into these.
_FIX_REPORT_KEYS = {FIX_KIND_DESCRIPTION: "description_fixes", FIX_KIND_SERVICE_ITEMS: "services_fixes"}


class CredentialsNotClearedException(AppException):
    """A Google account row still held credentials after they were cleared: the step fails and is retried, rather
    than reporting a deletion that didn't happen."""

    error_code = "CREDENTIALS_NOT_CLEARED"


@dataclass(frozen=True)
class ChildOf:
    """Rows belong to `parent` through an ON DELETE CASCADE foreign key; retained while the parent is, and counted
    in the deletion report through the parent's location."""

    parent: str


@dataclass(frozen=True)
class Exempt:
    """Not per-user history of this service; `reason` says why the deletion step does not touch it."""

    reason: str


RETAINED = "RETAINED"  # kept unchanged (D6) and counted in the report
STOPPED = "STOPPED"  # kept (D6) and counted, but the deletion step stops its future/open work or access
DELETED = "DELETED"  # removed by the deletion step

#: Audit M2 (2026-11-24): the deletion policy of EVERY table in the `gmb` schema. A test asserts this map's keys
#: equal the schema's tables exactly, so a new table cannot be added (and a removed one cannot linger) without an
#: explicit, reviewed classification.
TABLE_DELETION_POLICY: dict[str, str | ChildOf | Exempt] = {
    # Identity and access
    "gmb_accounts": STOPPED,  # credentials destroyed, Google identity detached; row kept, never reassigned
    "gmb_locations": RETAINED,
    "oauth_states": DELETED,  # transient OAuth state only
    # Task 16: a temporary copy of Google Content (30-day limit), not Sendlo history; Google still has it.
    "gmb_performance_daily": DELETED,
    "gmb_performance_keywords": DELETED,
    "gmb_performance_sync": DELETED,
    # Unified Notifications Phase 1: transient copies of outcome events (identifiers only) waiting to be published.
    "gmb_event_outbox": DELETED,
    "account_restriction_snapshot": Exempt(
        "service-wide cache of auth-service's restricted-user set, rewritten on every sync; holds no GMB history "
        "and is not keyed by this user's data"
    ),
    "account_restriction_worker_status": Exempt(
        "which of this service's worker processes enforce account restrictions; holds no user data"
    ),
    # History kept as-is (D6)
    "gmb_reviews": RETAINED,
    "gmb_reply_generation_attempts": RETAINED,
    "gmb_post_generation_attempts": RETAINED,
    "gmb_post_google_actions": RETAINED,  # FK to its post has no cascade, so it is plain retained history
    "gmb_business_context": RETAINED,
    "gmb_audits": RETAINED,
    "gmb_audit_actions": RETAINED,
    "gmb_owner_services": RETAINED,
    "gmb_location_photo_batches": RETAINED,  # audit M2: upload-batch records (location-scoped), kept with photos
    "gmb_post_series_create_keys": RETAINED,  # audit M2: series-create idempotency records, kept with the series
    # History kept, open work / access stopped
    "gmb_reply_automation_consents": STOPPED,
    "gmb_post_automation_consents": STOPPED,
    "gmb_automation_settings": STOPPED,
    "gmb_post_schedules": STOPPED,
    "gmb_post_series": STOPPED,
    "gmb_post_series_occurrences": STOPPED,
    "gmb_audit_schedules": STOPPED,
    "gmb_location_photos": STOPPED,
    "gmb_audit_fixes": STOPPED,
    # Children
    "gmb_audit_fix_events": ChildOf("gmb_audit_fixes"),
    # GMB-AUTOFIX M2.5: two-person manual-resolution history of W5 fixes. Append-only and undeletable (database
    # triggers; its fix FK is ON DELETE RESTRICT, not a cascade): retained unchanged and counted.
    "gmb_audit_fix_resolutions": RETAINED,
}

#: Tables reported OUTSIDE the per-table counts (as `gmb_accounts` / `gmb_locations` totals).
_REPORTED_SEPARATELY = ("gmb_accounts", "gmb_locations")

#: Tables whose rows are retained and counted in the report: every RETAINED / STOPPED / CHILD_OF table.
_RETAINED_TABLES = [
    name for name, policy in TABLE_DELETION_POLICY.items()
    if (policy in (RETAINED, STOPPED) or isinstance(policy, ChildOf)) and name not in _REPORTED_SEPARATELY
]


_NO_FIXES = {"applied": 0, "accepted_pending_google": 0, "outcome_unknown": 0}


def _object_retention() -> dict[str, str]:
    """What happens to stored files after this step (audit AD-08). The step deletes none, but two sweeps that run for
    every account keep running and do delete some later."""
    settings = get_settings()
    return {
        "logos": "retained",
        "location_photos": "not deleted by this step. The photo sweep deletes Sendlo's private copy "
        f"{settings.gmb_location_photo_local_retention_days} days after the photo was published to Google or removed "
        "from it; copies of photos that were never published are retained",
        "post_images": "not deleted by this step. The post image sweep deletes a generated image "
        f"{settings.gmb_post_image_retention_days} days after it was generated",
    }


def _t(name: str):
    return Base.metadata.tables[f"{_SCHEMA}.{name}"]


class AdminPurgeService:
    """Kept under its V1.1.3 name for wiring stability; the stores are no
    longer used (D6 retains every object)."""

    def __init__(self, *, session: AsyncSession, google_client, post_image_store=None, photo_store=None) -> None:
        self._session = session
        self._google = google_client

    async def purge_user(self, user_id: uuid.UUID) -> dict:
        # Locked until this transaction ends: the tokens revoked and cleared below are the ones that are stored.
        accounts = await GmbAccountRepository(self._session).lock_all_for_user(user_id)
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
        credentials_destroyed = await self._verify_credentials_cleared(account_ids)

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
            stopped["fixes_cancelled"] = await self._cancel_open_fixes(location_ids)

        # 5. Transient OAuth state only.
        oauth_states = _t("oauth_states")
        oauth_deleted = (
            await self._session.execute(delete(oauth_states).where(oauth_states.c.user_id == user_id))
        ).rowcount or 0
        # Task 16: and the temporary copy of Google performance data.
        performance_deleted = {
            table.name: (
                await self._session.execute(delete(table).where(table.c.gmb_location_id.in_(location_ids)))
            ).rowcount or 0
            for table in (_t("gmb_performance_daily"), _t("gmb_performance_keywords"), _t("gmb_performance_sync"))
        }
        # Unified Notifications Phase 1: this user's outcome events not yet published (and published ones not yet
        # pruned). Keyed by the event's owner, not by location: a retained location's history stays untouched.
        outbox = _t("gmb_event_outbox")
        outbox_deleted = (
            await self._session.execute(delete(outbox).where(outbox.c.user_id == str(user_id)))
        ).rowcount or 0
        await self._session.flush()

        # 6. Retention record + what stays on Google.
        retained: dict[str, int] = {"gmb_accounts": len(accounts), "gmb_locations": len(location_ids)}
        published_posts = review_replies = 0
        fixes_on_google = {key: dict(_NO_FIXES) for key in _FIX_REPORT_KEYS.values()}
        if location_ids:
            for name in _RETAINED_TABLES:
                table = _t(name)
                retained[name] = await self._count_for_locations(table, location_ids)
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
            fixes_on_google = await self._fixes_on_google(location_ids)

        result = {
            "gmb_accounts_found": len(accounts),
            "gmb_locations_found": len(location_ids),
            "google_token_revocation": revocation,
            "credentials_destroyed": credentials_destroyed,
            "google_identity_detached": {"now": detached_now, "total": len(accounts)},
            "future_actions_stopped": stopped,
            "deleted": {"oauth_states": oauth_deleted, **performance_deleted, "gmb_event_outbox": outbox_deleted},
            "retained": {"counts": retained, "objects": _object_retention(),
                         "reason": D6_DECISION, "retention_period": D1_RETENTION_PERIOD},
            "left_on_google": {
                "published_posts": published_posts,
                "review_replies": review_replies,
                **fixes_on_google,
                "reason": "content published to the Google Business Profile is not removed; unpublishing is an "
                "open policy decision (final audit §7 item 3)",
                "fixes_note": "applied = live at Sendlo's last read; accepted_pending_google = accepted, "
                "still under Google's review at the last read; outcome_unknown = Google may or may not have applied "
                "it and the outcome was never confirmed (it is not resolved by this deletion)",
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

    async def _verify_credentials_cleared(self, account_ids: list[uuid.UUID]) -> int:
        """Reads the rows back from the database, not from the objects just changed, and returns how many hold no
        credentials. Anything else fails the step."""
        if not account_ids:
            return 0
        rows = (await self._session.execute(
            select(GmbAccount.access_token, GmbAccount.refresh_token, GmbAccount.token_expires_at, GmbAccount.scope,
                   GmbAccount.email, GmbAccount.connected, GmbAccount.google_user_id)
            .where(GmbAccount.id.in_(account_ids))
        )).all()
        cleared = sum(
            not any((r.access_token, r.refresh_token, r.token_expires_at, r.scope, r.email, r.connected))
            and r.google_user_id.startswith(DETACHED_GOOGLE_USER_PREFIX)
            for r in rows
        )
        if cleared != len(account_ids):
            logger.error("gmb.credentials_not_cleared", extra={"accounts": len(account_ids), "cleared": cleared})
            raise CredentialsNotClearedException("Google credentials could not be confirmed as cleared")
        return cleared

    async def _count_for_locations(self, table, location_ids: list[uuid.UUID]) -> int:
        """Rows of `table` belonging to these locations: directly by `gmb_location_id`, or (audit M2) through the one
        foreign key to a location-scoped parent — previously such child tables were always reported as 0."""
        if "gmb_location_id" in table.c:
            stmt = select(func.count()).select_from(table).where(table.c.gmb_location_id.in_(location_ids))
        else:
            fk = next((fk for fk in table.foreign_keys if "gmb_location_id" in fk.column.table.c), None)
            if fk is None:
                return 0
            parent = fk.column.table
            stmt = (select(func.count()).select_from(table).join(parent, fk.column == fk.parent)
                    .where(parent.c.gmb_location_id.in_(location_ids)))
        return int(await self._session.scalar(stmt) or 0)

    async def _fixes_on_google(self, location_ids: list[uuid.UUID]) -> dict[str, dict[str, int]]:
        """H1: what Sendlo fixes wrote, or may have written, to Google for these locations, per kind of fix (business
        descriptions and services are different content on Google; audit AD-08). Derived from durable state (status + the append-only event log), so a repeated purge reports the same numbers:
          * `applied` — APPLIED (matched at Sendlo's last read);
          * `accepted_pending_google` — ACCEPTED_PENDING_GOOGLE (Google accepted it; review not finished);
          * `outcome_unknown` — every other fix that is, or ever was, UNKNOWN or ACCEPTED_PENDING_GOOGLE without a
            later read proving it is not live (REVERTED_BY_GOOGLE / STALE), plus a write in flight right now
            (EXECUTING after the write started). Includes UNKNOWN fixes this step cancels: cancelling them stops the
            work, it does not tell us what Google did. Deliberately conservative: "may be live" is never reported as
            "not live"."""
        fixes, events = _t("gmb_audit_fixes"), _t("gmb_audit_fix_events")
        in_locations = fixes.c.gmb_location_id.in_(location_ids)
        uncertain = ("UNKNOWN", "ACCEPTED_PENDING_GOOGLE")
        ever_uncertain = exists().where(
            events.c.fix_id == fixes.c.id, or_(events.c.to_status.in_(uncertain), events.c.from_status.in_(uncertain))
        )

        outcomes = {
            "applied": fixes.c.status == "APPLIED",
            "accepted_pending_google": fixes.c.status == "ACCEPTED_PENDING_GOOGLE",
            "outcome_unknown": and_(
                fixes.c.status.not_in(("APPLIED", "ACCEPTED_PENDING_GOOGLE", "REVERTED_BY_GOOGLE", "STALE")),
                or_(fixes.c.status == "UNKNOWN", ever_uncertain,
                    and_(fixes.c.status == "EXECUTING", fixes.c.google_request_started_at.is_not(None))),
            ),
        }
        report = {key: dict(_NO_FIXES) for key in _FIX_REPORT_KEYS.values()}
        rows = await self._session.execute(
            select(fixes.c.fix_kind, *(func.count().filter(cond).label(name) for name, cond in outcomes.items()))
            .where(in_locations).group_by(fixes.c.fix_kind)
        )
        for row in rows.mappings():
            kind = row["fix_kind"]
            report[_FIX_REPORT_KEYS.get(kind, f"{kind.lower()}_fixes")] = {name: int(row[name]) for name in outcomes}
        return report

    async def _cancel_open_fixes(self, location_ids: list[uuid.UUID]) -> int:
        """GMB-AUTOFIX-P2: open fixes -> CANCELLED (`ACCOUNT_DELETED`) with one event each. Rows are retained (D6).
        Idempotent: a second run finds nothing open."""
        fixes, events = _t("gmb_audit_fixes"), _t("gmb_audit_fix_events")
        open_rows = (await self._session.execute(
            select(fixes.c.id, fixes.c.status)
            .where(fixes.c.gmb_location_id.in_(location_ids), fixes.c.status.in_(_OPEN_FIX_STATUSES))
            .with_for_update()
        )).all()
        if not open_rows:
            return 0
        ids = [r.id for r in open_rows]
        await self._session.execute(
            update(fixes).where(fixes.c.id.in_(ids))
            .values(status="CANCELLED", failure_code="ACCOUNT_DELETED", failure_retryable=False, next_attempt_at=None,
                    claim_token=None, completed_at=func.now(), updated_at=func.now(), version=fixes.c.version + 1)
        )
        await self._session.execute(insert(events), [
            {"id": uuid.uuid4(), "fix_id": r.id, "from_status": r.status, "to_status": "CANCELLED", "actor": "SYSTEM",
             "code": "ACCOUNT_DELETED"} for r in open_rows
        ])
        return len(ids)
