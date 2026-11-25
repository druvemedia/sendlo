"""`/gmb/locations/{id}/automation` routes, plus GMB-9D's dedicated
consent endpoints:

    POST /gmb/locations/{id}/automation/consent          — grant
    POST /gmb/locations/{id}/automation/consent/revoke   — revoke

POST-action style (not DELETE) — same convention this API already uses
throughout for a state-changing action with no natural resource body
(`.../reply/approve`, `.../reply/publish`, `.../enable`, `.../disable`);
see `docs/GMB_FRONTEND_INTEGRATION.md`'s own note that no PATCH or DELETE
verb exists anywhere in this API.

Granting/revoking is deliberately NOT reachable through the existing
`PUT .../automation` — see `AutomationSettingsUpdateRequest`'s own
docstring for the mechanism, and `GmbReplyConsentService`'s module
docstring for the full grant/revoke design. No automation worker,
scanner, or automatic generation/publish exists anywhere in this
codebase — these endpoints only ever write `gmb_reply_automation_consents`
rows and `GmbAutomationSettings.reply_mode`.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import (
    get_automation_settings_service,
    get_current_user_id,
    get_reply_consent_service,
    get_unrestricted_user_id,
)
from app.core.redis import redis_client
from app.models.automation_settings import GmbAutomationSettings
from app.models.reply_automation_consent import GmbReplyAutomationConsent
from app.schemas.automation_consent import AutomationConsentResponse, GrantAutomationConsentRequest
from app.schemas.automation_settings import AutomationSettingsResponse, AutomationSettingsUpdateRequest
from app.services.automation_settings_service import AutomationSettingsService
from app.services.reply_automation_consent_service import GmbReplyConsentService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()

# Grant/revoke are cheap, DB-only, ownership-gated writes — same
# limit/window convention as `locations.py`'s enable/disable, and their
# own separate scopes for the same reason `locations.py` gives enable and
# disable each their own (a burst of grants must not exhaust an owner's
# revoke budget, or vice versa).
grant_consent_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-automation-consent-grant"
)
revoke_consent_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-automation-consent-revoke"
)


def _consent_response(consent: GmbReplyAutomationConsent | None) -> dict | None:
    if consent is None:
        return None
    return AutomationConsentResponse.model_validate(consent).model_dump(mode="json")


def _settings_response(settings: GmbAutomationSettings, consent: GmbReplyAutomationConsent | None) -> dict:
    data = AutomationSettingsResponse.model_validate(settings).model_dump(mode="json")
    data["automation_consent"] = _consent_response(consent)
    return data


@router.get("/gmb/locations/{location_id}/automation")
async def get_automation_settings(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    settings_service: AutomationSettingsService = Depends(get_automation_settings_service),
    consent_service: GmbReplyConsentService = Depends(get_reply_consent_service),
) -> dict:
    settings = await settings_service.get(user_id=user_id, location_id=location_id)
    consent = await consent_service.get_current(user_id=user_id, location_id=location_id)
    return success_response(data=_settings_response(settings, consent))


@router.put("/gmb/locations/{location_id}/automation")
async def update_automation_settings(
    location_id: uuid.UUID,
    payload: AutomationSettingsUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    settings_service: AutomationSettingsService = Depends(get_automation_settings_service),
    consent_service: GmbReplyConsentService = Depends(get_reply_consent_service),
) -> dict:
    settings = await settings_service.update(
        user_id=user_id,
        location_id=location_id,
        status=payload.status,
        auto_reply_min_rating=payload.auto_reply_min_rating,
        auto_reply_max_rating=payload.auto_reply_max_rating,
    )
    consent = await consent_service.get_current(user_id=user_id, location_id=location_id)
    return success_response(
        message="Automation settings saved",
        data=_settings_response(settings, consent),
    )


@router.post(
    "/gmb/locations/{location_id}/automation/consent",
    dependencies=[Depends(grant_consent_rate_limit)],
)
async def grant_automation_consent(
    location_id: uuid.UUID,
    payload: GrantAutomationConsentRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    settings_service: AutomationSettingsService = Depends(get_automation_settings_service),
    consent_service: GmbReplyConsentService = Depends(get_reply_consent_service),
) -> dict:
    """GMB-9D: explicit, auditable consent for future automatic 4-5 star
    review replies at this ONE location. Requires acknowledging the
    current consent text (`consent_text_version` must match exactly — see
    `CONSENT_TEXT_VERSION`); rejects a duplicate grant while one is
    already active. Never itself generates, approves, or publishes
    anything."""
    consent = await consent_service.grant(
        user_id=user_id, location_id=location_id, consent_text_version=payload.consent_text_version
    )
    settings = await settings_service.get(user_id=user_id, location_id=location_id)
    return success_response(
        message="Automation consent granted",
        data=_settings_response(settings, consent),
    )


@router.post(
    "/gmb/locations/{location_id}/automation/consent/revoke",
    dependencies=[Depends(revoke_consent_rate_limit)],
)
async def revoke_automation_consent(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    settings_service: AutomationSettingsService = Depends(get_automation_settings_service),
    consent_service: GmbReplyConsentService = Depends(get_reply_consent_service),
) -> dict:
    """GMB-9D: revokes the location's current consent (if any) — records
    `revoked_at`/`revoked_by_user_id` on the existing row (never deletes
    it) and returns `reply_mode` to `APPROVAL_REQUIRED`. 404s if no
    consent is currently active for this location."""
    consent = await consent_service.revoke(user_id=user_id, location_id=location_id)
    settings = await settings_service.get(user_id=user_id, location_id=location_id)
    return success_response(
        message="Automation consent revoked",
        data=_settings_response(settings, consent),
    )
