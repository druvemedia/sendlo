"""Sendlo V1.1.4 — account-deletion notifications, user-facing wording,
progress, and the public info endpoint / page.

Real Postgres (`db_session`, rolled back; the dispatcher's own commits are
savepoints inside it), the SMTP boundary faked. Proves: one notification per
WINNING transition and none for a lost race; at-most-once per (request,
event); retry with backoff then dead-letter; a COMPLETED notice is never
sent for a request that is not COMPLETED; contact data forgotten after the
final notice; accurate wording (D6 retained + access removed, retention without invented
periods, Google content left in place, approval never shortens the window).
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models.account_deletion_request import AccountDeletionNotification
from app.models.enums import DeletionRequestChannel, DeletionRequestStatus
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services import deletion_copy
from app.services.account_deletion_service import AccountDeletionService
from app.services.deletion_notification_service import DeletionNotificationService
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, ValidationException

settings = get_settings()


class FakeEmail:
    """Fails the first `fail_times` sends *per recipient*: the dispatcher is
    global, so other due rows in the shared local DB may be claimed in the
    same pass and must not consume this test's forced failures."""

    def __init__(self, fail_times: int = 0, only: str | None = None):
        self.only = only
        self.sent: list[tuple[str, str, str]] = []
        self.fail_times = fail_times
        self.calls: dict[str, int] = {}

    async def send_notice(self, *, to: str, subject: str, body: str) -> None:
        self.calls[to] = self.calls.get(to, 0) + 1
        if (self.only is None or to == self.only) and self.calls[to] <= self.fail_times:
            raise ExternalServiceException("Failed to send email")
        self.sent.append((to, subject, body))


def _service(db) -> AccountDeletionService:
    return AccountDeletionService(
        request_repo=AccountDeletionRequestRepository(db), user_repo=UserRepository(db),
        session_repo=SessionRepository(db), otp_service=None, deletion_sessions=None,
    )


def _dispatcher(db, email, **overrides) -> DeletionNotificationService:
    s = settings.model_copy(update=overrides) if overrides else settings
    return DeletionNotificationService(
        settings=s, request_repo=AccountDeletionRequestRepository(db), email_sender=email, session=db
    )


async def _request(db, *, email=None):
    user = await UserRepository(db).create_verified_user(
        name="Notify", email=email or f"del-notify-{uuid.uuid4().hex[:10]}@example.com"
    )
    snapshot, _ = await _service(db)._create(user=user, channel=DeletionRequestChannel.APP, reason=None)
    return user, snapshot.request


async def _place(db, request_id, offset: str) -> None:
    await db.execute(
        text(
            "UPDATE auth.account_deletion_requests SET requested_at = now() + CAST(CAST(:o AS text) AS interval), "
            "cancel_until = now() + CAST(CAST(:o AS text) AS interval) + interval '7 days', "
            "deadline_at = now() + CAST(CAST(:o AS text) AS interval) + interval '14 days' WHERE id = :id"
        ),
        {"o": offset, "id": request_id},
    )


async def _events(db, request_id) -> list[str]:
    rows = await AccountDeletionRequestRepository(db).list_notifications(request_id)
    return [r.event for r in rows]


# ---------------------------------------------------------------------------
# Enqueue: winners only, once
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_each_winning_transition_enqueues_exactly_one_notification(db_session):
    service = _service(db_session)
    _, request = await _request(db_session)
    await service.approve(request_id=request.id, admin_id="sa")
    await _place(db_session, request.id, "-7 days")
    await service.mark_deleting(request_id=request.id)
    await service.complete(request_id=request.id)
    assert await _events(db_session, request.id) == ["SUBMITTED", "APPROVED", "DELETING", "COMPLETED"]

    await AccountDeletionRequestRepository(db_session).enqueue_notification(request.id, "APPROVED")  # replay
    assert (await _events(db_session, request.id)).count("APPROVED") == 1


