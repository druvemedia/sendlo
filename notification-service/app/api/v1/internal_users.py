"""`/api/v1/internal/users/{user_id}` — Gate 8 admin support visibility
into a single user's notification preferences and device-token status, plus
(Gate 9) the user hard-delete saga's notification-service purge step.
Preferences/device-tokens reuse the exact creator-facing service methods
(`NotificationPreferenceService.get_preferences`, the new `DeviceTokenService
.list_for_user`) and their existing response schemas — `DeviceTokenResponse`
already excludes `credential` entirely (see that schema's own docstring,
Gate 5), so this route surfaces device-token STATUS (platform, validity,
last-used) without ever exposing the underlying push credential."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import (
    get_admin_purge_service,
    get_admin_service_caller,
    get_device_token_service,
    get_notification_preference_service,
)
from app.schemas.device_token import DeviceTokenResponse
from app.schemas.notification_preference import NotificationPreferenceResponse
from app.services.admin_purge_service import AdminPurgeService
from app.services.device_token_service import DeviceTokenService
from app.services.notification_preference_service import NotificationPreferenceService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/users/{user_id}/preferences")
async def get_user_preferences(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationPreferenceService = Depends(get_notification_preference_service),
) -> dict:
    preference = await service.get_preferences(user_id)
    return success_response(data=NotificationPreferenceResponse.model_validate(preference).model_dump(mode="json"))


@router.get("/users/{user_id}/device-tokens")
async def list_user_device_tokens(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: DeviceTokenService = Depends(get_device_token_service),
) -> dict:
    tokens = await service.list_for_user(user_id)
    data = [DeviceTokenResponse.model_validate(token).model_dump(mode="json") for token in tokens]
    return success_response(data=data)


@router.delete("/users/{user_id}/purge")
async def purge_user_notification_data(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """One step of admin-service's cross-service user hard-delete saga —
    see `app/services/admin_purge_service.py`. Never called directly by a
    human; no reason/confirmation parameter of its own, since that
    confirmation already happened once at the saga's entry point in
    admin-service."""
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Notification data purged")
