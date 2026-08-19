"""Wraps `NotificationServiceClient`'s mutating calls with admin-service's
own audit record (`admin.admin_audit_log`) — the exact same pattern
`EntitlementOverrideAdminService` already established: recorded on both
success AND failure, correlated with notification-service's own log via a
shared `action_id`, never merged. Read-only calls (list/get/preview) pass
straight through with no audit entry, matching every other read-only
admin-scoped route in this codebase.
"""

import uuid

from app.clients.notification_service_client import NotificationServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from app.services.audience_resolver_service import AudienceResolverService
from sendlo_shared.exceptions import AppException, ConflictException

# Every `target_type` an `_audited_call` in this file ever records (Gates
# 2/7) — the fixed set the new notification-scoped audit-logs view filters
# to, distinct from the generic `/admin/audit-logs` route which shows
# every admin action across every domain.
NOTIFICATION_AUDIT_TARGET_TYPES = [
    "notification_template", "notification_rule", "notification_delivery", "notification_campaign",
]


class NotificationAdminService:
    def __init__(
        self,
        *,
        client: NotificationServiceClient,
        audit_log_repo: AuditLogRepository,
        audience_resolver: AudienceResolverService,
        campaign_confirmation_threshold: int,
    ) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo
        self._audience_resolver = audience_resolver
        self._campaign_confirmation_threshold = campaign_confirmation_threshold

    async def _audited_call(self, *, admin_id: uuid.UUID, action: str, target_type: str, target_id: str | None, call):
        action_id = str(uuid.uuid4())
        try:
            result = await call(action_id)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id, action=action, target_type=target_type, target_id=target_id,
                payload={"action_id": action_id, "service": "notification-service", "success": False, "error": exc.message},
            )
            raise
        await self._audit_log_repo.record(
            admin_user_id=admin_id, action=action, target_type=target_type, target_id=target_id,
            payload={"action_id": action_id, "service": "notification-service", "after": result.get("data"), "success": True},
        )
        return result

    # ------------------------------------------------------------------
    # Reads — no audit wrap.
    # ------------------------------------------------------------------
    async def list_templates(self, *, admin_id: uuid.UUID, **kwargs) -> dict:
        return await self._client.list_templates(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), **kwargs)

    async def get_template(self, *, admin_id: uuid.UUID, template_id: str) -> dict:
        return await self._client.get_template(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), template_id=template_id)

    async def list_versions(self, *, admin_id: uuid.UUID, template_id: str) -> dict:
        return await self._client.list_versions(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), template_id=template_id)

    async def preview_template(self, *, admin_id: uuid.UUID, template_id: str, version_id: str | None, variables: dict) -> dict:
        return await self._client.preview_template(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), template_id=template_id,
            version_id=version_id, variables=variables,
        )

    async def list_rules(self, *, admin_id: uuid.UUID, page: int, page_size: int, **kwargs) -> dict:
        return await self._client.list_rules(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, **kwargs
        )

    async def get_rule(self, *, admin_id: uuid.UUID, rule_id: str) -> dict:
        return await self._client.get_rule(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), rule_id=rule_id)

    async def list_deliveries(self, *, admin_id: uuid.UUID, **kwargs) -> dict:
        return await self._client.list_deliveries(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), **kwargs)

    async def get_delivery(self, *, admin_id: uuid.UUID, delivery_id: str) -> dict:
        return await self._client.get_delivery(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), delivery_id=delivery_id)

    # ------------------------------------------------------------------
    # Dashboard / analytics / health (Gate 8) — thin proxies to
    # notification-service's own aggregation, same "owning service
    # aggregates, admin-service only adds RBAC" convention as
    # `DashboardService`'s existing proxies in this module's sibling files.
    # ------------------------------------------------------------------
    async def get_dashboard_overview(self, *, admin_id: uuid.UUID) -> dict:
        return await self._client.get_dashboard_overview(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    async def get_channel_stats(self, *, admin_id: uuid.UUID, **kwargs) -> dict:
        return await self._client.get_channel_stats(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), **kwargs)

    async def get_health(self, *, admin_id: uuid.UUID) -> dict:
        return await self._client.get_health(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    # ------------------------------------------------------------------
    # User notification-preference / device-token visibility (Gate 8)
    # ------------------------------------------------------------------
    async def get_user_preferences(self, *, admin_id: uuid.UUID, user_id: str) -> dict:
        return await self._client.get_user_preferences(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), user_id=user_id
        )

    async def list_user_device_tokens(self, *, admin_id: uuid.UUID, user_id: str) -> dict:
        return await self._client.list_user_device_tokens(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), user_id=user_id
        )

    # ------------------------------------------------------------------
    # Notification-scoped audit logs (Gate 8) — admin-service's OWN audit
    # trail (`admin.admin_audit_log`), pre-filtered to the four
    # notification target_types, never notification-service's data. No
    # client call — same DB this service already has `self._audit_log_repo`
    # for.
    # ------------------------------------------------------------------
    async def list_notification_audit_logs(
        self, *, offset: int, limit: int, action: str | None = None, target_id: str | None = None
    ) -> tuple[list, int]:
        return await self._audit_log_repo.list_page(
            offset=offset, limit=limit, action=action, target_types=NOTIFICATION_AUDIT_TARGET_TYPES,
            target_id=target_id,
        )

    # ------------------------------------------------------------------
    # Writes — audited.
    # ------------------------------------------------------------------
    async def create_template(self, *, admin_id: uuid.UUID, template: dict) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_template.created", target_type="notification_template",
            target_id=template.get("notification_key"),
            call=lambda action_id: self._client.create_template(
                admin_user_id=str(admin_id), action_id=action_id, template=template
            ),
        )

    async def create_version(self, *, admin_id: uuid.UUID, template_id: str, content: dict) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_template.version_created", target_type="notification_template",
            target_id=template_id,
            call=lambda action_id: self._client.create_version(
                admin_user_id=str(admin_id), action_id=action_id, template_id=template_id, content=content
            ),
        )

    async def publish_version(self, *, admin_id: uuid.UUID, template_id: str, version_id: str) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_template.version_published", target_type="notification_template",
            target_id=template_id,
            call=lambda action_id: self._client.publish_version(
                admin_user_id=str(admin_id), action_id=action_id, template_id=template_id, version_id=version_id
            ),
        )

    async def rollback_version(self, *, admin_id: uuid.UUID, template_id: str, version_id: str) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_template.rolled_back", target_type="notification_template",
            target_id=template_id,
            call=lambda action_id: self._client.rollback_version(
                admin_user_id=str(admin_id), action_id=action_id, template_id=template_id, version_id=version_id
            ),
        )

    async def test_send_template(self, *, admin_id: uuid.UUID, template_id: str, to_email: str, variables: dict) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_template.test_sent", target_type="notification_template",
            target_id=template_id,
            call=lambda action_id: self._client.test_send_template(
                admin_user_id=str(admin_id), action_id=action_id, template_id=template_id, to_email=to_email,
                variables=variables,
            ),
        )

    async def create_rule(self, *, admin_id: uuid.UUID, rule: dict) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_rule.created", target_type="notification_rule",
            target_id=rule.get("notification_key"),
            call=lambda action_id: self._client.create_rule(admin_user_id=str(admin_id), action_id=action_id, rule=rule),
        )

    async def update_rule(self, *, admin_id: uuid.UUID, rule_id: str, changes: dict) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_rule.updated", target_type="notification_rule", target_id=rule_id,
            call=lambda action_id: self._client.update_rule(
                admin_user_id=str(admin_id), action_id=action_id, rule_id=rule_id, changes=changes
            ),
        )

    async def retry_delivery(self, *, admin_id: uuid.UUID, delivery_id: str) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_delivery.retried", target_type="notification_delivery",
            target_id=delivery_id,
            call=lambda action_id: self._client.retry_delivery(
                admin_user_id=str(admin_id), action_id=action_id, delivery_id=delivery_id
            ),
        )

    # ------------------------------------------------------------------
    # Campaigns (Gate 7)
    # ------------------------------------------------------------------
    async def estimate_audience(self, *, admin_id: uuid.UUID, segment_filter: dict) -> dict:
        """Pure preview — resolves the audience but creates nothing,
        neither here nor in notification-service. No audit entry (same
        "reads don't audit" convention as every other read in this
        service) since nothing is committed."""
        recipient_ids = await self._audience_resolver.resolve(admin_id=admin_id, segment_filter=segment_filter)
        return {"audience_estimate": len(recipient_ids)}

    async def list_campaigns(self, *, admin_id: uuid.UUID, page: int, page_size: int, status: str | None = None) -> dict:
        return await self._client.list_campaigns(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, status=status
        )

    async def get_campaign(self, *, admin_id: uuid.UUID, campaign_id: str) -> dict:
        return await self._client.get_campaign(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), campaign_id=campaign_id
        )

    async def create_campaign(self, *, admin_id: uuid.UUID, campaign: dict) -> dict:
        """Resolves the audience HERE (admin-service, the only service
        with the credentials to) and hands notification-service the
        already-resolved `resolved_recipient_ids`/`audience_estimate` —
        see `NotificationCampaignService`'s own module docstring in
        notification-service for the full reasoning. Always creates a
        DRAFT; committing to an actual send is a separate, `notifications.
        send`-gated step (`send_campaign` below)."""
        recipient_ids = await self._audience_resolver.resolve(
            admin_id=admin_id, segment_filter=campaign.get("segment_filter") or {}
        )
        payload = dict(campaign)
        payload["created_by"] = str(admin_id)
        payload["resolved_recipient_ids"] = sorted(recipient_ids)
        payload["audience_estimate"] = len(recipient_ids)
        return await self._audited_call(
            admin_id=admin_id, action="notification_campaign.created", target_type="notification_campaign",
            target_id=payload.get("name"),
            call=lambda action_id: self._client.create_campaign(
                admin_user_id=str(admin_id), action_id=action_id, campaign=payload
            ),
        )

    async def send_campaign(self, *, admin_id: uuid.UUID, campaign_id: str, confirmed: bool) -> dict:
        """The actual commit-to-send action — `notifications.send`-gated
        at the route level. Enforces the confirmation-threshold gate
        server-side (plan §17 item 3/H2): a large audience requires
        `confirmed=true` explicitly in the request, a scripted caller
        can't silently skip the same confirmation a human would see in a
        UI dialog."""
        current = await self.get_campaign(admin_id=admin_id, campaign_id=campaign_id)
        audience_estimate = (current.get("data") or {}).get("campaign", {}).get("audience_estimate") or 0
        if audience_estimate > self._campaign_confirmation_threshold and not confirmed:
            raise ConflictException(
                f"Campaign audience ({audience_estimate}) exceeds the confirmation threshold "
                f"({self._campaign_confirmation_threshold}) — resend with confirmed=true to proceed"
            )
        return await self._audited_call(
            admin_id=admin_id, action="notification_campaign.sent", target_type="notification_campaign",
            target_id=campaign_id,
            call=lambda action_id: self._client.send_campaign(
                admin_user_id=str(admin_id), action_id=action_id, campaign_id=campaign_id
            ),
        )

    async def cancel_campaign(self, *, admin_id: uuid.UUID, campaign_id: str) -> dict:
        return await self._audited_call(
            admin_id=admin_id, action="notification_campaign.cancelled", target_type="notification_campaign",
            target_id=campaign_id,
            call=lambda action_id: self._client.cancel_campaign(
                admin_user_id=str(admin_id), action_id=action_id, campaign_id=campaign_id
            ),
        )