@pytest.mark.asyncio
async def test_a_transition_that_loses_never_notifies(db_session):
    service = _service(db_session)
    _, request = await _request(db_session)
    await _place(db_session, request.id, "-15 days")  # window closed AND review deadline passed
    with pytest.raises(ConflictException):
        await service._cancel(request.id)
    await service.auto_approve_due(limit=1000)
    with pytest.raises(ConflictException):  # already APPROVED: a second approval loses
        await service.approve(request_id=request.id, admin_id="sa")
    assert await _events(db_session, request.id) == ["SUBMITTED", "APPROVED"]


@pytest.mark.asyncio
async def test_reject_and_cancel_notify(db_session):
    service = _service(db_session)
    _, rejected = await _request(db_session)
    await service.reject(request_id=rejected.id, admin_id="sa", reason_code="OPEN_PAYMENT_DISPUTE", note=None)
    _, cancelled = await _request(db_session)
    await service._cancel(cancelled.id)
    assert await _events(db_session, rejected.id) == ["SUBMITTED", "REJECTED"]
    assert await _events(db_session, cancelled.id) == ["SUBMITTED", "CANCELLED"]


# ---------------------------------------------------------------------------
# Dispatch: deliver, dedupe, retry, dead-letter, never a false completion
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dispatch_sends_once_with_deadlines_and_no_secrets(db_session):
    user, request = await _request(db_session)
    email = FakeEmail()

    first = await _dispatcher(db_session, email).dispatch_due(limit=500)
    mine = [m for m in email.sent if m[0] == user.email]
    assert first["sent"] >= 1 and len(mine) == 1
    to, subject, body = mine[0]
    assert "received" in subject.lower()
    assert deletion_copy.format_time(request.cancel_until, settings) in body
    assert deletion_copy.format_time(request.deadline_at, settings) in body
    assert "UTC" in body and "7" not in subject  # times carry an explicit timezone
    assert "Deletion starts only after your cancellation period ends" in body

    await _dispatcher(db_session, email).dispatch_due(limit=500)
    assert len([m for m in email.sent if m[0] == user.email]) == 1  # never twice


@pytest.mark.asyncio
async def test_failed_send_backs_off_by_db_clock_then_succeeds(db_session):
    user, request = await _request(db_session)
    email = FakeEmail(fail_times=1, only=user.email)
    await _dispatcher(db_session, email).dispatch_due(limit=500)
    row = (await AccountDeletionRequestRepository(db_session).list_notifications(request.id))[0]
    assert row.status == "FAILED" and row.attempts == 1 and row.last_error_code == "EXTERNAL_SERVICE_ERROR"
    future = await db_session.scalar(
        text("SELECT next_attempt_at > now() FROM auth.account_deletion_notifications WHERE id = :i"), {"i": row.id}
    )
    assert future is True

    await _dispatcher(db_session, email).dispatch_due(limit=500)  # not due yet
    assert not [m for m in email.sent if m[0] == user.email]

    await db_session.execute(
        text("UPDATE auth.account_deletion_notifications SET next_attempt_at = now() WHERE id = :i"), {"i": row.id}
    )
    await _dispatcher(db_session, email).dispatch_due(limit=500)
    assert len([m for m in email.sent if m[0] == user.email]) == 1
    await db_session.refresh(row)
    assert row.status == "SENT" and row.sent_at is not None


@pytest.mark.asyncio
async def test_max_attempts_dead_letters_and_is_counted(db_session):
    user, request = await _request(db_session)
    email = FakeEmail(fail_times=99, only=user.email)
    repo = AccountDeletionRequestRepository(db_session)
    before = (await repo.notification_stats())["notifications_dead"]
    for _ in range(2):
        await _dispatcher(db_session, email, account_deletion_notification_max_attempts=2).dispatch_due(limit=500)
        await db_session.execute(text("UPDATE auth.account_deletion_notifications SET next_attempt_at = now() "
                                      "WHERE request_id = :r AND status = 'FAILED'"), {"r": request.id})
    row = (await repo.list_notifications(request.id))[0]
    assert row.status == "DEAD"
    assert (await repo.notification_stats())["notifications_dead"] == before + 1


