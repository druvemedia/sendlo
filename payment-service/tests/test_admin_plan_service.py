"""Tests for `AdminPlanService` — the plan-authoring surface added for the
Admin Panel (previously: no plan-authoring API existed at all, only the
`seed_plans.py` script). Covers the two things that matter most: the
AUTO-subscriber repricing caveat (clearing `provider_plan_id` on an
amount/currency change) and that mutations are recorded to the existing
`payment.audit_log`.
"""

import uuid

import pytest

from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.feature_repository import FeatureRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.admin_plan_service import AdminPlanService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException


def _service(db_session) -> AdminPlanService:
    return AdminPlanService(
        plan_repo=PlanRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        feature_repo=FeatureRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
    )


@pytest.mark.asyncio
async def test_create_plan_rejects_duplicate_slug(db_session):
    service = _service(db_session)
    slug = f"dup-{uuid.uuid4().hex[:8]}"
    await service.create_plan(
        admin_user_id="admin-1",
        data={"slug": slug, "name": "First", "amount": 100, "billing_interval": "MONTHLY"},
    )

    with pytest.raises(ConflictException):
        await service.create_plan(
            admin_user_id="admin-1",
            data={"slug": slug, "name": "Second", "amount": 200, "billing_interval": "MONTHLY"},
        )


@pytest.mark.asyncio
async def test_create_plan_rejects_invalid_billing_interval(db_session):
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.create_plan(
            admin_user_id="admin-1",
            data={"slug": f"bad-{uuid.uuid4().hex[:8]}", "name": "Bad", "amount": 100, "billing_interval": "WEEKLY"},
        )


@pytest.mark.asyncio
async def test_create_plan_writes_audit_log(db_session):
    service = _service(db_session)
    plan = await service.create_plan(
        admin_user_id="admin-7",
        data={"slug": f"audit-{uuid.uuid4().hex[:8]}", "name": "Audited", "amount": 500, "billing_interval": "YEARLY"},
    )

    entries = await AuditLogRepository(db_session).list_for_entity(entity_type="plan", entity_id=plan.id)
    assert any(e.action == "plan.created" and e.payload["admin_user_id"] == "admin-7" for e in entries)


@pytest.mark.asyncio
async def test_update_plan_rejects_unknown_field(db_session):
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(
            slug=f"upd-{uuid.uuid4().hex[:8]}", name="Updatable", amount=100, currency="INR",
            billing_interval=BillingInterval.MONTHLY,
        )
    )
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.update_plan(admin_user_id="admin-1", plan_id=plan.id, changes={"slug": "not-editable"})


@pytest.mark.asyncio
async def test_update_plan_raises_not_found_for_unknown_plan(db_session):
    service = _service(db_session)
    with pytest.raises(NotFoundException):
        await service.update_plan(admin_user_id="admin-1", plan_id=uuid.uuid4(), changes={"active": False})


@pytest.mark.asyncio
async def test_update_plan_amount_clears_cached_provider_plan_id(db_session):
    """The core AUTO-repricing caveat this service exists to handle: a
    cached `provider_plan_id` from a prior checkout must be cleared on any
    amount/currency change, or the next AUTO checkout would silently keep
    charging the OLD price via the stale Razorpay-side Plan object."""
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(
            slug=f"reprice-{uuid.uuid4().hex[:8]}", name="Reprice Me", amount=100, currency="INR",
            billing_interval=BillingInterval.MONTHLY, provider_plan_id="plan_cached_old_price",
        )
    )
    service = _service(db_session)

    updated = await service.update_plan(admin_user_id="admin-1", plan_id=plan.id, changes={"amount": 200})

    assert updated.amount == 200
    assert updated.provider_plan_id is None


@pytest.mark.asyncio
async def test_create_plan_rejects_unknown_limits_key(db_session):
    """Usage & Limits Tracking, Phase 2: a `limits` key nothing downstream
    understands must be rejected at save time, not silently unenforceable
    later - see `_validate_limits_keys`."""
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.create_plan(
            admin_user_id="admin-1",
            data={
                "slug": f"badlimit-{uuid.uuid4().hex[:8]}", "name": "Bad Limit", "amount": 100,
                "billing_interval": "MONTHLY", "limits": {"abc123": 50},
            },
        )


@pytest.mark.asyncio
async def test_create_plan_accepts_known_limits_keys(db_session):
    service = _service(db_session)

    plan = await service.create_plan(
        admin_user_id="admin-1",
        data={
            "slug": f"goodlimit-{uuid.uuid4().hex[:8]}", "name": "Good Limit", "amount": 100,
            "billing_interval": "MONTHLY", "limits": {"accounts": 3, "monthly_dm": 10000},
        },
    )

    assert plan.limits == {"accounts": 3, "monthly_dm": 10000}


@pytest.mark.asyncio
async def test_update_plan_rejects_unknown_limits_key(db_session):
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(
            slug=f"updbadlimit-{uuid.uuid4().hex[:8]}", name="Updatable", amount=100, currency="INR",
            billing_interval=BillingInterval.MONTHLY,
        )
    )
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.update_plan(admin_user_id="admin-1", plan_id=plan.id, changes={"limits": {"abc123": 1}})


@pytest.mark.asyncio
async def test_create_plan_rejects_follow_gate_nested_under_instagram_instead_of_workflow(db_session):
    """The Follow Gate entitlement investigation's exact production bug:
    `follow_gate` must live at `workflow.follow_gate` (what automation-
    service's `_validate_follow_gate_availability` actually reads) - nesting
    it under `instagram` instead is a silently-inert typo, now rejected at
    save time by the feature registry the same way an unknown `limits` key
    already is."""
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.create_plan(
            admin_user_id="admin-1",
            data={
                "slug": f"badfeature-{uuid.uuid4().hex[:8]}", "name": "Bad Feature", "amount": 100,
                "billing_interval": "MONTHLY", "features": {"instagram": {"follow_gate": True}},
            },
        )


