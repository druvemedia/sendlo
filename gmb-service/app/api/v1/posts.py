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

from app.api.deps import get_current_user_id, get_post_generation_service, get_post_publishing_service
from app.core.redis import redis_client
from app.schemas.post import GmbPostEditRequest, GmbPostGenerateRequest, GmbPostResponse
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_post_publishing_service import GmbPostPublishingService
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
# Publishing is a real Google WRITE — the most conservative bound of any
# post action, same posture as `reply.py`'s `reply_publish_rate_limit`.
# The per-post Redis lock (reused from edit/approve) is the primary
# safety net; this is defense in depth, not a substitute.
post_publish_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-post-publish"
)


@router.post(
    "/gmb/locations/{location_id}/posts/generate",
    dependencies=[Depends(post_generate_rate_limit)],
)
async def generate_post(
    location_id: uuid.UUID,
    body: GmbPostGenerateRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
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
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostGenerationService = Depends(get_post_generation_service),
) -> dict:
    offset = (page - 1) * page_size
    posts, total = await service.list_for_location(
        user_id=user_id, location_id=location_id, offset=offset, limit=page_size
    )
    return success_response(
        data=[GmbPostResponse.model_validate(p).model_dump(mode="json") for p in posts],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.get("/gmb/posts/{post_id}")
async def get_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostGenerationService = Depends(get_post_generation_service),
) -> dict:
    row = await service.get(user_id=user_id, post_id=post_id)
    return success_response(data=GmbPostResponse.model_validate(row).model_dump(mode="json"))


@router.put("/gmb/posts/{post_id}", dependencies=[Depends(post_edit_rate_limit)])
async def edit_post(
    post_id: uuid.UUID,
    body: GmbPostEditRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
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
    return success_response(data=GmbPostResponse.model_validate(row).model_dump(mode="json"))


@router.post("/gmb/posts/{post_id}/approve", dependencies=[Depends(post_approve_rate_limit)])
async def approve_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
) -> dict:
    """GMB-6: the business owner approves the current draft's exact
    content for a future Google-publishing operation. Never calls
    Google."""
    row = await service.approve(user_id=user_id, post_id=post_id)
    return success_response(data=GmbPostResponse.model_validate(row).model_dump(mode="json"))


@router.post("/gmb/posts/{post_id}/publish", dependencies=[Depends(post_publish_rate_limit)])
async def publish_post(
    post_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostPublishingService = Depends(get_post_publishing_service),
) -> dict:
    """GMB-6: publishes the current APPROVED post's approved content to
    Google's Local Posts API. Takes no request body — see this module's
    own docstring for why that's a deliberate, structural anti-bypass
    property, not an oversight."""
    row = await service.publish(user_id=user_id, post_id=post_id)
    return success_response(data=GmbPostResponse.model_validate(row).model_dump(mode="json"))