@pytest.mark.asyncio
async def test_completed_notice_is_never_sent_for_a_request_that_is_not_completed(db_session):
    """Defense in depth: even a stray COMPLETED row (e.g. inserted by a bug)
    is SKIPPED unless the request really is COMPLETED."""
    user, request = await _request(db_session)
    await AccountDeletionRequestRepository(db_session).enqueue_notification(request.id, "COMPLETED")
    email = FakeEmail()
    await _dispatcher(db_session, email).dispatch_due(limit=500)
    subjects = [m[1] for m in email.sent if m[0] == user.email]
    assert subjects and all("has been deleted" not in s for s in subjects)
    completed = [r for r in await AccountDeletionRequestRepository(db_session).list_notifications(request.id)
                 if r.event == "COMPLETED"]
    assert completed[0].status == "SKIPPED"


@pytest.mark.asyncio
async def test_final_notice_forgets_the_contact_copy(db_session):
    service = _service(db_session)
    _, request = await _request(db_session)
    await service._cancel(request.id)
    await _dispatcher(db_session, FakeEmail()).dispatch_due(limit=500)
    refreshed = await AccountDeletionRequestRepository(db_session).get_by_id(request.id)
    assert refreshed.notify_email is None and refreshed.notify_phone is None


# ---------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rejection_wording_names_the_permitted_reason_and_action_required(db_session):
    service = _service(db_session)
    _, request = await _request(db_session)
    snapshot = await service.reject(request_id=request.id, admin_id="sa", reason_code="REQUESTER_IDENTITY_NOT_VERIFIED",
                                    note="internal only")
    subject, body = deletion_copy.render_email("REJECTED", snapshot.request, settings)
    assert "could not verify" in body and "Action required" in body
    assert "internal only" not in body  # admin note never reaches the user


def test_times_render_in_configured_zone_with_utc_and_fall_back_safely():
    moment = datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc)
    assert deletion_copy.format_time(moment, settings.model_copy(update={"account_deletion_notice_timezone": "Asia/Kolkata"})) \
        == "Thu 12 Nov 2026, 14:30 IST (09:00 UTC)"
    assert deletion_copy.format_time(moment, settings.model_copy(update={"account_deletion_notice_timezone": "Not/AZone"})) \
        == "Thu 12 Nov 2026, 09:00 UTC"


def test_info_is_accurate_about_what_is_deleted_kept_revoked_and_published():
    custom = settings.model_copy(update={"account_deletion_retention_notice": "COUNSEL-APPROVED TEXT"})
    info = deletion_copy.info(custom)
    outcomes = {c["code"]: c["outcome"] for c in info["categories"]}
    # D6 (2026-11-06): historical review/customer/business data is KEPT; access is removed.
    assert outcomes["review_customer_data"] == "retained" and outcomes["review_collector"] == "retained"
    assert outcomes["google_business_profile"] == "retained" and outcomes["account_access"] == "access_revoked"
    assert outcomes["billing_records"] == "retained" and "blocked" not in outcomes.values()
    assert "does not erase every record" in info["summary"] and "same email or phone" in info["summary"]
    gbp = next(c for c in info["categories"] if c["code"] == "google_business_profile")
    assert "remain on Google" in gbp["note"] and "credentials are destroyed" in gbp["note"]
    assert info["cancellation_window_days"] == 7 and info["review_deadline_days"] == 14
    assert any("never shortens" in line for line in info["timeline"])
    assert info["retention_notice"] == "COUNSEL-APPROVED TEXT"  # configurable, nothing invented
    default = deletion_copy.info(settings)["retention_notice"]
    assert "being finalised" in default and "days" not in default and "year" not in default


