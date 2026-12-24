"""`/api/v1/notifications/*` — creator-facing in-app notification center
(plan §6b, Gate 3). JWT-gated (`get_current_user_id`), nginx-exposed
(`infra/nginx/conf.d/sendlo.conf`'s `/api/v1/notifications` location,
already provisioned in Gate 1 ahead of this route existing).

Every route resolves `user_id` from the JWT, never from a path/query
parameter — a request can only ever act on its own caller's notifications,
enforced again at the repository query level
(`InAppNotificationRepository`'s own docstring).
"""

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user_id,
    get_device_token_service,
    get_in_app_notification_service,
    get_notification_preference_service,
    get_registration_session_guard,
    get_unrestricted_user_id,
    limit_device_registration,
)
from app.core.notification_categories import NotificationGroup
from app.db.session import get_db
from app.schemas.device_token import DeviceTokenResponse, RegisterDeviceTokenRequest
from app.schemas.in_app_notification import InAppNotificationResponse, MarkAllReadResponse, UnreadCountResponse
from app.schemas.notification_preference import NotificationPreferenceResponse, NotificationPreferenceUpdateRequest
from app.services.device_token_service import DeviceTokenService
from app.services.in_app_notification_service import InAppNotificationService
from app.services.notification_preference_service import NotificationPreferenceService
from app.services.session_validation import RegistrationSessionGuard
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()


@router.get("")
async def list_notifications(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    # R1: repeatable (`?category=activity&category=billing`); any of them matches. Omitted: every notification.
    category: list[NotificationGroup] | None = Query(default=None),
    unread_only: bool = Query(default=False),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: InAppNotificationService = Depends(get_in_app_notification_service),
) -> dict:
    items, total = await service.list_notifications(
        user_id=user_id, offset=(page - 1) * page_size, limit=page_size, groups=category, unread_only=unread_only
    )
    groups = await service.groups_of(items)
    data = [InAppNotificationResponse.of(item, groups[item.id]).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/unread-count")
async def get_unread_count(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: InAppNotificationService = Depends(get_in_app_notification_service),
) -> dict:
    count, by_category = await service.unread_summary(user_id)
    return success_response(
        data=UnreadCountResponse(unread_count=count, by_category=by_category).model_dump(mode="json")
    )


@router.post("/read-all")
async def mark_all_read(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: InAppNotificationService = Depends(get_in_app_notification_service),
) -> dict:
    marked = await service.mark_all_read(user_id)
    return success_response(
        data=MarkAllReadResponse(marked_read=marked).model_dump(mode="json"), message="All notifications marked read"
    )


@router.get("/preferences")
async def get_preferences(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: NotificationPreferenceService = Depends(get_notification_preference_service),
) -> dict:
    preference = await service.get_preferences(user_id)
    return success_response(data=NotificationPreferenceResponse.model_validate(preference).model_dump(mode="json"))


@router.patch("/preferences")
async def update_preferences(
    body: NotificationPreferenceUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: NotificationPreferenceService = Depends(get_notification_preference_service),
) -> dict:
    preference = await service.update_preferences(
        user_id=user_id, marketing_opt_in=body.marketing_opt_in, optional_channels=body.optional_channels
    )
    return success_response(
        data=NotificationPreferenceResponse.model_validate(preference).model_dump(mode="json"),
        message="Preferences updated",
    )


@router.get("/device-tokens")
async def list_device_tokens(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: DeviceTokenService = Depends(get_device_token_service),
) -> dict:
    """Unified Notifications Phase 0: the caller's own devices, valid or not. Never returns
    `credential`. A client finds its own row by `device_id` (for example to unregister on logout).
    Registered before `/{notification_id}` so the path is never read as a notification id."""
    tokens = await service.list_for_user(user_id)
    return success_response(data=[DeviceTokenResponse.model_validate(t).model_dump(mode="json") for t in tokens])


@router.post("/device-tokens", dependencies=[Depends(limit_device_registration)])
async def register_device_token(
    payload: RegisterDeviceTokenRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    session_guard: RegistrationSessionGuard = Depends(get_registration_session_guard),
    service: DeviceTokenService = Depends(get_device_token_service),
    db: AsyncSession = Depends(get_db),
) -> dict:
    # Unified Notifications Phase 0: platform, device_id and the credential shape are validated by
    # `RegisterDeviceTokenRequest` (422 on anything else).
    # M-A Phase 1: `session_guard` already checked the session once, before anything was written. The
    # service writes under the user's device-token lock and then runs the second check; an ended session
    # (401 SESSION_INACTIVE) or auth-service unavailable (503) raises there and `get_db` rolls the write
    # back. Committed here, so a 200 means the row is stored.
    token = await service.register(
        user_id=user_id, platform=payload.platform, device_id=payload.device_id, credential=payload.credential,
        apns_environment=payload.apns_environment, app_version=payload.app_version,
        session_id=session_guard.session_id,  # M-A Phase 2: the row is bound to this session
        before_commit=lambda: session_guard.require_active(stage="before_commit"),
    )
    await db.commit()
    return success_response(
        data=DeviceTokenResponse.model_validate(token).model_dump(mode="json"), message="Device token registered"
    )


@router.delete("/device-tokens/{device_token_id}")
async def unregister_device_token(
    device_token_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: DeviceTokenService = Depends(get_device_token_service),
) -> dict:
    await service.unregister(user_id=user_id, device_token_id=device_token_id)
    return success_response(data=None, message="Device token removed")


@router.get("/{notification_id}")
async def get_notification(
    notification_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: InAppNotificationService = Depends(get_in_app_notification_service),
) -> dict:
    notification = await service.get_notification(user_id=user_id, notification_id=notification_id)
    groups = await service.groups_of([notification])
    return success_response(
        data=InAppNotificationResponse.of(notification, groups[notification.id]).model_dump(mode="json")
    )


@router.post("/{notification_id}/read")
async def mark_read(
    notification_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: InAppNotificationService = Depends(get_in_app_notification_service),
) -> dict:
    notification = await service.mark_read(user_id=user_id, notification_id=notification_id)
    groups = await service.groups_of([notification])
    return success_response(
        data=InAppNotificationResponse.of(notification, groups[notification.id]).model_dump(mode="json"),
        message="Marked read",
    )
