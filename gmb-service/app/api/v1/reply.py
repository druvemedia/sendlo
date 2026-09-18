"""`/gmb/reviews/{id}/reply` routes (AI-COMMON-3) — AI-generated Google
review reply. Generation + persistence only; nothing here calls Google's
reply-publishing API (see `docs/AI_COMMON_IMPLEMENTATION_PLAN.md`'s
AI-COMMON-3 section for the scope boundary).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_reply_generation_service
from app.core.redis import redis_client
from app.schemas.reply import GmbReplyStatusResponse
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()

# Mirrors oauth.py's per-scope rate-limit convention.
reply_generate_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-reply-generate"
)


@router.post("/gmb/reviews/{review_id}/reply", dependencies=[Depends(reply_generate_rate_limit)])
async def generate_reply(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbReplyGenerationService = Depends(get_reply_generation_service),
) -> dict:
    """Idempotent: returns the current reply if one already exists."""
    outcome = await service.generate(user_id=user_id, review_id=review_id, regenerate=False)
    return success_response(data=GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json"))


@router.post(
    "/gmb/reviews/{review_id}/reply/regenerate", dependencies=[Depends(reply_generate_rate_limit)]
)
async def regenerate_reply(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbReplyGenerationService = Depends(get_reply_generation_service),
) -> dict:
    outcome = await service.generate(user_id=user_id, review_id=review_id, regenerate=True)
    return success_response(data=GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json"))


@router.get("/gmb/reviews/{review_id}/reply")
async def get_reply(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbReplyGenerationService = Depends(get_reply_generation_service),
) -> dict:
    outcome = await service.get_status(user_id=user_id, review_id=review_id)
    return success_response(data=GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json"))
