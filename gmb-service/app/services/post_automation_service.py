"""GMB-12H-2: consented auto-approval of recurring-series Local Posts — consent,
location mode, the effective-mode rule, and the withdrawal of system approvals.

Three independent switches must ALL be on before the system may approve a post:

    GMB_POST_AUTO_APPROVAL_ENABLED (global, default off)
      -> location: automation status ENABLED + post_mode AUTO_SERIES
         + an active post consent acknowledging the CURRENT consent text
      -> series: approval_mode AUTO

The same rule is re-evaluated (fail closed) when a system-approved post is
about to be scheduled and again at schedule fire time, so a revocation or a
kill switch can never be outrun by queued work.

Withdrawal (consent revoked, post mode set back to APPROVAL_REQUIRED, the
location automation kill switch, a series switched to MANUAL): every
system-approved post of the scope that is still APPROVED has its SCHEDULED
schedule cancelled and returns to an ordinary GENERATED draft awaiting the
owner (`automation_hold_reason` records why; the consent id / check version
stay as evidence). A schedule the worker has already claimed is left to the
fire-time check, which fails it without calling Google. PUBLISHED,
PUBLISH_FAILED and PUBLISH_UNKNOWN posts, and owner-approved posts, are never
touched. Withdrawal runs in the caller's transaction and is idempotent.

Reply automation (`reply_mode`, `gmb_reply_automation_consents`) is not read
or written anywhere in this module.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import (
    AutomationStatus,
    GmbPostApprovedBy,
    GmbPostAutomationHoldReason as H,
    GmbPostAutomationMode,
    GmbPostWorkflowStatus,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.schemas.post_automation import POST_CONSENT_TEXT_VERSION
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_automation")

_WITHDRAW_MESSAGES = {
    H.CONSENT_REVOKED.value: "Post automation consent was revoked, so this automatically approved post was returned for your review",
    H.AUTOMATION_DISABLED.value: "Post automation was turned off, so this automatically approved post was returned for your review",
    H.SERIES_MANUAL.value: "The series now requires your approval, so this automatically approved post was returned for your review",
}
# Schedule cancellation reasons that send the occurrence back to owner review
# (mirrored by the series worker exactly like an owner edit).
WITHDRAWAL_SCHEDULE_REASONS = frozenset(_WITHDRAW_MESSAGES)


def effective_post_mode(
    settings_row: GmbAutomationSettings | None, consent: GmbPostAutomationConsent | None, *, settings: Settings
) -> str:
    """The ONE rule for "may the system approve this location's series posts
    right now"."""
    if (
        settings.gmb_post_auto_approval_enabled
        and settings_row is not None
        and settings_row.status == AutomationStatus.AUTOMATION_ENABLED
        and settings_row.post_mode == GmbPostAutomationMode.AUTO_SERIES.value
        and consent is not None
        and consent.is_active(current_version=POST_CONSENT_TEXT_VERSION)
    ):
        return GmbPostAutomationMode.AUTO_SERIES.value
    return GmbPostAutomationMode.APPROVAL_REQUIRED.value


def ineligibility_reason(
    settings_row: GmbAutomationSettings | None, consent: GmbPostAutomationConsent | None, *, settings: Settings
) -> str | None:
    """`None` when the location authorizes automation, else the classified hold reason."""
    if not settings.gmb_post_auto_approval_enabled:
        return H.AUTOMATION_DISABLED.value
    if settings_row is None:  # never configured: the defaults (enabled, approval required)
        return H.AUTOMATION_NOT_ENABLED.value
    if settings_row.status != AutomationStatus.AUTOMATION_ENABLED:
        return H.AUTOMATION_DISABLED.value
    if settings_row.post_mode != GmbPostAutomationMode.AUTO_SERIES.value:
        return H.AUTOMATION_NOT_ENABLED.value
    if consent is None or not consent.is_active(current_version=POST_CONSENT_TEXT_VERSION):
        return H.CONSENT_UNAVAILABLE.value
    return None


