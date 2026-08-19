"""`/api/v1/admin/notifications/*` — proxies to notification-service's
`/api/v1/internal/{templates,rules,deliveries,campaigns}` (Notification
Platform project, Gates 2 and 7). Reads gated by `notifications.read`;
template/rule/delivery-retry mutations gated by `notifications.write`;
actually committing a manual campaign to send (immediate or scheduled) or
cancelling one is `notifications.send`, SUPER_ADMIN-only — building/
previewing a DRAFT campaign and estimating its audience stays
`notifications.write`, per H3's "an ADMIN can build without being trusted
to blast the user base" split already applied to templates/rules.
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_notification_admin_service, require_permission
from app.services.notification_admin_service import NotificationAdminService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/notifications")


def _passthrough(result: dict, message: str | None = None) -> dict:
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), message=message or result.get("message", "Success"),
        metadata=ResponseMetadata(**metadata) if metadata else None,
    )


# ----------------------------------------------------------------------
# Templates / versions
# ----------------------------------------------------------------------
@router.get("/templates")
async def list_templates(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    category: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.list_templates(
        admin_id=admin_id, page=page, page_size=page_size, category=category, channel=channel
    )
    return _passthrough(result)


@router.post("/templates")
async def create_template(
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.create_template(admin_id=admin_id, template=payload)
    return _passthrough(result, message="Template created")


@router.get("/templates/{template_id}")
async def get_template(
    template_id: str,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_template(admin_id=admin_id, template_id=template_id)
    return _passthrough(result)


@router.get("/templates/{template_id}/versions")
async def list_versions(
    template_id: str,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.list_versions(admin_id=admin_id, template_id=template_id)
    return _passthrough(result)


@router.post("/templates/{template_id}/versions")
async def create_version(
    template_id: str,
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.create_version(admin_id=admin_id, template_id=template_id, content=payload.get("content", {}))
    return _passthrough(result, message="Draft version created")


@router.post("/templates/{template_id}/versions/{version_id}/publish")
async def publish_version(
    template_id: str,
    version_id: str,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.publish_version(admin_id=admin_id, template_id=template_id, version_id=version_id)
    return _passthrough(result, message="Version published")


@router.post("/templates/{template_id}/versions/{version_id}/rollback")
async def rollback_version(
    template_id: str,
    version_id: str,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.rollback_version(admin_id=admin_id, template_id=template_id, version_id=version_id)
    return _passthrough(result, message="Rolled back (published as a new version)")


@router.post("/templates/{template_id}/preview")
async def preview_template(
    template_id: str,
    payload: dict,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.preview_template(
        admin_id=admin_id, template_id=template_id, version_id=payload.get("version_id"),
        variables=payload.get("variables", {}),
    )
    return _passthrough(result)


@router.post("/templates/{template_id}/test-send")
async def test_send_template(
    template_id: str,
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.test_send_template(
        admin_id=admin_id, template_id=template_id, to_email=payload["to_email"], variables=payload.get("variables", {})
    )
    return _passthrough(result, message="Test send attempted")


# ----------------------------------------------------------------------
# Rules
# ----------------------------------------------------------------------
@router.get("/rules")
async def list_rules(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    trigger_type: str | None = Query(default=None),
    enabled: bool | None = Query(default=None),
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    """`trigger_type=scheduled_check` is the "Scheduled notifications" admin
    view — the same rules list, filtered."""
    result = await service.list_rules(
        admin_id=admin_id, page=page, page_size=page_size, trigger_type=trigger_type, enabled=enabled
    )
    return _passthrough(result)


@router.post("/rules")
async def create_rule(
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.create_rule(admin_id=admin_id, rule=payload)
    return _passthrough(result, message="Rule created")


@router.get("/rules/{rule_id}")
async def get_rule(
    rule_id: str,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_rule(admin_id=admin_id, rule_id=rule_id)
    return _passthrough(result)


@router.patch("/rules/{rule_id}")
async def update_rule(
    rule_id: str,
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.update_rule(admin_id=admin_id, rule_id=rule_id, changes=payload)
    return _passthrough(result, message="Rule updated")


# ----------------------------------------------------------------------
# Deliveries
# ----------------------------------------------------------------------
@router.get("/deliveries")
async def list_deliveries(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    notification_key: str | None = Query(default=None),
    recipient_user_id: uuid.UUID | None = Query(default=None),
    campaign_id: uuid.UUID | None = Query(default=None),
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    """`campaign_id` scopes this same delivery-history view to one
    campaign's recipients — the "campaign recipient information"
    requirement, no separate endpoint needed."""
    result = await service.list_deliveries(
        admin_id=admin_id, page=page, page_size=page_size, status=status, channel=channel,
        notification_key=notification_key, recipient_user_id=str(recipient_user_id) if recipient_user_id else None,
        campaign_id=str(campaign_id) if campaign_id else None,
    )
    return _passthrough(result)


@router.get("/deliveries/{delivery_id}")
async def get_delivery(
    delivery_id: str,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_delivery(admin_id=admin_id, delivery_id=delivery_id)
    return _passthrough(result)


@router.post("/deliveries/{delivery_id}/retry")
async def retry_delivery(
    delivery_id: str,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.retry_delivery(admin_id=admin_id, delivery_id=delivery_id)
    return _passthrough(result, message="Delivery re-queued")


# ----------------------------------------------------------------------
# Campaigns (Gate 7)
# ----------------------------------------------------------------------
@router.post("/campaigns/estimate")
async def estimate_campaign_audience(
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    """A pure preview — resolves the audience (individual/multiple users,
    or a segment: plan, subscription status, Instagram connection, usage
    threshold) and returns only its size. Creates nothing, in either
    service."""
    result = await service.estimate_audience(admin_id=admin_id, segment_filter=payload.get("segment_filter") or {})
    return success_response(data=result)


@router.get("/campaigns")
async def list_campaigns(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.list_campaigns(admin_id=admin_id, page=page, page_size=page_size, status=status)
    return _passthrough(result)


@router.post("/campaigns")
async def create_campaign(
    payload: dict,
    admin_id=Depends(require_permission("notifications.write")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    """Resolves the audience and creates a DRAFT campaign — does NOT send
    or schedule anything (that's `POST /campaigns/{id}/send`, gated by
    `notifications.send`)."""
    result = await service.create_campaign(admin_id=admin_id, campaign=payload)
    return _passthrough(result, message="Campaign created")


@router.get("/campaigns/{campaign_id}")
async def get_campaign(
    campaign_id: str,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_campaign(admin_id=admin_id, campaign_id=campaign_id)
    return _passthrough(result)


@router.post("/campaigns/{campaign_id}/send")
async def send_campaign(
    campaign_id: str,
    payload: dict | None = None,
    admin_id=Depends(require_permission("notifications.send")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    """Commits a DRAFT campaign to SCHEDULED or SENDING. A resolved
    audience larger than `campaign_confirmation_threshold` requires an
    explicit `{"confirmed": true}` body — returns 409 without it (plan
    §17 item 3/H2)."""
    confirmed = bool((payload or {}).get("confirmed"))
    result = await service.send_campaign(admin_id=admin_id, campaign_id=campaign_id, confirmed=confirmed)
    return _passthrough(result, message="Campaign committed to send")


@router.post("/campaigns/{campaign_id}/cancel")
async def cancel_campaign(
    campaign_id: str,
    admin_id=Depends(require_permission("notifications.send")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.cancel_campaign(admin_id=admin_id, campaign_id=campaign_id)
    return _passthrough(result, message="Campaign cancelled")


# ----------------------------------------------------------------------
# Dashboard / analytics / channel stats / health (Gate 8) — thin proxies,
# `notifications.read`-gated, matching the "owning service aggregates,
# admin-service only adds RBAC" convention `admin-service/app/api/v1/
# dashboard.py`'s messaging/revenue/growth routes already established.
# ----------------------------------------------------------------------
@router.get("/dashboard/overview")
async def get_dashboard_overview(
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_dashboard_overview(admin_id=admin_id)
    return _passthrough(result)


@router.get("/dashboard/channels")
async def get_channel_stats(
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_channel_stats(
        admin_id=admin_id, date_from=date_from.isoformat() if date_from else None,
        date_to=date_to.isoformat() if date_to else None,
    )
    return _passthrough(result)


@router.get("/dashboard/health")
async def get_health(
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    """Provider-configured booleans + dispatch-backlog/overdue-campaign
    counts — a data-driven proxy for provider/worker health, never raw
    credentials (see `notification-service`'s `NotificationHealthResponse`
    docstring for why there's no real cross-service heartbeat to report on
    directly)."""
    result = await service.get_health(admin_id=admin_id)
    return _passthrough(result)


# ----------------------------------------------------------------------
# User notification-preference / device-token visibility (Gate 8) —
# device-token STATUS only, never the underlying push `credential`
# (excluded at the notification-service schema level; see `DeviceToken
# Response`'s own docstring).
# ----------------------------------------------------------------------
@router.get("/users/{user_id}/preferences")
async def get_user_preferences(
    user_id: uuid.UUID,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.get_user_preferences(admin_id=admin_id, user_id=str(user_id))
    return _passthrough(result)


@router.get("/users/{user_id}/device-tokens")
async def list_user_device_tokens(
    user_id: uuid.UUID,
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    result = await service.list_user_device_tokens(admin_id=admin_id, user_id=str(user_id))
    return _passthrough(result)


# ----------------------------------------------------------------------
# Notification-scoped audit logs (Gate 8) — admin-service's own audit
# trail, pre-filtered to notification-domain target_types. Distinct from
# the generic `audit_logs.read`-gated `/admin/audit-logs` route: this one
# is `notifications.read`-gated, so an ADMIN who can see notification data
# but not the platform-wide audit trail still sees notification-specific
# history.
# ----------------------------------------------------------------------
@router.get("/audit-logs")
async def list_notification_audit_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    action: str | None = Query(default=None),
    target_id: str | None = Query(default=None),
    admin_id=Depends(require_permission("notifications.read")),
    service: NotificationAdminService = Depends(get_notification_admin_service),
) -> dict:
    items, total = await service.list_notification_audit_logs(
        offset=(page - 1) * page_size, limit=page_size, action=action, target_id=target_id
    )
    data = [
        {
            "id": str(item.id),
            "admin_user_id": str(item.admin_user_id) if item.admin_user_id else None,
            "action": item.action,
            "target_type": item.target_type,
            "target_id": item.target_id,
            "payload": item.payload,
            "created_at": item.created_at.isoformat(),
        }
        for item in items
    ]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))
