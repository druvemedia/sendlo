"""`/gmb/locations/{id}/posts*` routes (AI-COMMON-4, extended by GMB-6) —
AI-assisted Google Business Profile post content generation, plus the
business owner's edit/approve/publish workflow. See
`gmb_post_generation_service.py`'s module docstring for the generation
scope boundary, and `gmb_post_publishing_service.py`'s for the GMB-6
addition (a deliberately separate service).

GMB-6's `POST .../posts/{id}/publish` takes NO request body at all —
publishing always consumes whatever `approved_body`/`approved_title`/
`approved_cta_text` the owner already committed to via
`POST .../posts/{id}/approve`, never text supplied independently of that
workflow (same structural anti-bypass property as GMB-5's review-reply
publish endpoint).
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import (
    get_current_user_id,
    get_post_generation_service,
    get_post_publishing_service,
    get_post_schedule_service,
    get_post_series_service,
    get_post_verification_service,
    get_unrestricted_user_id,
)
from app.core.redis import redis_client
from app.schemas.post import (
    GmbPostListView,
    GmbPostEditRequest,
    GmbPostGenerateRequest,
    GmbPostGoogleUpdateRequest,
    GmbPostMarkNotPublishedRequest,
    GmbPostResponse,
    GmbPublicationCheck,
)
from app.services.gmb_post_publication_verification import GmbPostPublicationVerificationService
from app.schemas.post_schedule import GmbPostRescheduleRequest, GmbPostScheduleRequest, GmbPostScheduleResponse
from app.schemas.post_series import GmbPostSeriesRef
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.gmb_post_schedule_service import GmbPostScheduleService
from app.services.gmb_post_series_service import GmbPostSeriesService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()

# Mirrors reply.py's / oauth.py's per-scope rate-limit convention. No
# mutual-exclusion lock is needed here (see the service module's
# docstring for why) — the rate limit is the anti-abuse control.
post_generate_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-post-generate"
)
# GMB-6: edit/approve are cheap DB-only writes — same generous limit/
# window convention `reply.py`'s edit/approve dependencies already
# establish, each its own scope (a burst of edits must not exhaust the
# approve budget, mirroring reply.py's own reasoning).
post_edit_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-post-edit"
)
post_approve_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-post-approve"
)
post_discard_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-post-discard"
)
# Publishing is a real Google WRITE — the most conservative bound of any
# post action, same posture as `reply.py`'s `reply_publish_rate_limit`.
# The per-post Redis lock (reused from edit/approve) is the primary
# safety net; this is defense in depth, not a substitute.
post_publish_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-post-publish"
)

# GMB-12H-1: in-place update / unpublish of the live Google post — real Google
# writes, same conservative bound as publish, each its own scope.
post_google_update_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-post-google-update"
)
post_google_unpublish_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-post-google-unpublish"
)

# GMB-12I-1: "Check Google" lists the location's posts (a Google read); marking
# not-published is a deliberate owner decision. Conservative, own scopes.
post_verify_publication_rate_limit = build_rate_limit_dependency(
    redis_client, limit=5, window_seconds=60, scope="gmb-post-verify-publication"
)
post_mark_not_published_rate_limit = build_rate_limit_dependency(
    redis_client, limit=5, window_seconds=60, scope="gmb-post-mark-not-published"
)


# GMB-10F: scheduling writes — DB-only (no Google call), each its own scope so a
# burst of one cannot exhaust another; same `build_rate_limit_dependency`.
post_schedule_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-post-schedule"
)
post_reschedule_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-post-reschedule"
)
post_schedule_cancel_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-post-schedule-cancel"
)


def _series_ref(ref) -> GmbPostSeriesRef | None:
    """`ref` is `(occurrence, parent series status)` from `series_refs_for_posts`.
    GMB-C2-3: carries the slot's own state and time (already loaded with it)."""
    if ref is None:
        return None
    occ, series_status = ref
    return GmbPostSeriesRef(
        series_id=occ.series_id,
        occurrence_id=occ.id,
        occurrence_date=occ.occurrence_date,
        status=occ.status,
        failure_reason=occ.failure_reason,
        scheduled_local=occ.scheduled_local,
        scheduled_for=occ.scheduled_for,
        time_zone=occ.time_zone,
        series_status=getattr(series_status, "value", series_status),
    )


