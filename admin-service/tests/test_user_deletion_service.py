"""Unit tests for `UserDeletionService`'s saga state machine — Gate 9 adds
notification-service as this saga's 3rd step (after automation-service/
instagram-service, before payment-service/auth-service). Peer-service
clients are faked (hand-rolled stubs, not mocks) — same "exercise the
service layer that wraps the client, not the client itself" convention as
`test_audience_resolver_service.py`. This file proves the orchestration
logic itself (ordering, partial failure, retry, idempotent retry,
audit records) independent of any one peer service's real availability.
Real cross-service live verification against all 5 running services is
documented in the plan doc's Gate 9 status block, not repeated here.
"""

import uuid

import pytest

from app.models.deletion_operation import (
    OPERATION_COMPLETED,
    OPERATION_PARTIALLY_FAILED,
    STEP_COMPLETED,
    STEP_FAILED,
)
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.deletion_operation_repository import DeletionOperationRepository
from app.services.user_deletion_service import _SERVICE_ORDER, UserDeletionService
from sendlo_shared.exceptions import ExternalServiceException, ValidationException
from tests._helpers import create_real_admin

pytestmark = pytest.mark.asyncio


class _FakeClient:
    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail
        self.calls: list[str] = []

    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict:
        self.calls.append(user_id)
        if self._fail:
            raise ExternalServiceException("simulated downstream failure")
        return {"data": {"purged": True}}


def _service(
    db_session, *, auth=None, payment=None, automation=None, instagram=None, notification=None, whatsapp=None
) -> UserDeletionService:
    return UserDeletionService(
        operation_repo=DeletionOperationRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        auth_client=auth or _FakeClient(),
        payment_client=payment or _FakeClient(),
        automation_client=automation or _FakeClient(),
        instagram_client=instagram or _FakeClient(),
        notification_client=notification or _FakeClient(),
        whatsapp_client=whatsapp or _FakeClient(),
    )


async def test_service_order_includes_whatsapp_service_between_payment_and_auth():
    """WhatsApp Core Feature Phase 1C — whatsapp-service inserted
    immediately before auth-service; every pre-existing entry (Gate 9's
    notification-service included) keeps its exact relative order."""
    assert _SERVICE_ORDER == [
        "automation-service", "instagram-service", "notification-service", "payment-service",
        "whatsapp-service", "auth-service",
    ]


async def test_start_requires_a_non_empty_reason(db_session):
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="   ")


async def test_start_runs_every_step_and_completes_when_all_succeed(db_session):
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    target_user_id = uuid.uuid4()
    service = _service(db_session)

    operation = await service.start(user_id=target_user_id, admin_id=admin.id, reason="test cleanup")

    assert operation.status == OPERATION_COMPLETED
    _, steps = await service.get_operation(operation.id)
    # Asserted as a set, not positional order: `list_steps` orders by
    # `created_at` alone, and Postgres's `now()` is transaction-start-time,
    # not statement-time — under this test fixture's savepoint-based
    # isolation (all steps created within one outer transaction), every
    # step can get an IDENTICAL timestamp, making DB tie-break order
    # implementation-defined. Real production steps are separated by real
    # network I/O to 5 different services, so this never ties in practice —
    # but the system never actually promised a positional ordering
    # guarantee, so the test shouldn't encode one either. What matters is
    # that every step in `_SERVICE_ORDER` ran exactly once and completed.
    assert {s.service for s in steps} == set(_SERVICE_ORDER)
    assert len(steps) == len(_SERVICE_ORDER)
    assert all(s.status == STEP_COMPLETED for s in steps)


async def test_notification_service_step_failure_does_not_abort_remaining_steps(db_session):
    """A failure in one step must not falsely report overall success, and
    must not prevent the remaining steps (payment-service, auth-service)
    from still being attempted."""
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    failing_notification = _FakeClient(fail=True)
    payment = _FakeClient()
    auth = _FakeClient()
    service = _service(db_session, notification=failing_notification, payment=payment, auth=auth)

    operation = await service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="simulated failure test")

    assert operation.status == OPERATION_PARTIALLY_FAILED
    _, steps = await service.get_operation(operation.id)
    by_service = {s.service: s for s in steps}
    assert by_service["notification-service"].status == STEP_FAILED
    assert "simulated downstream failure" in by_service["notification-service"].error
    # Steps after the failed one still ran — a failure must not abort the saga.
    assert by_service["payment-service"].status == STEP_COMPLETED
    assert by_service["auth-service"].status == STEP_COMPLETED
    assert len(payment.calls) == 1
    assert len(auth.calls) == 1


async def test_retry_step_after_the_downstream_recovers_completes_the_operation(db_session):
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    failing_notification = _FakeClient(fail=True)
    service = _service(db_session, notification=failing_notification)
    operation = await service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="will retry")
    assert operation.status == OPERATION_PARTIALLY_FAILED

    recovered_notification = _FakeClient()
    retry_service = _service(db_session, notification=recovered_notification)
    step = await retry_service.retry_step(operation_id=operation.id, service="notification-service", admin_id=admin.id)

    assert step.status == STEP_COMPLETED
    assert len(recovered_notification.calls) == 1
    operation_after, _ = await retry_service.get_operation(operation.id)
    assert operation_after.status == OPERATION_COMPLETED
    # Live-verification finding: a step that failed once, then succeeded on
    # retry, must not still show the earlier attempt's error message.
    assert step.error is None


async def test_retry_step_on_an_already_completed_step_is_idempotent_and_does_not_recall_the_client(db_session):
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    notification = _FakeClient()
    service = _service(db_session, notification=notification)
    operation = await service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="idempotent retry test")
    assert len(notification.calls) == 1

    step = await service.retry_step(operation_id=operation.id, service="notification-service", admin_id=admin.id)

    assert step.status == STEP_COMPLETED
    assert len(notification.calls) == 1  # not called a second time


async def test_audit_records_capture_start_step_outcomes_and_completion(db_session):
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    target_user_id = uuid.uuid4()
    service = _service(db_session)

    operation = await service.start(user_id=target_user_id, admin_id=admin.id, reason="audit trail test")

    entries, _ = await AuditLogRepository(db_session).list_page(offset=0, limit=200)
    own = [e for e in entries if e.admin_user_id == admin.id and e.target_id == str(target_user_id)]
    actions = {e.action for e in own}
    assert "user.hard_delete_started" in actions
    assert "user.hard_delete_step_completed" in actions
    assert "user.hard_delete_completed" in actions
    completed_payloads = [e.payload for e in own if e.action == "user.hard_delete_completed"]
    assert completed_payloads[0]["status"] == operation.status
    # No secret/credential material in any audit payload for this saga.
    serialized = str(own)
    for forbidden in ("credential", "device_token", "private_key", "password"):
        assert forbidden not in serialized
