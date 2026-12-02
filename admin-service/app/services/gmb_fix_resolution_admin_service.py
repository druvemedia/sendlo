"""GMB-AUTOFIX M2.5: admin-service side of the two-person manual resolution of a GMB fix whose Google write may have
been applied but can no longer be checked ("W5"). Wraps `GmbServiceClient` with admin-service's OWN audit record —
same pattern as `ReviewAdminService`: reads skip the audit table; every request / approval / rejection records a
success or failure entry.

Authorization is the dedicated RBAC permission on each route (`gmb.fix_resolutions.read` / `.resolve`). The acting
administrator is ALWAYS the authenticated `admin_id` from admin-service's own JWT, forwarded as `X-Admin-User-ID` —
the request body never names an administrator. gmb-service enforces the rest (W5 eligibility, a DIFFERENT approver,
write-once storage) and its machine-readable conflict codes are passed through.

The audit payload holds the fix id, the step, the outcome and gmb-service's error code — not the evidence reference,
which lives in gmb-service's append-only history (one authoritative copy).
"""

import uuid

from app.clients.gmb_service_client import GmbServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import AppException


class GmbFixResolutionAdminService:
    def __init__(self, *, client: GmbServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

    async def list(self, *, admin_id: uuid.UUID, state: str, page: int, page_size: int) -> dict:
        # Read-only — no audit entry.
        return await self._client.list_fix_resolutions(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()),
                                                       state=state, page=page, page_size=page_size)

    async def get(self, *, admin_id: uuid.UUID, fix_id: uuid.UUID) -> dict:
        # Read-only — no audit entry.
        return await self._client.get_fix_resolution(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()),
                                                     fix_id=str(fix_id))

    async def act(self, *, admin_id: uuid.UUID, fix_id: uuid.UUID, body: dict) -> dict:
        action_id = str(uuid.uuid4())
        step = body.get("action")
        audit_action = f"gmb.fix_resolution.{ {'request': 'requested', 'approve': 'approved', 'reject': 'rejected'}[step] }"
        payload = {"action_id": action_id, "step": step, "outcome": body.get("outcome"),
                   "request_id": str(body["request_id"]) if body.get("request_id") else None}
        try:
            result = await self._client.act_on_fix_resolution(admin_user_id=str(admin_id), action_id=action_id,
                                                              fix_id=str(fix_id), body=body)
        except AppException as exc:
            code = next((e.get("code") for e in exc.errors if isinstance(e, dict) and e.get("code")), None)
            await self._audit_log_repo.record(
                admin_user_id=admin_id, action=audit_action, target_type="gmb_fix", target_id=str(fix_id),
                payload={**payload, "success": False, "error": exc.message, "error_code": code})
            raise
        data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id, action=audit_action, target_type="gmb_fix", target_id=str(fix_id),
            payload={**payload, "success": True, "created": data.get("created")})
        return result
