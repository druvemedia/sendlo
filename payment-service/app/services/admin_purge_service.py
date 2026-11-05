"""One step of admin-service's cross-service user hard-delete saga
(Super Admin Control Plane project — see
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part C1/H5).

Retention policy for this service, per the approved plan:
  - `subscription_entitlement_overrides` — hard-deleted. Pure admin
    metadata, not a financial record.
  - `payments` — NEVER deleted. A captured/refunded payment is a
    financial record that must survive the owning user's deletion,
    exactly like every other retained-financial-data decision in this
    project.
  - `subscriptions` — hard-deleted ONLY if the subscription has zero
    `Payment` rows referencing it (an abandoned/never-paid subscription,
    e.g. a PENDING row nobody ever completed checkout on). Any
    subscription with real payment history is retained instead — deleting
    it would either violate the FK `payments.subscription_id` holds
    against it (no `ondelete` clause, RESTRICT by default) or, if forced,
    orphan a financial record's own billing context. This mirrors the
    exact same RESTRICT-if-referenced-by-payments rule the standalone
    subscription hard-delete feature (Part C2) uses.

Idempotent — repeating this for a user with nothing left to purge is a
safe no-op, required for saga step retry.
"""

import uuid

from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.subscription_repository import SubscriptionRepository


class AdminPurgeService:
    def __init__(
        self, *, subscription_repo: SubscriptionRepository, entitlement_override_repo: EntitlementOverrideRepository
    ) -> None:
        self._subscriptions = subscription_repo
        self._entitlement_overrides = entitlement_override_repo

    async def purge_user(self, user_id: uuid.UUID) -> dict[str, int]:
        override_deleted = await self._entitlement_overrides.delete(user_id)

        subscription_ids = await self._subscriptions.list_ids_for_user(user_id)
        referenced = await self._subscriptions.list_ids_referenced_by_payments(subscription_ids)
        deletable_ids = [sid for sid in subscription_ids if sid not in referenced]
        subscriptions_deleted = await self._subscriptions.delete_by_ids(deletable_ids)

        return {
            "entitlement_override_deleted": 1 if override_deleted else 0,
            "subscriptions_found": len(subscription_ids),
            "subscriptions_deleted": subscriptions_deleted,
            "subscriptions_retained_payment_history": len(referenced),
            # Sendlo V1.1.3 (additive): the legal-retention record for what
            # this step deliberately keeps. The retention PERIOD is an open
            # legal decision (final audit §7 item 1 / D1) — recorded as such,
            # never invented.
            "retained": {
                "payments": {
                    "reason": "financial/accounting record (tax and dispute obligations)",
                    "period": "pending legal decision (D1)",
                },
                "subscriptions_with_payment_history": {
                    "count": len(referenced),
                    "reason": "billing context of retained payments (FK payments.subscription_id)",
                    "period": "pending legal decision (D1)",
                },
                "invoices": {
                    "reason": "financial/accounting record",
                    "period": "pending legal decision (D1)",
                },
            },
        }