async def automated_approval_still_authorized(
    db: AsyncSession, post: GmbPostGenerationAttempt, *, settings: Settings
) -> str | None:
    """For a SYSTEM-approved post (`approved_by == AUTOMATION_RULE`): `None` if
    the location still authorizes automation under the SAME consent that
    approved it; otherwise `CONSENT_REVOKED` (consent gone / replaced /
    outdated) or `AUTOMATION_DISABLED` (global flag, kill switch, or mode off).
    Owner-approved posts are never passed here."""
    settings_row = await AutomationSettingsRepository(db).get_by_location_id(post.gmb_location_id)
    consent = await GmbPostAutomationConsentRepository(db).get_current(post.gmb_location_id, by_owner=True)
    reason = ineligibility_reason(settings_row, consent, settings=settings)
    if reason == H.CONSENT_UNAVAILABLE.value or (reason is None and consent.id != post.automation_consent_id):
        return H.CONSENT_REVOKED.value
    if reason is not None:
        return H.AUTOMATION_DISABLED.value
    return None


async def withdraw_auto_approvals(
    db: AsyncSession,
    *,
    location_id: uuid.UUID,
    reason: str,
    consent_id: uuid.UUID | None = None,
    series_id: uuid.UUID | None = None,
    post_id: uuid.UUID | None = None,
) -> dict[str, int]:
    """See the module docstring. Does not commit (runs in the caller's
    transaction). Returns counts for the structured log / tests."""
    if reason not in WITHDRAWAL_SCHEDULE_REASONS:  # pragma: no cover - programming error
        raise ValueError(reason)
    P = GmbPostGenerationAttempt
    stmt = select(P).where(
        P.gmb_location_id == location_id,
        P.workflow_status == GmbPostWorkflowStatus.APPROVED.value,
        P.approved_by == GmbPostApprovedBy.AUTOMATION_RULE.value,
    )
    if consent_id is not None:
        stmt = stmt.where(P.automation_consent_id == consent_id)
    if post_id is not None:
        stmt = stmt.where(P.id == post_id)
    if series_id is not None:
        occ_ids = select(GmbPostSeriesOccurrence.id).where(GmbPostSeriesOccurrence.series_id == series_id)
        stmt = stmt.where(P.series_occurrence_id.in_(occ_ids))
    posts = list(await db.scalars(stmt.order_by(P.id).with_for_update().execution_options(populate_existing=True)))

    schedules = GmbPostScheduleRepository(db)
    counts = {"withdrawn": 0, "schedules_cancelled": 0, "left_to_fire_time_check": 0}
    message = _WITHDRAW_MESSAGES[reason]
    for post in posts:
        outcome = await schedules.cancel_scheduled_for_post(post.id, reason=reason, message=message)
        if outcome == "publishing":
            # The worker already claimed it: the fire-time check fails it without
            # calling Google (see `GmbPostScheduleService._execute_claimed`).
            counts["left_to_fire_time_check"] += 1
            continue
        if outcome == "cancelled":
            counts["schedules_cancelled"] += 1
            logger.info(
                "post_auto_schedule_cancelled",
                extra={"post_id": str(post.id), "location_id": str(location_id), "reason": reason},
            )
        post.workflow_status = GmbPostWorkflowStatus.GENERATED.value
        post.approved_title = post.approved_body = post.approved_cta_text = None
        post.approved_cta_action_type = post.approved_cta_url = None
        post.approved_at = None
        post.approved_by = None
        post.automation_hold_reason = reason
        counts["withdrawn"] += 1
    await db.flush()
    if posts:
        logger.info(
            "post_auto_approvals_withdrawn",
            extra={"location_id": str(location_id), "reason": reason, **counts},
        )
    return counts


