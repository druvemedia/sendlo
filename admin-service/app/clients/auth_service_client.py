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

    async def request_password_reset_otp(self, *, admin_user_id: str, action_id: str, email: str) -> dict[str, Any]:
        """`admin_user_id` here is the TARGET admin the reset concerns, not
        necessarily an authenticated caller — the self-service "forgot
        password" flow happens before the admin has a session at all. The
        header is audit context ("which admin this action is about"), never
        authorization — see `sendlo_shared.security.service_credential`."""
        return await self._client.request(
            "POST",
            "/api/v1/internal/otp/request",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"identifier": email},
        )

    async def verify_password_reset_otp(
        self, *, admin_user_id: str, action_id: str, email: str, code: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            "/api/v1/internal/otp/verify",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"identifier": email, "code": code},
        )
