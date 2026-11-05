"""admin-service's client for payment-service's admin-scoped endpoints."""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


_PURGE_TIMEOUT_SECONDS = 120.0  # Sendlo V1.1.3: cleanup calls (provider + object storage) outlive the default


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

    # ------------------------------------------------------------------
    # Plan lifecycle (Admin Control Plane project) — proxies
    # payment-service's `app/api/v1/internal_plan.py` lifecycle routes.
    # ------------------------------------------------------------------
    async def duplicate_plan(
        self, *, admin_user_id: str, action_id: str, plan_id: str, new_slug: str, new_name: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"/api/v1/internal/plans/{plan_id}/duplicate",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"new_slug": new_slug, "new_name": new_name},
        )

    async def archive_plan(self, *, admin_user_id: str, action_id: str, plan_id: str) -> dict[str, Any]:
        return await self._client.request(
            "PATCH", f"/api/v1/internal/plans/{plan_id}/archive", admin_user_id=admin_user_id, action_id=action_id
        )

    async def restore_plan(self, *, admin_user_id: str, action_id: str, plan_id: str) -> dict[str, Any]:
        return await self._client.request(
            "PATCH", f"/api/v1/internal/plans/{plan_id}/restore", admin_user_id=admin_user_id, action_id=action_id
        )

    async def delete_plan(self, *, admin_user_id: str, action_id: str, plan_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/plans/{plan_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    # ------------------------------------------------------------------
    # Free Plan convenience alias (Super Admin Control Plane project,
    # §6g/D2) — proxies payment-service's `/internal/plans/free` alias
    # routes, which themselves resolve `slug="free"` and delegate to the
    # exact same `get_plan_by_slug`/`update_plan` service methods every
    # other plan uses. No parallel Free-Plan-only surface.
    # ------------------------------------------------------------------
    async def get_free_plan(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/plans/free", admin_user_id=admin_user_id, action_id=action_id
        )

    async def update_free_plan(self, *, admin_user_id: str, action_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "PATCH",
            "/api/v1/internal/plans/free",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json=changes,
        )

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project) — see
    # `app/services/user_deletion_service.py`.
    # ------------------------------------------------------------------
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge", admin_user_id=admin_user_id, action_id=action_id
        )

    # ------------------------------------------------------------------
    # Feature catalog (Admin Control Plane project) — proxies
    # payment-service's `app/api/v1/internal_feature.py`. The DB-backed
    # catalog there is authoritative; admin-service never hardcodes a
    # feature list.
    # ------------------------------------------------------------------
    async def list_features(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/features", admin_user_id=admin_user_id, action_id=action_id
        )

    async def create_feature(self, *, admin_user_id: str, action_id: str, feature: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "POST", "/api/v1/internal/features", admin_user_id=admin_user_id, action_id=action_id, json=feature
        )

    async def update_feature(
        self, *, admin_user_id: str, action_id: str, feature_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PATCH",
            f"/api/v1/internal/features/{feature_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json=changes,
        )

    async def set_feature_status(
        self, *, admin_user_id: str, action_id: str, feature_id: str, status: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "PATCH",
            f"/api/v1/internal/features/{feature_id}/status",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"status": status},
        )

    async def list_subscriptions(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, status: str | None = None,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        if plan_id:
            # Notification Platform project, Gate 7: manual-campaign
            # audience resolution's "everyone on plan X" filter.
            params["plan_id"] = plan_id
        return await self._client.request(
            "GET", "/api/v1/internal/subscriptions", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    # ------------------------------------------------------------------
    # User-keyed entitlement overrides (Admin Control Plane project) — the
    # PRIMARY contract, replacing subscription-keyed overrides as the
    # surface admin-service builds against. Works for a user with no
    # subscription at all (free tier) — payment-service is authoritative
    # for that; admin-service adds no subscription prerequisite here.
    # The subscription-keyed methods below (`get_entitlement_override`
    # etc.) are kept, unmodified, only for whatever still calls them
    # today — no new code should call them.
    # ------------------------------------------------------------------
    async def get_user_entitlement_override(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"/api/v1/internal/users/{user_id}/entitlement-overrides",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def set_user_entitlement_override(
        self, *, admin_user_id: str, action_id: str, user_id: str, override: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT",
            f"/api/v1/internal/users/{user_id}/entitlement-overrides",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json=override,
        )

    async def delete_user_entitlement_override(
        self, *, admin_user_id: str, action_id: str, user_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "DELETE",
            f"/api/v1/internal/users/{user_id}/entitlement-overrides",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    # ------------------------------------------------------------------
    # Deprecated subscription-keyed overrides — kept only for whatever
    # existing admin-service code already depends on them (see module
    # docstring on `internal_subscription_overrides.py` in payment-service).
    # ------------------------------------------------------------------
    async def get_entitlement_override(self, *, admin_user_id: str, action_id: str, subscription_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"/api/v1/internal/subscriptions/{subscription_id}/entitlement-overrides",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def set_entitlement_override(
        self, *, admin_user_id: str, action_id: str, subscription_id: str, override: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PUT",
            f"/api/v1/internal/subscriptions/{subscription_id}/entitlement-overrides",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json=override,
        )

    async def delete_entitlement_override(
        self, *, admin_user_id: str, action_id: str, subscription_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "DELETE",
            f"/api/v1/internal/subscriptions/{subscription_id}/entitlement-overrides",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    async def admin_assign_plan(
        self, *, admin_user_id: str, action_id: str, user_id: str, plan_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            "/api/v1/internal/subscriptions/admin-assign",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"user_id": user_id, "plan_id": plan_id},
        )

    async def admin_cancel_subscription(
        self, *, admin_user_id: str, action_id: str, subscription_id: str, refund: bool, reason: str | None
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST",
            f"/api/v1/internal/subscriptions/{subscription_id}/admin-cancel",
            admin_user_id=admin_user_id,
            action_id=action_id,
            json={"refund": refund, "reason": reason},
        )

    async def hard_delete_subscription(self, *, admin_user_id: str, action_id: str, subscription_id: str) -> dict[str, Any]:
        """Super Admin Control Plane project (Part C2) — physical row
        removal, distinct from `admin_cancel_subscription` above."""
        return await self._client.request(
            "DELETE",
            f"/api/v1/internal/subscriptions/{subscription_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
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

    # ------------------------------------------------------------------
    # Revenue/subscription-status summaries (Super Admin Control Plane
    # project, Part J) — LIVE tier, proxied straight through with no
    # recomputation here; payment-service's own `payments`/`subscriptions`
    # tables are the reconciliation source of truth, not admin-service.
    # ------------------------------------------------------------------
    async def get_payments_summary(
        self,
        *,
        admin_user_id: str,
        action_id: str,
        period: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if period:
            params["period"] = period
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        return await self._client.request(
            "GET",
            "/api/v1/internal/payments/summary",
            admin_user_id=admin_user_id,
            action_id=action_id,
            params=params,
        )

    async def get_subscriptions_summary(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/subscriptions/summary", admin_user_id=admin_user_id, action_id=action_id
        )

    # Sendlo V1.1.3 account deletion — Razorpay AUTO mandates, verified with
    # the provider by payment-service (502 when unconfirmed → retried).
    async def cancel_subscriptions_for_deletion(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/users/{user_id}/subscriptions/cancel-for-deletion",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )

    async def protect_renewal_for_deletion(
        self, *, admin_user_id: str, action_id: str, user_id: str, renewal_before: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/users/{user_id}/subscriptions/renewal-protection",
            admin_user_id=admin_user_id, action_id=action_id, json={"renewal_before": renewal_before},
            timeout=_PURGE_TIMEOUT_SECONDS,
        )
