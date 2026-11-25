"""Lifecycle / state-machine tests for Sendlo V1.1 account deletion
(docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.2, §4.8).

Run inside `db_session`'s single outer transaction, which is always rolled
back. Inside one transaction Postgres' `now()` is CONSTANT, which makes the
exact-boundary rules deterministic: we move a request's stored timestamps
relative to that fixed `now()` (always shifting all three together, so the
exact-7/14-day CHECK constraints still hold) instead of sleeping or mocking
a clock. This is the database clock the production rules use.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.enums import DeletionRequestStatus
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_user_service import AdminUserService
from sendlo_shared.exceptions import ConflictException, ValidationException

pytestmark = pytest.mark.asyncio


async def _user(db_session, **kw):
    return await UserRepository(db_session).create_verified_user(
        name="Deletion Test", email=f"del-life-{uuid.uuid4().hex[:10]}@example.com", **kw
    )


def _service(db_session) -> AccountDeletionService:
    # OTP / deletion-session stores are unused by these paths.
    return AccountDeletionService(
        request_repo=AccountDeletionRequestRepository(db_session),
        user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session),
        otp_service=None,
        deletion_sessions=None,
    )


async def _create(db_session, user):
    from app.models.enums import DeletionRequestChannel

    snapshot, created = await _service(db_session)._create(user=user, channel=DeletionRequestChannel.APP, reason=None)
    assert created
    return snapshot.request


async def _place(db_session, request_id, *, requested_offset: str) -> None:
    """Move a request in time relative to the (constant) transaction
    `now()`: `requested_offset` is an SQL interval, e.g. '-7 days'. All
    three timestamps shift together, preserving the CHECK constraints."""
    await db_session.execute(
        text(
            "UPDATE auth.account_deletion_requests SET "
            "requested_at = now() + CAST(CAST(:o AS text) AS interval), "
            "cancel_until = now() + CAST(CAST(:o AS text) AS interval) + interval '7 days', "
            "deadline_at  = now() + CAST(CAST(:o AS text) AS interval) + interval '14 days' "
            "WHERE id = :id"
        ),
        {"o": requested_offset, "id": request_id},
    )


# ---------------------------------------------------------------------------
# Creation, deadlines, duplicates
# ---------------------------------------------------------------------------
async def test_create_persists_db_clock_deadlines_exactly_7_and_14_days(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    db_now = await AccountDeletionRequestRepository(db_session).db_now()

    assert request.status == DeletionRequestStatus.PENDING
    assert request.requested_at == db_now  # DB clock, not the app clock
    assert request.cancel_until - request.requested_at == timedelta(days=7)
    assert request.deadline_at - request.requested_at == timedelta(days=14)


async def test_create_restricts_account_and_revokes_every_session(db_session):
    user = await _user(db_session)
    sessions = SessionRepository(db_session)
    from datetime import datetime, timezone

    for _ in range(2):
        await sessions.create(
            session_id=uuid.uuid4(), user_id=user.id, refresh_token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            login_method="EMAIL_PASSWORD", expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
    assert len(await sessions.list_active_for_user(user.id)) == 2
    request = await _create(db_session, user)

    assert user.deletion_requested_at == request.requested_at
    assert await sessions.list_active_for_user(user.id) == []


async def test_duplicate_request_returns_existing_open_request(db_session):
    from app.models.enums import DeletionRequestChannel

    user = await _user(db_session)
    first = await _create(db_session, user)
    snapshot, created = await _service(db_session)._create(user=user, channel=DeletionRequestChannel.WEB, reason=None)
    assert created is False
    assert snapshot.request.id == first.id


async def test_partial_unique_index_blocks_a_second_open_row(db_session):
    repo = AccountDeletionRequestRepository(db_session)
    user = await _user(db_session)
    kwargs = dict(user_id=user.id, channel="APP", user_reason=None, notify_email=None, notify_phone=None)
    assert await repo.create(**kwargs) is not None
    assert await repo.create(**kwargs) is None  # index, not app code, decided


async def test_new_request_allowed_after_previous_one_is_cancelled(db_session):
    user = await _user(db_session)
    first = await _create(db_session, user)
    await _service(db_session)._cancel(first.id)
    second = await _create(db_session, user)
    assert second.id != first.id


async def test_check_constraints_make_the_windows_database_invariants(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE auth.account_deletion_requests SET cancel_until = cancel_until + interval '1 day' WHERE id = :id"),
                {"id": request.id},
            )


# ---------------------------------------------------------------------------
# Cancellation window and deletion start — exact boundaries
# ---------------------------------------------------------------------------
async def test_cancel_one_microsecond_before_cancel_until_succeeds(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    await _place(db_session, request.id, requested_offset="-7 days 00:00:00.000001")  # cancel_until = now()+1µs
    snapshot = await _service(db_session)._cancel(request.id)
    assert snapshot.request.status == DeletionRequestStatus.CANCELLED
    assert user.deletion_requested_at is None  # restriction lifted


async def test_cancel_exactly_at_cancel_until_is_refused_with_current_status(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    await _place(db_session, request.id, requested_offset="-7 days")  # cancel_until == now()
    with pytest.raises(ConflictException) as exc:
        await _service(db_session)._cancel(request.id)
    assert exc.value.errors == [{"field": "status", "message": "PENDING"}]
    assert user.deletion_requested_at is not None  # still restricted


async def test_deletion_start_exactly_at_cancel_until_succeeds(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    service = _service(db_session)
    await service.approve(request_id=request.id, admin_id="super-admin-1")
    await _place(db_session, request.id, requested_offset="-7 days")  # cancel_until == now()
    started = await service.mark_deleting(request_id=request.id)
    assert started.status == DeletionRequestStatus.DELETING
    assert started.deletion_started_at is not None


async def test_deletion_start_one_microsecond_before_cancel_until_is_refused(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    service = _service(db_session)
    await service.approve(request_id=request.id, admin_id="super-admin-1")
    await _place(db_session, request.id, requested_offset="-7 days 00:00:00.000001")
    with pytest.raises(ConflictException):
        await service.mark_deleting(request_id=request.id)


async def test_pending_request_can_never_start_deletion(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    await _place(db_session, request.id, requested_offset="-8 days")  # past cancel_until, still PENDING
    with pytest.raises(ConflictException):
        await _service(db_session).mark_deleting(request_id=request.id)


async def test_no_cancellation_after_deletion_started(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    service = _service(db_session)
    await service.approve(request_id=request.id, admin_id="super-admin-1")
    await _place(db_session, request.id, requested_offset="-7 days")
    await service.mark_deleting(request_id=request.id)
    with pytest.raises(ConflictException) as exc:
        await service._cancel(request.id)
    assert exc.value.errors[0]["message"] == "DELETING"


# ---------------------------------------------------------------------------
# Early approval keeps the full 7-day window (owner decision D5)
# ---------------------------------------------------------------------------
async def test_approve_on_day_1_then_cancel_on_day_6(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    service = _service(db_session)

    await _place(db_session, request.id, requested_offset="-1 day")
    approved = await service.approve(request_id=request.id, admin_id="super-admin-1")
    assert approved.request.status == DeletionRequestStatus.APPROVED
    assert approved.can_cancel is True
    with pytest.raises(ConflictException):  # approval did NOT start deletion
        await service.mark_deleting(request_id=request.id)

    await _place(db_session, request.id, requested_offset="-6 days")
    cancelled = await service._cancel(request.id)
    assert cancelled.request.status == DeletionRequestStatus.CANCELLED
    assert user.deletion_requested_at is None
    events = await AccountDeletionRequestRepository(db_session).list_events(request.id)
    assert [(e.from_status, e.to_status, e.actor_type) for e in events] == [
        (None, "PENDING", "USER"),
        ("PENDING", "APPROVED", "ADMIN"),
        ("APPROVED", "CANCELLED", "USER"),
    ]


# ---------------------------------------------------------------------------
# Super Admin decisions and the 14-day deadline
# ---------------------------------------------------------------------------
async def test_approve_and_reject_refused_at_or_after_deadline(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    service = _service(db_session)
    await _place(db_session, request.id, requested_offset="-14 days")  # deadline_at == now()
    with pytest.raises(ConflictException):
        await service.approve(request_id=request.id, admin_id="super-admin-1")
    with pytest.raises(ConflictException):
        await service.reject(request_id=request.id, admin_id="super-admin-1", reason_code="LEGAL_HOLD", note=None)


async def test_reject_requires_a_predefined_reason(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    with pytest.raises(ValidationException):
        await _service(db_session).reject(
            request_id=request.id, admin_id="super-admin-1", reason_code="RETENTION_OFFER", note=None
        )


async def test_reject_lifts_restriction_and_approved_request_cannot_be_rejected(db_session):
    service = _service(db_session)

    user = await _user(db_session)
    request = await _create(db_session, user)
    rejected = await service.reject(
        request_id=request.id, admin_id="super-admin-1", reason_code="LEGAL_HOLD", note="Case 123"
    )
    assert rejected.request.status == DeletionRequestStatus.REJECTED
    assert rejected.request.rejection_reason_code == "LEGAL_HOLD"
    assert user.deletion_requested_at is None

    other = await _user(db_session)
    approved = await _create(db_session, other)
    await service.approve(request_id=approved.id, admin_id="super-admin-1")
    with pytest.raises(ConflictException) as exc:
        await service.reject(request_id=approved.id, admin_id="super-admin-1", reason_code="LEGAL_HOLD", note=None)
    assert exc.value.errors[0]["message"] == "APPROVED"


async def test_auto_approval_at_day_14_only_for_due_pending_requests(db_session):
    service = _service(db_session)
    due_user, early_user = await _user(db_session), await _user(db_session)
    due = await _create(db_session, due_user)
    early = await _create(db_session, early_user)
    await _place(db_session, due.id, requested_offset="-14 days")  # deadline_at == now()
    await _place(db_session, early.id, requested_offset="-13 days 23:59:59")

    approved = await service.auto_approve_due(limit=1000)
    approved_ids = {r.id for r in approved}
    assert due.id in approved_ids
    assert early.id not in approved_ids

    repo = AccountDeletionRequestRepository(db_session)
    refreshed = await repo.get_by_id(due.id)
    assert refreshed.status == DeletionRequestStatus.APPROVED
    assert refreshed.decided_by_system is True and refreshed.decided_by_admin_id is None
    assert (await repo.get_by_id(early.id)).status == DeletionRequestStatus.PENDING
    # An auto-approved request still respects the window rule: by the CHECK
    # constraints its cancel_until (day 7) is always before deadline (day 14),
    # so deletion may start now — and only via the explicit transition.
    assert (await service.mark_deleting(request_id=due.id)).status == DeletionRequestStatus.DELETING


# ---------------------------------------------------------------------------
# Admin bypass protection (B8, §4.8 R7) at the service that owns the state
# ---------------------------------------------------------------------------
def _admin(db_session) -> AdminUserService:
    return AdminUserService(user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session))


async def test_restore_refused_while_deletion_request_is_open(db_session):
    user = await _user(db_session)
    await _create(db_session, user)
    admin = _admin(db_session)
    await admin.soft_delete(user_id=user.id, reason="admin action")
    with pytest.raises(ConflictException):
        await admin.restore(user_id=user.id)


async def test_activate_does_not_lift_deletion_restriction(db_session):
    user = await _user(db_session)
    await _create(db_session, user)
    admin = _admin(db_session)
    await admin.set_active(user_id=user.id, is_active=False)
    await admin.set_active(user_id=user.id, is_active=True)
    assert user.is_active is True
    assert user.deletion_requested_at is not None


async def test_permanent_delete_refused_while_pending_or_approved(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    admin, service = _admin(db_session), _service(db_session)

    with pytest.raises(ConflictException):
        await admin.hard_delete(user_id=user.id)
    await service.approve(request_id=request.id, admin_id="super-admin-1")
    with pytest.raises(ConflictException):
        await admin.hard_delete(user_id=user.id)
    assert await UserRepository(db_session).get_by_id(user.id, include_deleted=True) is not None


async def test_permanent_delete_allowed_once_deleting_and_request_survives(db_session):
    user = await _user(db_session)
    request = await _create(db_session, user)
    service, repo = _service(db_session), AccountDeletionRequestRepository(db_session)
    await service.approve(request_id=request.id, admin_id="super-admin-1")
    await _place(db_session, request.id, requested_offset="-7 days")
    await service.mark_deleting(request_id=request.id)

    await _admin(db_session).hard_delete(user_id=user.id)

    assert await UserRepository(db_session).get_by_id(user.id, include_deleted=True) is None
    receipt = await repo.get_by_id(request.id)
    assert receipt is not None and receipt.user_id is None  # ON DELETE SET NULL
    assert receipt.status == DeletionRequestStatus.DELETING  # completion is V1.1.2's job


# ---------------------------------------------------------------------------
# V1.1.2 worker-facing transitions
# ---------------------------------------------------------------------------
async def test_start_due_starts_only_approved_requests_at_or_after_cancel_until(db_session):
    service, repo = _service(db_session), AccountDeletionRequestRepository(db_session)
    at_boundary = await _user(db_session)
    before = await _user(db_session)
    pending = await _user(db_session)
    r_at = await _create(db_session, at_boundary)
    r_before = await _create(db_session, before)
    r_pending = await _create(db_session, pending)
    for r in (r_at, r_before):
        await service.approve(request_id=r.id, admin_id="super-admin-1")
    await _place(db_session, r_at.id, requested_offset="-7 days")  # cancel_until == now()
    await _place(db_session, r_before.id, requested_offset="-7 days 00:00:00.000001")  # cancel_until == now()+1µs
    await _place(db_session, r_pending.id, requested_offset="-10 days")  # past window but never approved

    started = {r.id for r in await service.start_due(limit=1000)}

    assert r_at.id in started
    assert r_before.id not in started  # day 7 not yet reached: early approval never shortens the window
    assert r_pending.id not in started  # 14-day deadline gates approval, approval gates start
    assert (await repo.get_by_id(r_at.id)).status == DeletionRequestStatus.DELETING
    assert (await repo.get_by_id(r_before.id)).status == DeletionRequestStatus.APPROVED
    events = await repo.list_events(r_at.id)
    assert (events[-1].from_status, events[-1].to_status, events[-1].actor_type) == ("APPROVED", "DELETING", "SYSTEM")


async def test_complete_only_from_deleting(db_session):
    service = _service(db_session)
    user = await _user(db_session)
    request = await _create(db_session, user)
    with pytest.raises(ConflictException):  # PENDING
        await service.complete(request_id=request.id)
    await service.approve(request_id=request.id, admin_id="super-admin-1")
    with pytest.raises(ConflictException):  # APPROVED: deletion never started
        await service.complete(request_id=request.id)
    await _place(db_session, request.id, requested_offset="-7 days")
    await service.mark_deleting(request_id=request.id)
    done = await service.complete(request_id=request.id)
    assert done.status == DeletionRequestStatus.COMPLETED and done.completed_at is not None
    with pytest.raises(ConflictException):  # idempotent refusal, never a second completion event
        await service.complete(request_id=request.id)


async def test_stats_are_db_clock_counts(db_session):
    service = _service(db_session)
    before = await service.stats(start_grace_seconds=3600)
    overdue_user = await _user(db_session)
    overdue = await _create(db_session, overdue_user)
    await _place(db_session, overdue.id, requested_offset="-15 days")
    after = await service.stats(start_grace_seconds=3600)
    assert after["pending"] == before["pending"] + 1
    assert after["pending_review_overdue"] == before["pending_review_overdue"] + 1


# ---------------------------------------------------------------------------
# H1.1b (2026-11-24): the manual admin hard delete's account lock
# ---------------------------------------------------------------------------
async def _with_sessions(db_session, user, n=2):
    from datetime import datetime, timezone

    sessions = SessionRepository(db_session)
    for _ in range(n):
        await sessions.create(
            session_id=uuid.uuid4(), user_id=user.id, refresh_token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            login_method="EMAIL_PASSWORD", expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
    return sessions


async def test_lock_sets_the_self_service_restriction_with_the_db_clock_and_revokes_every_session(db_session):
    user = await _user(db_session)
    sessions = await _with_sessions(db_session, user)
    db_now = await AccountDeletionRequestRepository(db_session).db_now()

    result = await _admin(db_session).lock_for_deletion(user_id=user.id)

    assert result == {"user_found": True, "locked": True, "already_locked": False}
    assert user.deletion_requested_at == db_now  # DB clock, the same mirror a request sets
    assert await sessions.list_active_for_user(user.id) == []
    assert str(user.id) in (await AccountDeletionRequestRepository(db_session).restriction_snapshot())["user_ids"]
    # No request row is created: the worker can never pick an admin hard delete up as its own.
    assert await AccountDeletionRequestRepository(db_session).get_open_for_user(user.id) is None


async def test_lock_is_idempotent(db_session):
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.lock_for_deletion(user_id=user.id)
    first_stamp = user.deletion_requested_at
    await _with_sessions(db_session, user, n=1)  # e.g. a session created in a race before the lock committed

    again = await admin.lock_for_deletion(user_id=user.id)

    assert again == {"user_found": True, "locked": True, "already_locked": True}
    assert user.deletion_requested_at == first_stamp
    assert await SessionRepository(db_session).list_active_for_user(user.id) == []


async def test_lock_of_a_user_that_no_longer_exists_is_a_safe_no_op(db_session):
    assert await _admin(db_session).lock_for_deletion(user_id=uuid.uuid4()) == {
        "user_found": False, "locked": False, "already_locked": False,
    }


async def test_lock_of_a_soft_deleted_user_still_locks(db_session):
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.soft_delete(user_id=user.id, reason="earlier admin action")
    assert (await admin.lock_for_deletion(user_id=user.id))["locked"] is True
    assert user.deletion_requested_at is not None


async def test_lock_is_refused_while_a_self_service_request_is_open(db_session):
    user = await _user(db_session)
    await _create(db_session, user)
    with pytest.raises(ConflictException):
        await _admin(db_session).lock_for_deletion(user_id=user.id)


async def test_restore_is_refused_while_the_account_is_locked_for_deletion(db_session):
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.soft_delete(user_id=user.id, reason="admin action")
    await admin.lock_for_deletion(user_id=user.id)
    with pytest.raises(ConflictException, match="in progress"):
        await admin.restore(user_id=user.id)
    assert user.deleted_at is not None


async def test_activating_does_not_lift_the_lock(db_session):
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.lock_for_deletion(user_id=user.id)
    await admin.set_active(user_id=user.id, is_active=False)
    await admin.set_active(user_id=user.id, is_active=True)
    assert user.deletion_requested_at is not None


async def test_a_self_service_request_cannot_be_created_for_a_locked_account(db_session):
    """Otherwise the request could be cancelled, and cancelling lifts the restriction — unlocking an account whose
    admin deletion is under way."""
    from app.models.enums import DeletionRequestChannel

    user = await _user(db_session)
    await _admin(db_session).lock_for_deletion(user_id=user.id)
    with pytest.raises(ConflictException, match="already in progress"):
        await _service(db_session)._create(user=user, channel=DeletionRequestChannel.WEB, reason=None)
    assert await AccountDeletionRequestRepository(db_session).get_open_for_user(user.id) is None
    assert user.deletion_requested_at is not None


async def test_the_identity_purge_still_works_after_the_lock(db_session):
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.lock_for_deletion(user_id=user.id)
    await admin.hard_delete(user_id=user.id)
    assert await UserRepository(db_session).get_by_id(user.id, include_deleted=True) is None


# ---------------------------------------------------------------------------
# H1 / H-1 (2026-11-24): deleted-user tombstones keep a just-deleted id restricted
# ---------------------------------------------------------------------------
async def _snapshot_ids(db_session, minutes=60) -> list[str]:
    return (await AccountDeletionRequestRepository(db_session).restriction_snapshot(tombstone_minutes=minutes))["user_ids"]


async def test_identity_deletion_keeps_the_id_restricted_through_a_tombstone(db_session):
    """Locked -> restricted via the mirror; deleted -> the mirror row is gone, the tombstone keeps it restricted."""
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.lock_for_deletion(user_id=user.id)
    assert str(user.id) in await _snapshot_ids(db_session)

    await admin.hard_delete(user_id=user.id)

    assert await UserRepository(db_session).get_by_id(user.id, include_deleted=True) is None
    assert str(user.id) in await _snapshot_ids(db_session)
    row = (await db_session.execute(
        text("SELECT user_id, deleted_at FROM auth.deleted_user_tombstones WHERE user_id = :u"), {"u": user.id}
    )).one()
    assert row.deleted_at == await AccountDeletionRequestRepository(db_session).db_now()  # DB clock


async def test_without_tombstones_the_id_would_leave_the_set_at_deletion(db_session):
    """The pre-H1 behaviour, reproduced with a zero window: proves the tombstone is what keeps the id restricted."""
    user = await _user(db_session)
    admin = _admin(db_session)
    await admin.lock_for_deletion(user_id=user.id)
    await admin.hard_delete(user_id=user.id)
    assert str(user.id) not in await _snapshot_ids(db_session, minutes=0)


async def test_a_tombstone_leaves_the_set_after_its_window_and_is_pruned_later(db_session):
    old, recent = await _user(db_session), await _user(db_session)
    admin = _admin(db_session)
    await admin.hard_delete(user_id=old.id)
    await db_session.execute(
        text("UPDATE auth.deleted_user_tombstones SET deleted_at = now() - interval '2 days' WHERE user_id = :u"),
        {"u": old.id},
    )
    assert str(old.id) not in await _snapshot_ids(db_session, minutes=1440)  # outside the window

    await admin.hard_delete(user_id=recent.id)  # the next deletion prunes expired tombstones

    remaining = set((await db_session.execute(
        text("SELECT user_id FROM auth.deleted_user_tombstones WHERE user_id IN (:a, :b)"), {"a": old.id, "b": recent.id}
    )).scalars())
    assert remaining == {recent.id}


async def test_the_tombstone_window_is_never_shorter_than_the_access_token_lifetime():
    from app.core.config import Settings

    short = Settings(ACCOUNT_DELETION_TOMBSTONE_MINUTES=1, ACCESS_TOKEN_EXPIRE_MINUTES=15)
    assert short.effective_tombstone_minutes == 20
    assert Settings(ACCOUNT_DELETION_TOMBSTONE_MINUTES=1440).effective_tombstone_minutes == 1440


async def test_a_tombstone_holds_no_contact_data():
    from app.models.deleted_user_tombstone import DeletedUserTombstone

    assert set(DeletedUserTombstone.__table__.c.keys()) == {"user_id", "deleted_at"}


async def test_re_registration_after_deletion_is_a_new_unrestricted_identity(db_session):
    email = f"tomb-{uuid.uuid4().hex[:10]}@example.com"
    users = UserRepository(db_session)
    first = await users.create_verified_user(name="Before", email=email)
    admin = _admin(db_session)
    await admin.lock_for_deletion(user_id=first.id)
    await admin.hard_delete(user_id=first.id)

    second = await users.create_verified_user(name="After", email=email)

    assert second.id != first.id
    ids = await _snapshot_ids(db_session)
    assert str(first.id) in ids and str(second.id) not in ids  # matching email inherits nothing
