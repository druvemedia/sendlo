"""admin-service's client for auth-service's admin-scoped endpoints."""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class AuthServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.auth_service_url, settings=settings)

    async def list_users(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, search: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if search:
            params["search"] = search
        return await self._client.request(
            "GET", "/api/v1/internal/users", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/users/{user_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    # ------------------------------------------------------------------
    # User lifecycle (Admin Control Plane project) — proxies
    # auth-service's `app/api/v1/internal_users.py` lifecycle routes.
    # ------------------------------------------------------------------
    async def update_user(
        self, *, admin_user_id: str, action_id: str, user_id: str, name: str | None, phone: str | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if phone is not None:
            body["phone"] = phone
        return await self._client.request(
            "PATCH", f"/api/v1/internal/users/{user_id}", admin_user_id=admin_user_id, action_id=action_id, json=body
        )

    async def set_user_status(
        self, *, admin_user_id: str, action_id: str, user_id: str, is_active: bool, reason: str | None
    ) -> dict[str, Any]:
        return await self._client.request(
            "PATCH",
            f"/api/v1/internal/users/{user_id}/status",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"is_active": is_active, "reason": reason},
        )

    async def delete_user(self, *, admin_user_id: str, action_id: str, user_id: str, reason: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE",
            f"/api/v1/internal/users/{user_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"reason": reason},
        )

    # ------------------------------------------------------------------
    # Account deletion requests (Sendlo V1.1.1) — proxies auth-service's
    # `app/api/v1/internal_deletion_requests.py`.
    # ------------------------------------------------------------------
    async def list_deletion_requests(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, status: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        if user_id:
            params["user_id"] = user_id
        return await self._client.request(
            "GET", "/api/v1/internal/deletion-requests", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_deletion_request(self, *, admin_user_id: str, action_id: str, request_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/deletion-requests/{request_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    async def approve_deletion_request(self, *, admin_user_id: str, action_id: str, request_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"/api/v1/internal/deletion-requests/{request_id}/approve",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def reject_deletion_request(
        self, *, admin_user_id: str, action_id: str, request_id: str, reason_code: str, note: str | None
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"/api/v1/internal/deletion-requests/{request_id}/reject",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"reason_code": reason_code, "note": note},
        )

    async def get_open_deletion_request_for_user(
        self, *, admin_user_id: str, action_id: str, user_id: str
    ) -> dict[str, Any] | None:
        """The user's open (PENDING/APPROVED/DELETING) request, or None."""
        result = await self._client.request(
            "GET", f"/api/v1/internal/users/{user_id}/deletion-request", admin_user_id=admin_user_id, action_id=action_id
        )
        return result.get("data")

    # Worker-facing (Sendlo V1.1.2) — called only by account-deletion-worker.
    async def auto_approve_due_deletion_requests(self, *, admin_user_id: str, action_id: str, limit: int) -> list[str]:
        result = await self._client.request(
            "POST", "/api/v1/internal/deletion-requests/auto-approve-due",
            admin_user_id=admin_user_id, action_id=action_id, params={"limit": limit},
        )
        return list(result["data"]["approved_ids"])

    async def start_due_deletion_requests(self, *, admin_user_id: str, action_id: str, limit: int) -> list[dict]:
        result = await self._client.request(
            "POST", "/api/v1/internal/deletion-requests/start-due",
            admin_user_id=admin_user_id, action_id=action_id, params={"limit": limit},
        )
        return list(result["data"]["started"])

    async def complete_deletion_request(self, *, admin_user_id: str, action_id: str, request_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/deletion-requests/{request_id}/complete",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    # Sendlo V1.1.4
    async def dispatch_deletion_notifications(self, *, admin_user_id: str, action_id: str, limit: int) -> dict[str, Any]:
        result = await self._client.request(
            "POST", "/api/v1/internal/deletion-requests/notifications/dispatch",
            admin_user_id=admin_user_id, action_id=action_id, params={"limit": limit},
        )
        return result["data"]

    async def put_deletion_progress(
        self, *, admin_user_id: str, action_id: str, request_id: str, categories: list[dict]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT", f"/api/v1/internal/deletion-requests/{request_id}/progress",
            admin_user_id=admin_user_id, action_id=action_id, json={"categories": categories},
        )

    async def deletion_request_stats(
        self, *, admin_user_id: str, action_id: str, start_grace_seconds: int
    ) -> dict[str, Any]:
        result = await self._client.request(
            "GET", "/api/v1/internal/deletion-requests/stats",
            admin_user_id=admin_user_id, action_id=action_id, params={"start_grace_seconds": start_grace_seconds},
        )
        return result["data"]

    async def restore_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/users/{user_id}/restore", admin_user_id=admin_user_id, action_id=action_id
        )

    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        """Super Admin Control Plane project — one step of the cross-service
        user hard-delete saga (see `app/services/user_deletion_service.py`).
        Physically removes the row; distinct from `delete_user` above
        (soft-delete)."""
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge", admin_user_id=admin_user_id, action_id=action_id
        )

    # ------------------------------------------------------------------
    # Admin sign-in codes. `admin_user_id` is the admin the code concerns, not
    # an authenticated caller: these calls happen before there is a session.
    # The header is audit context, never authorization — see
    # `sendlo_shared.security.service_credential`.
    # ------------------------------------------------------------------
    async def request_otp(
        self, *, admin_user_id: str, action_id: str, channel: str, identifier: str, deliver: bool,
        ip_address: str | None,
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            "/api/v1/internal/otp/request",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"channel": channel, "identifier": identifier, "deliver": deliver, "ip_address": ip_address},
        )

    async def verify_otp(
        self, *, admin_user_id: str, action_id: str, channel: str, identifier: str, code: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            "/api/v1/internal/otp/verify",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"channel": channel, "identifier": identifier, "code": code},
        )

    # H1.1b (2026-11-24): first step of the manual USER_HARD_DELETE saga.
    async def lock_user_for_deletion(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        """Idempotently lock the account before any cleanup: sets the same
        `deletion_requested_at` restriction a self-service request sets
        (login/refresh refused, user in the restricted set) and revokes every
        session. Deletes nothing. 409 while the user has an open self-service
        deletion request (that request owns the lifecycle)."""
        return await self._client.request(
            "POST", f"/api/v1/internal/users/{user_id}/deletion-lock", admin_user_id=admin_user_id, action_id=action_id
        )

    # Sendlo V1.1.3 saga step `auth-service:avatar-object`.
    async def purge_avatar_objects(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/avatar-objects", admin_user_id=admin_user_id, action_id=action_id
        )