class PostAutomationService:
    """Owner-facing consent + mode operations. Ownership is checked on every
    call; nothing here generates, approves or publishes a post."""

    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        location_repo: GmbLocationRepository,
        settings_repo: AutomationSettingsRepository,
        consent_repo: GmbPostAutomationConsentRepository,
    ) -> None:
        self._db = db
        self._settings = settings
        self._locations = location_repo
        self._settings_repo = settings_repo
        self._consents = consent_repo

    async def _owned_location_id(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> uuid.UUID:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return location.id

    async def get(self, *, user_id: uuid.UUID, location_id: uuid.UUID):
        owned = await self._owned_location_id(user_id=user_id, location_id=location_id)
        settings_row = await self._settings_repo.get_or_create_default(owned)
        consent = await self._consents.get_current(owned, by_owner=True)
        return settings_row, consent

    async def grant(self, *, user_id: uuid.UUID, location_id: uuid.UUID, consent_text_version: str):
        owned = await self._owned_location_id(user_id=user_id, location_id=location_id)
        if consent_text_version != POST_CONSENT_TEXT_VERSION:
            raise ValidationException("The consent text you acknowledged is out of date. Reload and try again.")
        settings_row = await self._settings_repo.get_or_create_default(owned)
        if settings_row.status != AutomationStatus.AUTOMATION_ENABLED:
            raise ConflictException("Automation is turned off for this location. Turn it on before granting consent.")
        existing = await self._consents.get_current(owned, for_update=True)
        now = utcnow()
        if existing is not None:
            if existing.granted_by_user_id == user_id:
                raise ConflictException(
                    "Post automation consent has already been granted for this location. Revoke it before granting again."
                )
            # Left by a previous owner before audit XS-01 was fixed: it authorises nothing, so retire it.
            existing.revoked_at = now
            existing.revoked_by_user_id = user_id
            await self._consents.save(existing)
            await withdraw_auto_approvals(
                self._db, location_id=owned, reason=H.CONSENT_REVOKED.value, consent_id=existing.id
            )
        try:
            consent = await self._consents.create(
                gmb_location_id=owned, granted_by_user_id=user_id,
                consent_text_version=consent_text_version, granted_at=now,
            )
        except IntegrityError as exc:  # the partial unique index's race backstop
            raise ConflictException(
                "Post automation consent has already been granted for this location. Revoke it before granting again."
            ) from exc
        await self._settings_repo.set_post_mode(owned, GmbPostAutomationMode.AUTO_SERIES.value)
        logger.info(
            "post_automation_consent_granted",
            extra={"location_id": str(owned), "consent_id": str(consent.id), "version": consent_text_version},
        )
        return settings_row, consent

    async def revoke(self, *, user_id: uuid.UUID, location_id: uuid.UUID):
        """404 when no consent is active — repeated revokes are deterministic."""
        owned = await self._owned_location_id(user_id=user_id, location_id=location_id)
        consent = await self._consents.get_current(owned, for_update=True)
        if consent is None:
            raise NotFoundException("No active post automation consent exists for this location")
        consent.revoked_at = utcnow()
        consent.revoked_by_user_id = user_id
        await self._consents.save(consent)
        settings_row = await self._settings_repo.set_post_mode(owned, GmbPostAutomationMode.APPROVAL_REQUIRED.value)
        counts = await withdraw_auto_approvals(
            self._db, location_id=owned, reason=H.CONSENT_REVOKED.value, consent_id=consent.id
        )
        logger.info(
            "post_automation_consent_revoked",
            extra={"location_id": str(owned), "consent_id": str(consent.id), **counts},
        )
        return settings_row, consent

    async def set_mode(self, *, user_id: uuid.UUID, location_id: uuid.UUID, post_mode: str):
        owned = await self._owned_location_id(user_id=user_id, location_id=location_id)
        settings_row = await self._settings_repo.get_or_create_default(owned)
        consent = await self._consents.get_current(owned, by_owner=True)
        if post_mode == GmbPostAutomationMode.AUTO_SERIES.value:
            if settings_row.status != AutomationStatus.AUTOMATION_ENABLED:
                raise ConflictException("Automation is turned off for this location. Turn it on first.")
            if consent is None or not consent.is_active(current_version=POST_CONSENT_TEXT_VERSION):
                raise ConflictException("Grant post automation consent before turning on automatic approval.")
        settings_row = await self._settings_repo.set_post_mode(owned, post_mode)
        if post_mode == GmbPostAutomationMode.APPROVAL_REQUIRED.value:
            await withdraw_auto_approvals(self._db, location_id=owned, reason=H.AUTOMATION_DISABLED.value)
        logger.info("post_automation_mode_set", extra={"location_id": str(owned), "post_mode": post_mode})
        return settings_row, consent