async def _post_payload(row, schedules: GmbPostScheduleService, series: GmbPostSeriesService) -> dict:
    """`GmbPostResponse` plus the additive GMB-10F `schedule` (the post's latest
    schedule, `null` if none or CANCELLED) and GMB-10G `series` (the recurring
    slot this post was generated for, `null` for an ordinary post)."""
    dto = GmbPostResponse.model_validate(row)
    schedule = await schedules.latest_for_post(row.id)
    dto.schedule = GmbPostScheduleResponse.model_validate(schedule) if schedule is not None else None
    dto.series = _series_ref((await series.series_refs_for_posts([row.id])).get(row.id))
    return dto.model_dump(mode="json")


@router.post(
    "/gmb/locations/{location_id}/posts/generate",
    dependencies=[Depends(post_generate_rate_limit)],
)
async def generate_post(
    location_id: uuid.UUID,
    body: GmbPostGenerateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostGenerationService = Depends(get_post_generation_service),
) -> dict:
    row = await service.generate(
        user_id=user_id,
        location_id=location_id,
        post_type=body.post_type,
        topic=body.topic,
        details=body.details,
        cta_text=body.cta_text,
        offer_details=body.offer_details,
        event_details=body.event_details,
    )
    return success_response(data=GmbPostResponse.model_validate(row).model_dump(mode="json"))


