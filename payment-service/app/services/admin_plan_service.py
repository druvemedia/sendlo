"""Admin-authored plan mutations — the gap the Admin Panel Phase 0 audit
found: no plan-authoring API existed at all before this (rows were only
ever seeded via `app/scripts/seed_plans.py`). Every mutation is recorded to
the existing `payment.audit_log` (`AuditLogRepository`), the same audit
trail every other subscription/payment state change in this service
already writes to — not a new, parallel audit mechanism.

AUTO-pinning caveat (Admin Panel Phase 0 audit, Section E): changing
`amount`/`currency` here does NOT retroactively reprice existing AUTO
subscribers — Razorpay has no live-reprice-in-place operation, and
`SubscriptionService.mark_renewed` charges whatever Razorpay's own webhook
says, never `Plan.amount`. It also wouldn't even affect a *new* AUTO
checkout if `provider_plan_id` were left as-is (`_get_or_create_provider_plan`
reuses the cached Razorpay-side Plan object indefinitely) — so a
`amount`/`currency` change clears `provider_plan_id` here, forcing the next
AUTO checkout to mint a fresh Razorpay Plan at the new price. MANUAL
renewals need no such trick; they already read `Plan.amount` live at
renewal time.

`action_id` (Admin Panel Phase 1.1 hardening, Phase 1): the correlation id
admin-service generates per request (`X-Admin-Action-ID`) and records in
its own `admin.admin_audit_log`. Stored here too, alongside this entry's
`admin_user_id`, purely as a correlation key — this table remains the
authoritative domain-level record (before/after plan state); admin-service's
own audit entry remains the authoritative admin-action record (who
initiated it, whether the call succeeded). Neither reads the other; the
shared `action_id` just lets a human correlate them if ever needed.
"""

import uuid

from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.plan_repository import PlanRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.feature_registry import find_unknown_feature_paths
from sendlo_shared.usage import is_known_metric

_MUTABLE_FIELDS = {
    "name", "description", "trial_days", "active",
    "allow_auto_subscription", "allow_manual_payment", "customizable",
    "limits", "features", "display",
}
_REPRICE_FIELDS = {"amount", "currency"}


def _validate_limits_keys(limits: dict) -> None:
    """Usage & Limits Tracking, Phase 2: reject a `limits` key nothing
    downstream understands at the point it's saved, not silently later at
    the enforcement gate — the concrete answer to "don't let Super Admin
    type an arbitrary JSON key" from the plan review."""
    unknown = [key for key in limits if not is_known_metric(key)]
    if unknown:
        raise ValidationException(f"Unknown usage metric key(s) in limits: {sorted(unknown)}")


def _validate_features_keys(features: dict) -> None:
    """Same registry check `_validate_limits_keys` applies to `Plan.limits`,
    one level down: a `features` leaf path nothing downstream reads (e.g. a
    plan-gated feature nested under the wrong domain) is exactly as
    unenforceable as an unknown `limits` key — reject it here rather than
    letting it reach the database looking valid."""
    unknown = find_unknown_feature_paths(features)
    if unknown:
        raise ValidationException(f"Unknown feature key(s) in features: {sorted(unknown)}")


class AdminPlanService:
    def __init__(self, *, plan_repo: PlanRepository, audit_log_repo: AuditLogRepository) -> None:
        self._plan_repo = plan_repo
        self._audit_log_repo = audit_log_repo

    async def list_plans(self) -> list[Plan]:
        return await self._plan_repo.list_all()

    async def create_plan(self, *, admin_user_id: str, action_id: str | None = None, data: dict) -> Plan:
        if await self._plan_repo.get_by_slug(data["slug"]) is not None:
            raise ConflictException(f"A plan with slug '{data['slug']}' already exists")

        try:
            billing_interval = BillingInterval(data["billing_interval"])
        except ValueError as exc:
            raise ValidationException(f"Invalid billing_interval '{data['billing_interval']}'") from exc

        _validate_limits_keys(data.get("limits", {}))
        _validate_features_keys(data.get("features", {}))

        plan = Plan(
            slug=data["slug"],
            name=data["name"],
            description=data.get("description"),
            amount=data["amount"],
            currency=data.get("currency", "INR"),
            billing_interval=billing_interval,
            trial_days=data.get("trial_days", 0),
            active=data.get("active", True),
            allow_auto_subscription=data.get("allow_auto_subscription", True),
            allow_manual_payment=data.get("allow_manual_payment", True),
            customizable=data.get("customizable", False),
            limits=data.get("limits", {}),
            features=data.get("features", {}),
            display=data.get("display", {}),
        )
        await self._plan_repo.create(plan)
        await self._audit_log_repo.record(
            entity_type="plan", entity_id=plan.id, action="plan.created",
            payload={"admin_user_id": admin_user_id, "action_id": action_id, **{k: v for k, v in data.items()}},
        )
        return plan

    async def update_plan(
        self, *, admin_user_id: str, action_id: str | None = None, plan_id: uuid.UUID, changes: dict
    ) -> Plan:
        plan = await self._plan_repo.get_by_id(plan_id)
        if plan is None:
            raise NotFoundException("Plan not found")

        unknown = set(changes) - _MUTABLE_FIELDS - _REPRICE_FIELDS
        if unknown:
            raise ValidationException(f"Fields not editable via this endpoint: {sorted(unknown)}")
        if "limits" in changes:
            _validate_limits_keys(changes["limits"])
        if "features" in changes:
            _validate_features_keys(changes["features"])

        before = {field: getattr(plan, field) for field in changes}
        reprice = bool(_REPRICE_FIELDS & set(changes))

        for field, value in changes.items():
            setattr(plan, field, value)
        if reprice:
            plan.provider_plan_id = None

        await self._plan_repo.save(plan)
        await self._audit_log_repo.record(
            entity_type="plan",
            entity_id=plan.id,
            action="plan.updated",
            payload={
                "admin_user_id": admin_user_id,
                "action_id": action_id,
                "before": before,
                "after": changes,
                "provider_plan_id_cleared": reprice,
            },
        )
        return plan
