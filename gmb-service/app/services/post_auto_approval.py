"""GMB-12H-2: the auto-approval gate for recurring-series drafts.

Runs in the series worker immediately after an occurrence's draft has been
persisted (fresh generation or crash-recovery link) and the occurrence moved to
AWAITING_APPROVAL. For a MANUAL series it does nothing at all. For an AUTO
series it either:

  * approves the draft as the system — a compare-and-swap on the post row that
    succeeds only while the draft is still the untouched GENERATED draft, records
    `approved_by=AUTOMATION_RULE`, the consent id and the check-tier version, and
    freezes the same `approved_*` snapshot an owner approval would — after which
    the caller schedules it through the EXISTING `schedule_occurrence`; or
  * holds it: records a classified `automation_hold_reason` and leaves the draft
    exactly where it is, in the ordinary owner-approval path.

Fails closed and never raises into the worker. No AI call, no Google call, no
new state. Serialisation with a concurrent revoke / kill switch / owner edit:
the post row is locked `FOR UPDATE` and the consent and automation-settings rows
`FOR SHARE` for the whole decision, so a revocation either commits first (the
gate then sees it and holds) or waits for the approval to commit (and then
withdraws it). Owner `edit()` / `approve()` lose the CAS race cleanly: the
UPDATE only matches a GENERATED, never-edited draft.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import (
    GmbPostApprovedBy,
    GmbPostAutomationHoldReason as H,
    GmbPostGenerationStatus,
    GmbPostImageStatus,
    GmbPostSeriesApprovalMode,
    GmbPostWorkflowStatus,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.services.ai.post_validation import POST_AUTOMATION_CHECK_VERSION, validate_post_for_automation
from app.services.image.image_storage import PostImageStore
from app.services.image.media_eligibility import resolve_thumbnail_media
from app.services.post_automation_service import ineligibility_reason
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_auto_approval")

MANUAL, HELD, APPROVED, NOT_ELIGIBLE, ERROR = "manual", "held", "approved", "not_eligible", "error"


async def _hold_reason(
    db: AsyncSession,
    settings: Settings,
    post: GmbPostGenerationAttempt,
    series: GmbPostSeries,
    image_store: PostImageStore | None,
):
    """`(None, consent)` when every gate passes, else `(reason, None)`."""
    settings_row = await db.scalar(
        select(GmbAutomationSettings)
        .where(GmbAutomationSettings.gmb_location_id == post.gmb_location_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    consent = await GmbPostAutomationConsentRepository(db).get_current(
        post.gmb_location_id, for_share=True, by_owner=True
    )
    reason = ineligibility_reason(settings_row, consent, settings=settings)
    if reason is not None:
        return reason, None
    ok, reason = validate_post_for_automation(
        post,
        template_cta_action_type=series.cta_action_type,
        template_cta_url=series.cta_url,
        max_chars=settings.gmb_post_ai_output_max_chars,
    )
    if not ok:
        return reason, None
    if settings.gmb_post_image_mode != "off":
        # The existing image policy, unchanged: never text-only on the owner's
        # behalf. A failed / skipped / pending image -> owner review.
        if post.image_status != GmbPostImageStatus.SUCCEEDED.value:
            return H.IMAGE_UNAVAILABLE.value, None
        decision = await resolve_thumbnail_media(post, store=image_store, settings=settings)
        if decision.media is None:
            return H.IMAGE_NOT_PUBLISHABLE.value, None
    return None, consent


async def try_auto_approve(
    db: AsyncSession,
    settings: Settings,
    *,
    occurrence: GmbPostSeriesOccurrence,
    series: GmbPostSeries,
    image_store: PostImageStore | None,
) -> str:
    """See the module docstring. Returns MANUAL / HELD / APPROVED / NOT_ELIGIBLE /
    ERROR; commits its own decision."""
    if series.approval_mode != GmbPostSeriesApprovalMode.AUTO.value or occurrence.post_id is None:
        return MANUAL
    post_id = occurrence.post_id
    try:
        post = await GmbPostGenerationAttemptRepository(db).lock_for_update(post_id)
        if (
            post is None
            or post.status != GmbPostGenerationStatus.SUCCEEDED
            or post.workflow_status != GmbPostWorkflowStatus.GENERATED.value
            or post.series_occurrence_id != occurrence.id
        ):
            await db.rollback()  # the owner already acted, or nothing to approve
            return NOT_ELIGIBLE

        reason, consent = await _hold_reason(db, settings, post, series, image_store)
        if reason is not None:
            await db.execute(
                update(GmbPostGenerationAttempt)
                .where(
                    GmbPostGenerationAttempt.id == post_id,
                    GmbPostGenerationAttempt.workflow_status == GmbPostWorkflowStatus.GENERATED.value,
                )
                .values(automation_hold_reason=reason)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            logger.info(
                "post_auto_approval_held",
                extra={"post_id": str(post_id), "occurrence_id": str(occurrence.id), "reason": reason},
            )
            return HELD

        P = GmbPostGenerationAttempt
        won = (
            await db.execute(
                update(P)
                .where(
                    P.id == post_id,
                    P.status == GmbPostGenerationStatus.SUCCEEDED,
                    P.workflow_status == GmbPostWorkflowStatus.GENERATED.value,
                    P.edited_at.is_(None),
                    P.edited_body.is_(None),
                    P.edited_title.is_(None),
                    P.edited_cta_text.is_(None),
                    P.edited_cta_action_type.is_not_distinct_from(series.cta_action_type),
                    P.edited_cta_url.is_not_distinct_from(series.cta_url),
                )
                .values(
                    workflow_status=GmbPostWorkflowStatus.APPROVED.value,
                    approved_title=P.title,
                    approved_body=P.body,
                    approved_cta_text=P.cta_text,
                    approved_cta_action_type=P.edited_cta_action_type,
                    approved_cta_url=P.edited_cta_url,
                    approved_at=utcnow(),
                    approved_by=GmbPostApprovedBy.AUTOMATION_RULE.value,
                    automation_consent_id=consent.id,
                    automation_check_version=POST_AUTOMATION_CHECK_VERSION,
                    automation_hold_reason=None,
                )
                .returning(P.id)
                .execution_options(synchronize_session=False)
            )
        ).first()
        if won is None:  # zero rows: never treated as success
            await db.rollback()
            return NOT_ELIGIBLE
        await db.commit()
        logger.info(
            "post_auto_approved",
            extra={
                "post_id": str(post_id),
                "occurrence_id": str(occurrence.id),
                "consent_id": str(consent.id),
                "check_version": POST_AUTOMATION_CHECK_VERSION,
            },
        )
        return APPROVED
    except Exception:  # noqa: BLE001 - automation must never break the series worker
        logger.exception("post_auto_approval_failed", extra={"post_id": str(post_id)})
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return ERROR