@router.get("/gmb/locations/{location_id}/posts")
async def list_posts(
    location_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    # POST-MGMT-1 (additive): an owner-facing view. Omitted = the original
    # contract (every attempt row, newest created first). Given = usable posts
    # only (no failed/empty generation attempts) in that view's states; see
    # `POST_LIST_VIEWS`.
    view: GmbPostListView | None = Query(default=None, alias="status"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostGenerationService = Depends(get_post_generation_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    offset = (page - 1) * page_size
    posts, total = await service.list_for_location(
        user_id=user_id, location_id=location_id, offset=offset, limit=page_size,
        view=view.value if view is not None else None,
    )
    latest = await schedules.latest_for_posts([p.id for p in posts])
    refs = await series.series_refs_for_posts([p.id for p in posts])  # one query for the page
    items = []
    for p in posts:
        dto = GmbPostResponse.model_validate(p)
        sched = latest.get(p.id)
        dto.schedule = GmbPostScheduleResponse.model_validate(sched) if sched is not None else None
        dto.series = _series_ref(refs.get(p.id))
        items.append(dto.model_dump(mode="json"))
    return success_response(
        data=items,
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


async def _with_publication_check(payload: dict, row, verifier: GmbPostPublicationVerificationService) -> dict:
    """GMB-12I-1: adds the latest "Check Google" result to a PUBLISH_UNKNOWN post."""
    if row.workflow_status != "PUBLISH_UNKNOWN":
        return payload
    check = await verifier.latest_check(row.id)
    if check is not None:
        payload["publication_check"] = GmbPublicationCheck(
            outcome=check.reason if check.outcome == "SUCCEEDED" else "FAILED",
            reason=check.reason if check.outcome != "SUCCEEDED" else None,
            checked_at=check.created_at,
            can_mark_not_published=verifier.recent_not_found(check),
        ).model_dump(mode="json")
    return payload


@router.get("/gmb/posts/{post_id}")
async def get_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostGenerationService = Depends(get_post_generation_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
    verifier: GmbPostPublicationVerificationService = Depends(get_post_verification_service),
) -> dict:
    row = await service.get(user_id=user_id, post_id=post_id)
    return success_response(data=await _with_publication_check(await _post_payload(row, schedules, series), row, verifier))


@router.put("/gmb/posts/{post_id}", dependencies=[Depends(post_edit_rate_limit)])
async def edit_post(
    post_id: uuid.UUID,
    body: GmbPostEditRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-6: the business owner edits the draft. Reverts a PUBLISHED/
    PUBLISH_FAILED post back to EDITED — the only sanctioned way out of
    those states (see `GmbPostWorkflowStatus`'s docstring).

    GMB-8: `cta_action_type`/`cta_url` carry the OWNER-INPUT-ONLY
    structured CTA — `.value` is passed through (never the enum instance
    itself) since the persisted column is a plain string (see
    `GmbPostCtaActionType`'s own docstring for why)."""
    row = await service.edit(
        user_id=user_id,
        post_id=post_id,
        title=body.title,
        body=body.body,
        cta_text=body.cta_text,
        cta_action_type=body.cta_action_type.value if body.cta_action_type else None,
        cta_url=body.cta_url,
    )
    return success_response(data=await _post_payload(row, schedules, series))


@router.post("/gmb/posts/{post_id}/approve", dependencies=[Depends(post_approve_rate_limit)])
async def approve_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-6: the business owner approves the current draft's exact
    content for a future Google-publishing operation. Never calls
    Google."""
    row = await service.approve(user_id=user_id, post_id=post_id)
    # GMB-10G: a recurring-series draft is scheduled (10F) right after approval. The
    # approval has already committed and this hook never raises into it; the series
    # worker's idempotent backstop retries anything that did not schedule here.
    await series.on_post_approved(post_id)
    return success_response(data=await _post_payload(row, schedules, series))


@router.post("/gmb/posts/{post_id}/discard", dependencies=[Depends(post_discard_rate_limit)])
async def discard_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """POST-MGMT-2: sets an unpublished post aside (kept, never deleted). Never
    calls Google. A recurring-series draft then gives up its slot (skipped)."""
    row = await service.discard(user_id=user_id, post_id=post_id)
    await series.on_post_discarded(user_id=user_id, post_id=post_id)
    return success_response(data=await _post_payload(row, schedules, series))


@router.post("/gmb/posts/{post_id}/restore", dependencies=[Depends(post_discard_rate_limit)])
async def restore_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """POST-MGMT-2: returns a discarded post to review (GENERATED/EDITED). It must
    be approved again; nothing is published or scheduled."""
    row = await service.restore(user_id=user_id, post_id=post_id)
    return success_response(data=await _post_payload(row, schedules, series))


@router.post("/gmb/posts/{post_id}/publish", dependencies=[Depends(post_publish_rate_limit)])
async def publish_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-6: publishes the current APPROVED post's approved content to
    Google's Local Posts API. Takes no request body — see this module's
    own docstring for why that's a deliberate, structural anti-bypass
    property, not an oversight.

    GMB-10F: publish-now atomically supersedes a SCHEDULED schedule of the post
    (and is refused with a 409 if the scheduler is already publishing it)."""
    row = await service.publish(user_id=user_id, post_id=post_id)
    return success_response(data=await _post_payload(row, schedules, series))


@router.post("/gmb/posts/{post_id}/google-update", dependencies=[Depends(post_google_update_rate_limit)])
async def update_post_on_google(
    post_id: uuid.UUID,
    body: GmbPostGoogleUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-12H-1: approves the supplied content and applies it IN PLACE to the
    PUBLISHED post's existing Google post (never creates a new one). Local
    content changes only after Google confirms. `PUT /gmb/posts/{id}` is
    unchanged and still starts a brand-new version."""
    row = await service.google_update(
        user_id=user_id,
        post_id=post_id,
        title=body.title,
        body=body.body,
        cta_text=body.cta_text,
        cta_action_type=body.cta_action_type.value if body.cta_action_type else None,
        cta_url=body.cta_url,
    )
    return success_response(message="Post updated on Google", data=await _post_payload(row, schedules, series))


@router.delete("/gmb/posts/{post_id}/google", dependencies=[Depends(post_google_unpublish_rate_limit)])
async def unpublish_post_from_google(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-12H-1: deletes the PUBLISHED post's exact Google post and marks it
    UNPUBLISHED (a post Google reports as already gone counts as deleted).
    Repeating it is a no-op success. The Sendlo post record is kept."""
    row = await service.google_unpublish(user_id=user_id, post_id=post_id)
    return success_response(message="Post removed from Google", data=await _post_payload(row, schedules, series))


@router.post("/gmb/posts/{post_id}/verify-publication", dependencies=[Depends(post_verify_publication_rate_limit)])
async def verify_post_publication(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    verifier: GmbPostPublicationVerificationService = Depends(get_post_verification_service),
    generation: GmbPostGenerationService = Depends(get_post_generation_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-12I-1: "Check Google" for a PUBLISH_UNKNOWN post. Read-only on Google
    (bounded list + one GET); never creates, patches or deletes. Exactly one
    deterministic match -> PUBLISHED; NOT_FOUND / AMBIGUOUS / FAILED leave the post
    PUBLISH_UNKNOWN. The Google resource id is never returned."""
    result = await verifier.verify_publication(user_id=user_id, post_id=post_id)
    row = await generation.get(user_id=user_id, post_id=result.post_id)
    payload = await _with_publication_check(await _post_payload(row, schedules, series), row, verifier)
    return success_response(
        message="Checked Google",
        data={"outcome": result.outcome, "reason": result.reason, "workflow_status": row.workflow_status, "post": payload},
    )


@router.post("/gmb/posts/{post_id}/mark-not-published", dependencies=[Depends(post_mark_not_published_rate_limit)])
async def mark_post_not_published(
    post_id: uuid.UUID,
    body: GmbPostMarkNotPublishedRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    verifier: GmbPostPublicationVerificationService = Depends(get_post_verification_service),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
    series: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """GMB-12I-1: after a recent NOT_FOUND check, the owner's explicit decision moves
    a PUBLISH_UNKNOWN post to PUBLISH_FAILED so the existing retry-publish path
    applies. Never publishes anything itself."""
    row = await verifier.mark_not_published(user_id=user_id, post_id=post_id, confirm=body.confirm)
    return success_response(message="Marked as not published", data=await _post_payload(row, schedules, series))


# ---------------------------------------------------------------------------
# GMB-10F: one-time scheduling (Sendlo-owned; nothing is sent to Google until
# the worker publishes at the due time). The location is always derived from
# the post — the request bodies forbid extra fields such as `location_id`.
# ---------------------------------------------------------------------------
@router.post("/gmb/posts/{post_id}/schedule", dependencies=[Depends(post_schedule_rate_limit)])
async def schedule_post(
    post_id: uuid.UUID,
    body: GmbPostScheduleRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
) -> dict:
    """Schedule an APPROVED Update post for a future local time. Scheduling never
    implies approval."""
    row = await schedules.create(
        user_id=user_id,
        post_id=post_id,
        scheduled_for_local=body.scheduled_for_local,
        time_zone=body.time_zone,
    )
    return success_response(
        message="Post scheduled", data=GmbPostScheduleResponse.model_validate(row).model_dump(mode="json")
    )


@router.put("/gmb/posts/{post_id}/schedule", dependencies=[Depends(post_reschedule_rate_limit)])
async def reschedule_post(
    post_id: uuid.UUID,
    body: GmbPostRescheduleRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
) -> dict:
    """Move a SCHEDULED schedule (same row, `version` bumped). A stale `version`
    is a 409."""
    row = await schedules.reschedule(
        user_id=user_id,
        post_id=post_id,
        scheduled_for_local=body.scheduled_for_local,
        time_zone=body.time_zone,
        version=body.version,
    )
    return success_response(
        message="Schedule updated", data=GmbPostScheduleResponse.model_validate(row).model_dump(mode="json")
    )


@router.delete("/gmb/posts/{post_id}/schedule", dependencies=[Depends(post_schedule_cancel_rate_limit)])
async def cancel_post_schedule(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    schedules: GmbPostScheduleService = Depends(get_post_schedule_service),
) -> dict:
    """Cancel a SCHEDULED schedule. Idempotent when already cancelled; a 409 once
    the scheduler is publishing it or it has finished."""
    row = await schedules.cancel(user_id=user_id, post_id=post_id)
    return success_response(
        message="Schedule cancelled", data=GmbPostScheduleResponse.model_validate(row).model_dump(mode="json")
    )
