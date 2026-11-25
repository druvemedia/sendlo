"""`/gmb/reviews/{id}/reply` routes (AI-COMMON-3, extended by GMB-4/GMB-5)
— AI-generated Google review reply, the business owner's edit/approve
workflow, and (GMB-5) publishing the approved text to Google. See
`GmbReplyGenerationService`'s own module docstring for the full design.

GMB-5's `POST .../reply/publish` deliberately takes NO request body at
all — publishing always consumes whatever `approved_text` the owner
already committed to via `POST .../reply/approve`, never text supplied
independently of that workflow (GMB-5 Step 2's owner-consent boundary:
this is structurally what makes it impossible to bypass approval from
this endpoint).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_reply_generation_service, get_unrestricted_user_id
from app.core.redis import redis_client
from app.schemas.reply import GmbReplyEditRequest, GmbReplyStatusResponse
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()

# Mirrors oauth.py's per-scope rate-limit convention. AI generation keeps
# its existing, tighter cap (real provider calls); GMB-4's edit/approve are
# cheap DB-only writes, so they get the same, more generous limit/window
# `locations.py`'s `enable_location_rate_limit`/`disable_location_rate_
# limit` already establish for that class of action — no new rate-limiting
# mechanism, no removal of the existing generation protection. Edit and
# approve get their OWN scope each (same convention as locations.py's
# enable/disable being two separate dependencies despite identical limit/
# window) — sharing one scope would mean a burst of edits could exhaust an
# owner's approve budget too, which isn't the intent.
reply_generate_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-reply-generate"
)
reply_edit_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-reply-edit"
)
reply_approve_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-reply-approve"
)
# GMB-5: publishing is a real Google WRITE — deliberately the most
# conservative bound of any reply action (tighter than generation's own
# 20/60s), per Step 12's "double-click / repeated retry / accidental
# concurrent requests" concern. The per-review Redis lock (reused from
# GMB-4 — see `GmbReplyGenerationService._locked_publishable_draft`) is
# the primary safety net; this is defense in depth, not a substitute.
reply_publish_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-reply-publish"
)


@router.post("/gmb/reviews/{review_id}/reply", dependencies=[Depends(reply_generate_rate_limit)])
async def generate_reply(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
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
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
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


@router.put("/gmb/reviews/{review_id}/reply", dependencies=[Depends(reply_edit_rate_limit)])
async def edit_reply(
    review_id: uuid.UUID,
    body: GmbReplyEditRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbReplyGenerationService = Depends(get_reply_generation_service),
) -> dict:
    """GMB-4: the business owner edits the current draft's text. Reverts
    an `APPROVED` draft back to `EDITED` — the only sanctioned way out of
    approval (see `GmbReplyWorkflowStatus`'s docstring)."""
    outcome = await service.edit(user_id=user_id, review_id=review_id, reply_text=body.reply_text)
    return success_response(data=GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json"))


@router.post("/gmb/reviews/{review_id}/reply/approve", dependencies=[Depends(reply_approve_rate_limit)])
async def approve_reply(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbReplyGenerationService = Depends(get_reply_generation_service),
) -> dict:
    """GMB-4: the business owner approves the current draft's exact text
    for a future Google-publishing operation (GMB-5). Never calls Google."""
    outcome = await service.approve(user_id=user_id, review_id=review_id)
    return success_response(data=GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json"))


@router.post("/gmb/reviews/{review_id}/reply/publish", dependencies=[Depends(reply_publish_rate_limit)])
async def publish_reply(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbReplyGenerationService = Depends(get_reply_generation_service),
) -> dict:
    """GMB-5: publishes the current APPROVED reply's `approved_text` to
    Google. Takes no request body — see this module's own docstring for
    why that's a deliberate, structural anti-bypass property, not an
    oversight."""
    outcome = await service.publish(user_id=user_id, review_id=review_id)
    return success_response(data=GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json"))
