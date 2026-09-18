"""`/gmb/locations/{id}/posts*` routes (AI-COMMON-4) — AI-assisted Google
Business Profile post content generation. Generation + persistence only;
nothing here calls a Google publishing API (see
`gmb_post_generation_service.py`'s module docstring for the scope
boundary — Google Business Profile posting has no integration anywhere
in this codebase to connect to).
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_post_generation_service
from app.core.redis import redis_client
from app.schemas.post import GmbPostGenerateRequest, GmbPostResponse
from app.services.gmb_post_generation_service import GmbPostGenerationService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()

# Mirrors reply.py's / oauth.py's per-scope rate-limit convention. No
# mutual-exclusion lock is needed here (see the service module's
# docstring for why) — the rate limit is the anti-abuse control.
post_generate_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-post-generate"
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
