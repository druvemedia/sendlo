"""GMB-12H-2: `/gmb/locations/{id}/automation/posts*` — consented auto-approval
of recurring-series Local Posts. Separate from the reply automation routes in
`automation_settings.py`, whose contract is unchanged:

    GET  /gmb/locations/{id}/automation/posts                  — mode + consent
    PUT  /gmb/locations/{id}/automation/posts                  — {post_mode}
    POST /gmb/locations/{id}/automation/posts/consent          — grant
    POST /gmb/locations/{id}/automation/posts/consent/revoke   — revoke

Nothing here generates, approves or publishes a post; the series worker applies
the consent (see `post_auto_approval.py`).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_post_automation_service, get_unrestricted_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.post_automation import (
    GrantPostAutomationConsentRequest,
    PostAutomationConsentResponse,
    PostAutomationResponse,
    SetPostAutomationModeRequest,
)
from app.services.post_automation_service import PostAutomationService, effective_post_mode
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()

post_consent_grant_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-post-automation-consent-grant"
)
post_consent_revoke_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-post-automation-consent-revoke"
)
post_mode_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-post-automation-mode"
)


def _response(settings_row, consent) -> dict:
    cfg = get_settings()
    return PostAutomationResponse(
        gmb_location_id=settings_row.gmb_location_id,
        post_mode=settings_row.post_mode,
        effective_post_mode=effective_post_mode(settings_row, consent, settings=cfg),
        feature_enabled=cfg.gmb_post_auto_approval_enabled,
        automation_status=getattr(settings_row.status, "value", settings_row.status),
        post_automation_consent=PostAutomationConsentResponse.model_validate(consent) if consent else None,
    ).model_dump(mode="json")


@router.get("/gmb/locations/{location_id}/automation/posts")
async def get_post_automation(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PostAutomationService = Depends(get_post_automation_service),
) -> dict:
    settings_row, consent = await service.get(user_id=user_id, location_id=location_id)
    return success_response(data=_response(settings_row, consent))


@router.put("/gmb/locations/{location_id}/automation/posts", dependencies=[Depends(post_mode_rate_limit)])
async def set_post_automation_mode(
    location_id: uuid.UUID,
    payload: SetPostAutomationModeRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: PostAutomationService = Depends(get_post_automation_service),
) -> dict:
    """AUTO_SERIES requires automation ENABLED and an active, current post consent
    (409 otherwise). APPROVAL_REQUIRED also returns pending system-approved posts
    to the owner."""
    settings_row, consent = await service.set_mode(user_id=user_id, location_id=location_id, post_mode=payload.post_mode)
    return success_response(message="Post automation mode saved", data=_response(settings_row, consent))


@router.post(
    "/gmb/locations/{location_id}/automation/posts/consent", dependencies=[Depends(post_consent_grant_rate_limit)]
)
async def grant_post_automation_consent(
    location_id: uuid.UUID,
    payload: GrantPostAutomationConsentRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: PostAutomationService = Depends(get_post_automation_service),
) -> dict:
    """Explicit consent for the system to approve this location's AUTO series
    posts. `consent_text_version` must match exactly (422 otherwise); a second
    grant while one is active is a 409; 409 while location automation is off."""
    settings_row, consent = await service.grant(
        user_id=user_id, location_id=location_id, consent_text_version=payload.consent_text_version
    )
    return success_response(message="Post automation consent granted", data=_response(settings_row, consent))


@router.post(
    "/gmb/locations/{location_id}/automation/posts/consent/revoke",
    dependencies=[Depends(post_consent_revoke_rate_limit)],
)
async def revoke_post_automation_consent(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PostAutomationService = Depends(get_post_automation_service),
) -> dict:
    """Records `revoked_at` (never deletes), sets post_mode back to
    APPROVAL_REQUIRED and returns pending system-approved posts to the owner
    (their schedules are cancelled). 404 when no consent is active."""
    settings_row, consent = await service.revoke(user_id=user_id, location_id=location_id)
    return success_response(message="Post automation consent revoked", data=_response(settings_row, consent))