@pytest.mark.asyncio
async def test_create_plan_accepts_follow_gate_under_workflow(db_session):
    service = _service(db_session)

    plan = await service.create_plan(
        admin_user_id="admin-1",
        data={
            "slug": f"goodfeature-{uuid.uuid4().hex[:8]}", "name": "Good Feature", "amount": 100,
            "billing_interval": "MONTHLY", "features": {"workflow": {"follow_gate": True}},
        },
    )

    assert plan.features == {"workflow": {"follow_gate": True}}


@pytest.mark.asyncio
async def test_update_plan_rejects_follow_gate_nested_under_instagram_instead_of_workflow(db_session):
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(
            slug=f"updbadfeature-{uuid.uuid4().hex[:8]}", name="Updatable", amount=100, currency="INR",
            billing_interval=BillingInterval.MONTHLY,
        )
    )
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.update_plan(
            admin_user_id="admin-1", plan_id=plan.id, changes={"features": {"instagram": {"follow_gate": True}}}
        )


@pytest.mark.asyncio
async def test_update_plan_non_reprice_field_does_not_clear_provider_plan_id(db_session):
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(
            slug=f"noreprice-{uuid.uuid4().hex[:8]}", name="No Reprice", amount=100, currency="INR",
            billing_interval=BillingInterval.MONTHLY, provider_plan_id="plan_still_valid",
        )
    )
    service = _service(db_session)

    updated = await service.update_plan(admin_user_id="admin-1", plan_id=plan.id, changes={"active": False})

    assert updated.active is False
    assert updated.provider_plan_id == "plan_still_valid"


# ---------------------------------------------------------------------
# Plan lifecycle (Admin Control Plane project): duplicate, archive,
# restore, delete.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_plan_copies_configuration_but_not_provider_plan_id(db_session):
    plan_repo = PlanRepository(db_session)
    source = await plan_repo.create(
        Plan(
            slug=f"src-{uuid.uuid4().hex[:8]}", name="Source", amount=999, currency="INR",
            billing_interval=BillingInterval.MONTHLY, provider_plan_id="plan_cached",
            limits={"accounts": 5}, features={"workflow": {"follow_gate": True}},
        )
    )
    service = _service(db_session)
    new_slug = f"clone-{uuid.uuid4().hex[:8]}"

    clone = await service.duplicate_plan(
        admin_user_id="admin-1", plan_id=source.id, new_slug=new_slug, new_name="Clone"
    )

    assert clone.id != source.id
    assert clone.slug == new_slug
    assert clone.name == "Clone"
    assert clone.amount == 999
    assert clone.limits == {"accounts": 5}
    assert clone.features == {"workflow": {"follow_gate": True}}
    assert clone.provider_plan_id is None


@pytest.mark.asyncio
async def test_duplicate_plan_rejects_colliding_slug(db_session):
    plan_repo = PlanRepository(db_session)
    source = await plan_repo.create(
        Plan(slug=f"src2-{uuid.uuid4().hex[:8]}", name="Source", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    existing_slug = f"taken-{uuid.uuid4().hex[:8]}"
    await plan_repo.create(
        Plan(slug=existing_slug, name="Taken", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    service = _service(db_session)

    with pytest.raises(ConflictException):
        await service.duplicate_plan(admin_user_id="admin-1", plan_id=source.id, new_slug=existing_slug, new_name="Clone")


@pytest.mark.asyncio
async def test_archive_and_restore_plan_round_trip_and_are_idempotent(db_session):
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(slug=f"arch-{uuid.uuid4().hex[:8]}", name="Archivable", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    service = _service(db_session)
    assert plan.archived_at is None

    archived = await service.archive_plan(admin_user_id="admin-1", plan_id=plan.id)
    assert archived.archived_at is not None
    first_archived_at = archived.archived_at

    # Idempotent: archiving an already-archived plan doesn't move the timestamp.
    archived_again = await service.archive_plan(admin_user_id="admin-1", plan_id=plan.id)
    assert archived_again.archived_at == first_archived_at

    restored = await service.restore_plan(admin_user_id="admin-1", plan_id=plan.id)
    assert restored.archived_at is None

    # Idempotent: restoring an already-unarchived plan is a safe no-op.
    restored_again = await service.restore_plan(admin_user_id="admin-1", plan_id=plan.id)
    assert restored_again.archived_at is None


@pytest.mark.asyncio
async def test_delete_plan_succeeds_when_never_referenced(db_session):
    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(slug=f"del-{uuid.uuid4().hex[:8]}", name="Deletable", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    service = _service(db_session)

    await service.delete_plan(admin_user_id="admin-1", plan_id=plan.id)

    assert await plan_repo.get_by_id(plan.id) is None


@pytest.mark.asyncio
async def test_delete_plan_blocked_when_referenced_by_a_subscription(db_session):
    from app.models.subscription import Subscription
    from app.models.enums import RenewalMode, SubscriptionStatus

    plan_repo = PlanRepository(db_session)
    plan = await plan_repo.create(
        Plan(slug=f"refd-{uuid.uuid4().hex[:8]}", name="Referenced", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    subscription_repo = SubscriptionRepository(db_session)
    await subscription_repo.create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.CANCELLED, renewal_mode=RenewalMode.MANUAL
        )
    )
    service = _service(db_session)

    with pytest.raises(ConflictException):
        await service.delete_plan(admin_user_id="admin-1", plan_id=plan.id)

    # Still there — the failed delete must not have partially applied.
    assert await plan_repo.get_by_id(plan.id) is not None