def test_deleting_and_completed_emails_say_what_is_kept_and_never_claim_full_erasure():
    class R:
        cancel_until = deadline_at = datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc)
        rejection_reason_code = None

    subject, body = deletion_copy.render_email("DELETING", R(), settings)
    assert "complete" not in subject.lower()
    assert "What is kept" in body and "remain on your Google Business Profile" in body

    subject, body = deletion_copy.render_email("COMPLETED", R(), settings)
    assert "access has been removed" in body and "does not mean every record has been erased" in body
    assert "same email or phone" in body
    assert "and the associated data have been deleted" not in body


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_progress_only_after_deletion_started_and_validated(db_session):
    service = _service(db_session)
    _, request = await _request(db_session)
    with pytest.raises(ConflictException):  # PENDING: no progress yet
        await service.set_progress(request_id=request.id, categories=[{"code": "usage", "state": "deleted"}])
    view = deletion_copy.render_progress(request)
    states = {row["code"]: row["state"] for row in view}
    assert states["review_customer_data"] == "scheduled" and states["usage"] == "scheduled"

    await service.approve(request_id=request.id, admin_id="sa")
    await _place(db_session, request.id, "-7 days")
    await service.mark_deleting(request_id=request.id)
    with pytest.raises(ValidationException):
        await service.set_progress(request_id=request.id, categories=[{"code": "everything", "state": "deleted"}])
    await service.set_progress(request_id=request.id, categories=[
        {"code": "usage", "state": "deleted"}, {"code": "review_customer_data", "state": "retained"},
        {"code": "billing_records", "state": "retained"}, {"code": "analytics", "state": "failed"},
    ])
    refreshed = await AccountDeletionRequestRepository(db_session).get_by_id(request.id)
    states = {row["code"]: row["state"] for row in deletion_copy.render_progress(refreshed)}
    assert states["usage"] == "deleted" and states["billing_records"] == "retained"
    assert states["review_customer_data"] == "retained" and states["analytics"] == "failed"
    assert states["account"] == "pending" and states["account_access"] == "pending"  # not claimed done


# ---------------------------------------------------------------------------
# Concurrency: two dispatchers never double-send
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def committed_request():
    engine = create_async_engine(settings.database_url)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        user, request = await _request(s)
        await s.commit()
    yield engine, user, request
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM auth.account_deletion_requests WHERE id = :r"), {"r": request.id})
        await conn.execute(text("DELETE FROM auth.users WHERE id = :u"), {"u": user.id})
    await engine.dispose()


@pytest.mark.asyncio
async def test_two_concurrent_dispatchers_send_each_notice_once(committed_request):
    engine, user, request = committed_request
    email = FakeEmail()

    async def run():
        async with AsyncSession(engine, expire_on_commit=False) as s:
            await _dispatcher(s, email).dispatch_due(limit=500)

    await asyncio.gather(run(), run())
    assert len([m for m in email.sent if m[0] == user.email]) == 1


# ---------------------------------------------------------------------------
# Public info endpoint and page
# ---------------------------------------------------------------------------
def test_public_info_and_page_are_flag_gated_and_page_is_locked_down(monkeypatch):
    from app.main import app

    with TestClient(app) as client:
        assert client.get("/api/v1/auth/public/deletion-request/info").status_code == 404
        assert client.get("/api/v1/auth/public/deletion").status_code == 404
        monkeypatch.setattr(settings, "account_deletion_enabled", True)

        info = client.get("/api/v1/auth/public/deletion-request/info")
        assert info.status_code == 200 and info.json()["data"]["review_deadline_days"] == 14

        page = client.get("/api/v1/auth/public/deletion")
        assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
        csp = page.headers["content-security-policy"]
        nonce = csp.split("'nonce-")[1].split("'")[0]
        assert f'<script nonce="{nonce}">' in page.text and f'<style nonce="{nonce}">' in page.text
        assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "connect-src 'self'" in csp
        assert page.headers["cache-control"] == "no-store" and page.headers.get("referrer-policy")  # platform policy
        assert "http://" not in page.text and "https://" not in page.text  # no external resources
        assert "localStorage" not in page.text and "sessionStorage" not in page.text and "innerHTML" not in page.text
        assert 'name="viewport"' in page.text and 'aria-live="polite"' in page.text
        assert client.get("/api/v1/auth/public/deletion").headers["content-security-policy"] != csp  # fresh nonce
