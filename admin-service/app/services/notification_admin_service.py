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
from sendlo_shared.exceptions import AppException


class NotificationAdminService:
    def __init__(self, *, client: NotificationServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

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

    async def list_rules(self, *, admin_id: uuid.UUID, page: int, page_size: int) -> dict:
        return await self._client.list_rules(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size)

    async def get_rule(self, *, admin_id: uuid.UUID, rule_id: str) -> dict:
        return await self._client.get_rule(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), rule_id=rule_id)

    async def list_deliveries(self, *, admin_id: uuid.UUID, **kwargs) -> dict:
        return await self._client.list_deliveries(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), **kwargs)

    async def get_delivery(self, *, admin_id: uuid.UUID, delivery_id: str) -> dict:
        return await self._client.get_delivery(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), delivery_id=delivery_id)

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
