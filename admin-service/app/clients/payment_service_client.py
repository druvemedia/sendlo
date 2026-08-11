"""admin-service's client for payment-service's admin-scoped endpoints."""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class PaymentServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.payment_service_url, settings=settings)

    async def list_plans(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/plans", admin_user_id=admin_user_id, action_id=action_id
        )

    async def update_plan(
        self, *, admin_user_id: str, action_id: str, plan_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PATCH",
            f"/api/v1/internal/plans/{plan_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json=changes,
        )

    async def create_plan(self, *, admin_user_id: str, action_id: str, plan: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "POST", "/api/v1/internal/plans", admin_user_id=admin_user_id, action_id=action_id, json=plan
        )

    async def list_subscriptions(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, status: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        return await self._client.request(
            "GET", "/api/v1/internal/subscriptions", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def list_payments(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, status: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        return await self._client.request(
            "GET", "/api/v1/internal/payments", admin_user_id=admin_user_id, action_id=action_id, params=params
        )
