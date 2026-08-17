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
from app.models.plan import FREE_PLAN_SLUG, Plan
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.feature_repository import FeatureRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.feature_validation import find_unknown_feature_paths
from app.services.subscription_service import SubscriptionService
from sendlo_shared.event_bus import EventPublisher, FreePlanChangedEvent
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.usage import is_known_metric
from sendlo_shared.utils import utcnow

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


class AdminPlanService:
    def __init__(
        self,
        *,
        plan_repo: PlanRepository,
        audit_log_repo: AuditLogRepository,
        feature_repo: FeatureRepository,
        subscription_repo: SubscriptionRepository,
        entitlement_override_repo: EntitlementOverrideRepository | None = None,
        event_publisher: EventPublisher | None = None,
        subscription_service: SubscriptionService | None = None,
    ) -> None:
        self._plan_repo = plan_repo
        self._audit_log_repo = audit_log_repo
        self._features = feature_repo
        self._subscriptions = subscription_repo
        # Optional purely so any existing caller/test that builds an
        # AdminPlanService without knowing about Free Plan propagation
        # keeps working unchanged - `None` here just means "update_plan on
        # the Free plan skips propagation," same optional-dependency
        # convention `SubscriptionService`/`EntitlementOverrideService`
        # already use elsewhere in this service. See `_propagate_free_plan_change`.
        self._entitlement_overrides = entitlement_override_repo
        self._event_publisher = event_publisher
        self._subscription_service = subscription_service

    async def _validate_features_keys(self, features: dict) -> None:
        """Admin Control Plane project: validates against the DB-backed
        `payment.features` catalog instead of the previous hardcoded
        frozenset (`sendlo_shared.feature_registry.FEATURE_PATHS`) — same
        "don't let Super Admin type an arbitrary JSON key" principle,
        dynamic source. A `features` leaf path nothing downstream reads
        (e.g. a plan-gated feature nested under the wrong domain, or a
        key no `Feature` catalog row was ever created for) is exactly as
        unenforceable as an unknown `limits` key."""
        known_keys = await self._features.list_active_keys()
        unknown = find_unknown_feature_paths(features, known_keys=known_keys)
        if unknown:
            raise ValidationException(f"Unknown feature key(s) in features: {sorted(unknown)}")

    async def list_plans(self) -> list[Plan]:
        return await self._plan_repo.list_all()

    async def get_plan_by_slug(self, slug: str) -> Plan:
        """Backs the `/internal/plans/free` convenience alias
        (§6g/D2 — approved) — a thin resolution step, not a parallel
        Free-Plan-only subsystem. Any slug works generically; the caller
        (currently only the `free` alias route) decides which slug to
        resolve."""
        plan = await self._plan_repo.get_by_slug(slug)
        if plan is None:
            raise NotFoundException(f"Plan with slug '{slug}' not found")
        return plan

    async def create_plan(self, *, admin_user_id: str, action_id: str | None = None, data: dict) -> Plan:
        if data["slug"] == FREE_PLAN_SLUG:
            raise ConflictException(
                f"slug '{FREE_PLAN_SLUG}' is reserved for the canonical Free plan and cannot be used to create a new plan"
            )
        if await self._plan_repo.get_by_slug(data["slug"]) is not None:
            raise ConflictException(f"A plan with slug '{data['slug']}' already exists")

        try:
            billing_interval = BillingInterval(data["billing_interval"])
        except ValueError as exc:
            raise ValidationException(f"Invalid billing_interval '{data['billing_interval']}'") from exc

        _validate_limits_keys(data.get("limits", {}))
        await self._validate_features_keys(data.get("features", {}))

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
            await self._validate_features_keys(changes["features"])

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

        if plan.slug == FREE_PLAN_SLUG:
            await self._propagate_free_plan_change(plan)

        return plan

    async def _propagate_free_plan_change(self, plan: Plan) -> None:
        """Super Admin Control Plane project (§A8/§6e) — fires whenever the
        canonical Free plan row itself is updated. Two populations, two
        mechanisms, deliberately not conflated (see the plan doc for the
        full "enormous uncontrolled event storm" risk this avoids):

        Population A (free-tier users with no override — the overwhelming
        majority, unbounded): never touched per-user here. Publishing
        `FreePlanChangedEvent` is O(1) regardless of population size; each
        consuming service's own cache consumer writes the single shared
        `entitlement:free_plan` Redis key, and every Population-A user's
        very next request sees the new value with zero per-user work.

        Population B (free-tier users who already have an admin
        entitlement override — small, bounded, directly queryable): their
        Redis entry is a fully-merged, per-user snapshot that goes stale
        unless recomputed, so each is individually republished via the
        *existing* `SubscriptionService.republish_entitlement_for_user` —
        reuses 100% existing machinery, no new event type needed for this
        part.

        Both steps are best-effort/optional by construction (`None`
        collaborators are skipped, not errors) so that a deployment/test
        that doesn't wire propagation collaborators still gets a working
        plan edit — only the propagation step is skipped, matching the
        optional-dependency convention already used everywhere else in
        this service.
        """
        if self._event_publisher is not None:
            await self._event_publisher.publish(
                FreePlanChangedEvent(plan_id=str(plan.id), limits=dict(plan.limits), features=dict(plan.features))
            )

        if self._entitlement_overrides is not None and self._subscription_service is not None:
            user_ids = await self._entitlement_overrides.list_user_ids_without_active_subscription()
            for user_id in user_ids:
                await self._subscription_service.republish_entitlement_for_user(user_id)

    # ------------------------------------------------------------------
    # Plan lifecycle (Admin Control Plane project): duplicate, archive,
    # restore, delete. See docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md
    # §6.3 for the API contract these back.
    # ------------------------------------------------------------------
    async def duplicate_plan(
        self, *, admin_user_id: str, action_id: str | None = None, plan_id: uuid.UUID, new_slug: str, new_name: str
    ) -> Plan:
        """Clones every configuration field. Deliberately never copies
        `provider_plan_id` (the source's cached Razorpay Plan object would
        charge the WRONG price/id for the clone's own checkout — a fresh
        one is lazily created on the clone's first checkout, same as any
        newly created plan) or anything subscription-related (there is
        none to copy — a `Plan` row carries no subscriber linkage)."""
        if new_slug == FREE_PLAN_SLUG:
            raise ConflictException(
                f"slug '{FREE_PLAN_SLUG}' is reserved for the canonical Free plan and cannot be used for a duplicate"
            )
        source = await self._plan_repo.get_by_id(plan_id)
        if source is None:
            raise NotFoundException("Plan not found")
        if await self._plan_repo.get_by_slug(new_slug) is not None:
            raise ConflictException(f"A plan with slug '{new_slug}' already exists")

        clone = Plan(
            slug=new_slug,
            name=new_name,
            description=source.description,
            amount=source.amount,
            currency=source.currency,
            billing_interval=source.billing_interval,
            trial_days=source.trial_days,
            active=source.active,
            provider_plan_id=None,
            allow_auto_subscription=source.allow_auto_subscription,
            allow_manual_payment=source.allow_manual_payment,
            customizable=source.customizable,
            limits=dict(source.limits),
            features=dict(source.features),
            display=dict(source.display),
        )
        await self._plan_repo.create(clone)
        await self._audit_log_repo.record(
            entity_type="plan",
            entity_id=clone.id,
            action="plan.created",
            payload={"admin_user_id": admin_user_id, "action_id": action_id, "duplicated_from": str(plan_id)},
        )
        return clone

    async def archive_plan(self, *, admin_user_id: str, action_id: str | None = None, plan_id: uuid.UUID) -> Plan:
        """Idempotent — archiving an already-archived plan is a no-op, not
        an error, matching `AdminManagementService.set_active`'s convention
        elsewhere in this codebase. Never touches any existing `Subscription`
        row: archiving only blocks *new* assignment (checkout, admin-assign)
        at the point those flows check `archived_at`, which this project
        adds — this migration alone changes no runtime behavior."""
        plan = await self._plan_repo.get_by_id(plan_id)
        if plan is None:
            raise NotFoundException("Plan not found")
        if plan.slug == FREE_PLAN_SLUG:
            raise ConflictException("The canonical Free plan cannot be archived")
        if plan.archived_at is None:
            plan.archived_at = utcnow()
            await self._plan_repo.save(plan)
            await self._audit_log_repo.record(
                entity_type="plan",
                entity_id=plan.id,
                action="plan.updated",
                payload={"admin_user_id": admin_user_id, "action_id": action_id, "detail": "archived"},
            )
        return plan

    async def restore_plan(self, *, admin_user_id: str, action_id: str | None = None, plan_id: uuid.UUID) -> Plan:
        """Idempotent counterpart to `archive_plan`."""
        plan = await self._plan_repo.get_by_id(plan_id)
        if plan is None:
            raise NotFoundException("Plan not found")
        if plan.archived_at is not None:
            plan.archived_at = None
            await self._plan_repo.save(plan)
            await self._audit_log_repo.record(
                entity_type="plan",
                entity_id=plan.id,
                action="plan.updated",
                payload={"admin_user_id": admin_user_id, "action_id": action_id, "detail": "restored"},
            )
        return plan

    async def delete_plan(self, *, admin_user_id: str, action_id: str | None = None, plan_id: uuid.UUID) -> None:
        """Hard delete — blocked (`409`) if any subscription, at any
        status (including cancelled/expired), has ever referenced this
        plan as `plan_id` or a scheduled `pending_plan_id`. Archive is the
        safe alternative for a plan with any history; delete exists only
        for a plan that was created and never actually used."""
        plan = await self._plan_repo.get_by_id(plan_id)
        if plan is None:
            raise NotFoundException("Plan not found")
        if plan.slug == FREE_PLAN_SLUG:
            raise ConflictException("The canonical Free plan cannot be deleted")

        reference_count = await self._subscriptions.count_referencing_plan(plan_id)
        if reference_count > 0:
            raise ConflictException(
                f"Cannot delete plan '{plan.slug}': referenced by {reference_count} subscription(s). "
                "Archive it instead."
            )

        await self._audit_log_repo.record(
            entity_type="plan",
            entity_id=plan.id,
            action="plan.deleted",
            payload={"admin_user_id": admin_user_id, "action_id": action_id, "slug": plan.slug, "name": plan.name},
        )
        await self._plan_repo.delete(plan)
