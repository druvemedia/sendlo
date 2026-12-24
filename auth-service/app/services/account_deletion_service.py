"""Sendlo V1.1 account-deletion request lifecycle (V1.1.1).

Specification: docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4 (journey,
states, timing, race rules §4.8) and §5.1/§5.2 (API, data model).

Responsibilities here:
- create a request (in-app with re-verification, or public with OTP),
  restrict the account in the same transaction (mirror column + revoke
  every session), and record the transition;
- user cancellation and Super Admin approve/reject, each a single
  conditional UPDATE in the repository; a lost race → 409 with the
  current status;
- system auto-approval at the 14-day deadline and the APPROVED → DELETING
  transition (both called by the V1.1.2 worker);
- read views for the creator, the public page and the admin panel.

NOT here (later phases, deliberately absent rather than faked):
- data cleanup / saga execution (V1.1.2, V1.1.3);
- Razorpay renewal protection at submission (V1.1.3, §4.5) — the feature
  flag must stay off until it exists;
- notifications (V1.1.4) and Redis outbound-action enforcement (§5.7).
Nothing in this module reports cleanup as done.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from app.core.config import get_settings
from app.models.account_deletion_request import AccountDeletionRequest, AccountDeletionRequestEvent
from app.models.enums import (
    OPEN_DELETION_STATUSES,
    DeletionActor,
    DeletionRejectionReason,
    DeletionRequestChannel,
    DeletionRequestStatus,
)
from app.models.user import User
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.deletion_session import DeletionSessionStore
from app.services.otp_service import Channel, OtpService, mask_destination
from app.services.restriction_enforcement import AccountDeletionUnavailableException, RestrictionEnforcementCheck
from app.services.session_revocation_events import publish_session_revoked
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.exceptions import ConflictException, NotFoundException, UnauthorizedException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.validators import normalize_email, normalize_phone_any_country, sanitize_text

logger = get_logger("auth-service.account_deletion_service")

_MAX_REASON_LENGTH = 500

#: Lifecycle status reached → notification event (V1.1.4). "Submitted" and
#: "received, with the 7-day cancellation deadline" are one email.
_NOTIFY_ON = {
    DeletionRequestStatus.PENDING.value: "SUBMITTED",
    DeletionRequestStatus.APPROVED.value: "APPROVED",
    DeletionRequestStatus.REJECTED.value: "REJECTED",
    DeletionRequestStatus.CANCELLED.value: "CANCELLED",
    DeletionRequestStatus.DELETING.value: "DELETING",
    DeletionRequestStatus.COMPLETED.value: "COMPLETED",
}
_CANCELLABLE = (DeletionRequestStatus.PENDING.value, DeletionRequestStatus.APPROVED.value)


@dataclass
class DeletionRequestSnapshot:
    """A request plus the DB clock it was read at — `can_cancel` and the
    overdue flags are advisory display values computed against the
    database clock; the authoritative check is always the conditional
    UPDATE itself."""

    request: AccountDeletionRequest
    db_now: datetime
    events: list[AccountDeletionRequestEvent] | None = None

    @property
    def can_cancel(self) -> bool:
        return self.request.status in _CANCELLABLE and self.db_now < self.request.cancel_until

    @property
    def is_review_overdue(self) -> bool:
        return self.request.status == DeletionRequestStatus.PENDING.value and self.db_now >= self.request.deadline_at

    @property
    def is_start_overdue(self) -> bool:
        return self.request.status == DeletionRequestStatus.APPROVED.value and self.db_now >= self.request.cancel_until


def _clean_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    cleaned = sanitize_text(reason)
    if not cleaned:
        return None
    if len(cleaned) > _MAX_REASON_LENGTH:
        raise ValidationException(
            f"Reason must be at most {_MAX_REASON_LENGTH} characters",
            errors=[{"field": "reason", "message": "too_long"}],
        )
    return cleaned


def _deletion_channel_for(identifier: str) -> tuple[Channel, str]:
    """Public flow identifier → (OTP channel, normalized identifier)."""
    if "@" in identifier:
        return "deletion_email", normalize_email(identifier)
    # Not limited to +91: an account that already has a foreign number must
    # still be deletable. Codes are only sent to numbers on an account.
    return "deletion_phone", normalize_phone_any_country(identifier)


class AccountDeletionService:
    def __init__(
        self,
        *,
        request_repo: AccountDeletionRequestRepository,
        user_repo: UserRepository,
        session_repo: SessionRepository,
        otp_service: OtpService,
        deletion_sessions: DeletionSessionStore,
        enforcement: RestrictionEnforcementCheck | None = None,
        event_publisher: EventPublisher | None = None,
    ) -> None:
        self._events = event_publisher
        self._requests = request_repo
        self._users = user_repo
        self._sessions = session_repo
        self._otp = otp_service
        self._deletion_sessions = deletion_sessions
        self._enforcement = enforcement  # None = not wired: new requests are refused

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _snapshot(self, request: AccountDeletionRequest, *, with_events: bool = False) -> DeletionRequestSnapshot:
        events = await self._requests.list_events(request.id) if with_events else None
        return DeletionRequestSnapshot(request=request, db_now=await self._requests.db_now(), events=events)

    async def _conflict(self, request_id: uuid.UUID, attempted: str) -> ConflictException:
        """A conditional UPDATE matched zero rows: re-read and report the
        request's CURRENT status (spec: 409 with the current status)."""
        current = await self._requests.get_by_id(request_id)
        status = current.status if current else "UNKNOWN"
        logger.info(
            "account_deletion.transition_conflict",
            extra={"deletion_request_id": str(request_id), "attempted": attempted, "current_status": status},
        )
        return ConflictException(
            f"Cannot {attempted} this deletion request; its current status is {status}",
            errors=[{"field": "status", "message": status}],
        )

    async def _transitioned(self, *, request_id: uuid.UUID, to_status: str, **event_fields) -> None:
        """Every WINNING lifecycle transition passes through here, after its
        conditional UPDATE succeeded and in the same transaction: append the
        audit event and enqueue the user notification for it (V1.1.4). A
        transition that lost its race raised 409 before reaching this, so it
        can never notify; the unique (request, event) row makes a retried
        transition unable to notify twice."""
        await self._requests.add_event(request_id=request_id, to_status=to_status, **event_fields)
        event = _NOTIFY_ON.get(to_status)
        if event is not None:
            await self._requests.enqueue_notification(request_id, event)

    async def _lift_restriction(self, request: AccountDeletionRequest) -> None:
        if request.user_id is None:
            return
        user = await self._users.get_by_id(request.user_id, include_deleted=True)
        if user is not None:
            await self._users.clear_deletion_requested(user)

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def _open_request(self, user: User) -> DeletionRequestSnapshot | None:
        existing = await self._requests.get_open_for_user(user.id)
        return await self._snapshot(existing) if existing is not None else None

    async def _require_enforcement(self) -> None:
        """Audit AD-05: no new request unless every gated service enforces
        restrictions. Runs after the caller proved who they are and the check
        for an existing request, so status, cancellation and an open request
        don't depend on it, and everyone refused gets the same answer."""
        if self._enforcement is None:
            raise AccountDeletionUnavailableException()
        # Nothing is written yet: give the database connection back instead of
        # holding it while other services are asked.
        await self._users.session.commit()
        await self._enforcement.require_confirmed()

    async def _create(
        self, *, user: User, channel: DeletionRequestChannel, reason: str | None
    ) -> tuple[DeletionRequestSnapshot, bool]:
        """Returns `(snapshot, created)`. A user with an open request gets
        that request back (`created=False`) — never a second row.

        The user row is locked before anything is checked, as in the manual
        hard delete's lock (`AdminUserService.lock_for_deletion`; audit
        AD-10), and stays locked until the request and the restriction are
        committed together."""
        user = await self._users.get_locked_by_id(user.id)
        if user is None or user.deleted_at is not None:
            raise UnauthorizedException("Account no longer exists")
        existing = await self._open_request(user)
        if existing is not None:
            return existing, False
        if user.deletion_requested_at is not None:
            # H1.1b: locked by a manual admin hard delete (restriction set, no
            # request row). A request created now could later be cancelled,
            # and cancelling lifts the restriction — unlocking an account
            # whose deletion is under way.
            raise ConflictException("Account deletion is already in progress")

        request = await self._requests.create(
            user_id=user.id,
            channel=channel.value,
            user_reason=_clean_reason(reason),
            notify_email=user.email,
            notify_phone=user.phone,
        )
        if request is None:
            # Lost a concurrent-submission race to the partial unique index.
            existing = await self._requests.get_open_for_user(user.id)
            if existing is None:  # pragma: no cover — index guarantees one exists
                raise ConflictException("A deletion request could not be created; please retry")
            return await self._snapshot(existing), False

        await self._transitioned(
            request_id=request.id, from_status=None, to_status=request.status, actor_type=DeletionActor.USER.value
        )
        # Restrict immediately, in the same transaction as the request row.
        await self._users.mark_deletion_requested(user, requested_at=request.requested_at)
        await self._sessions.revoke_all_for_user(user.id)
        # M-A Phase 2: best effort, after the commit above; only while SESSION_REVOCATION_EVENTS_ENABLED is on.
        await publish_session_revoked(
            self._events, enabled=get_settings().session_revocation_events_enabled,
            user_id=user.id, reason="DELETION_REQUESTED", all_sessions=True,
        )
        logger.info(
            "account_deletion.requested",
            extra={"deletion_request_id": str(request.id), "channel": channel.value},
        )
        return await self._snapshot(request), True

    @staticmethod
    def _reverification_target(user: User) -> tuple[Channel, str]:
        if user.phone is not None and user.phone_verified_at is not None:
            return "deletion_phone", user.phone
        if user.email is None:
            raise UnauthorizedException("This account has no verified mobile number or email")
        return "deletion_email", user.email

    async def request_reverification_otp(self, *, user_id: uuid.UUID, ip_address: str | None) -> dict[str, str]:
        """In-app re-verification: a deletion-scoped code to the account's
        verified mobile number, or to its email if it has none."""
        user = await self._users.get_by_id(user_id)
        if user is None:
            raise UnauthorizedException("Account no longer exists")
        channel, identifier = self._reverification_target(user)
        await self._otp.request(channel=channel, identifier=identifier, ip_address=ip_address)
        return {
            "channel": "phone" if channel == "deletion_phone" else "email",
            "destination": mask_destination(identifier),
        }

    async def create_for_current_user(
        self,
        *,
        user_id: uuid.UUID,
        otp_code: str,
        reason: str | None,
    ) -> tuple[DeletionRequestSnapshot, bool]:
        user = await self._users.get_by_id(user_id)
        if user is None:
            raise UnauthorizedException("Account no longer exists")

        existing = await self._open_request(user)
        if existing is not None:
            return existing, False
        await self._require_enforcement()  # before the code is used up

        channel, identifier = self._reverification_target(user)
        await self._otp.verify(channel=channel, identifier=identifier, code=otp_code)
        return await self._create(user=user, channel=DeletionRequestChannel.APP, reason=reason)

    # ------------------------------------------------------------------
    # Public (OTP-verified, no JWT)
    # ------------------------------------------------------------------
    async def _user_for_identifier(self, identifier: str) -> tuple[User | None, Channel, str]:
        channel, normalized = _deletion_channel_for(identifier)
        user = (
            await self._users.get_by_email(normalized)
            if channel == "deletion_email"
            else await self._users.get_by_phone(normalized)
        )
        return user, channel, normalized

    async def public_request_otp(self, *, identifier: str, ip_address: str | None) -> None:
        """No enumeration: an unknown identifier gets a decoy (same limits and
        errors, nothing sent), as in `AuthService.login_request_otp`."""
        user, channel, normalized = await self._user_for_identifier(identifier)
        await self._otp.request(
            channel=channel, identifier=normalized, ip_address=ip_address, deliver=user is not None, background=True
        )

    async def public_verify(self, *, identifier: str, code: str) -> str:
        user, channel, normalized = await self._user_for_identifier(identifier)
        await self._otp.verify(channel=channel, identifier=normalized, code=code)
        if user is None:
            raise UnauthorizedException("Code expired or not found")
        return await self._deletion_sessions.create(user_id=user.id)

    async def public_status(self, *, token: str | None) -> DeletionRequestSnapshot | None:
        user_id = await self._deletion_sessions.resolve(token)
        request = await self._requests.get_latest_for_user(user_id)
        return await self._snapshot(request) if request is not None else None

    async def public_create(self, *, token: str | None, reason: str | None) -> tuple[DeletionRequestSnapshot, bool]:
        user_id = await self._deletion_sessions.resolve(token)
        user = await self._users.get_by_id(user_id)
        if user is None:
            raise UnauthorizedException("Deletion session expired or invalid")
        existing = await self._open_request(user)
        if existing is not None:
            return existing, False
        await self._require_enforcement()
        return await self._create(user=user, channel=DeletionRequestChannel.WEB, reason=reason)

    async def public_cancel(self, *, token: str | None) -> DeletionRequestSnapshot:
        user_id = await self._deletion_sessions.resolve(token)
        request = await self._requests.get_open_for_user(user_id)
        if request is None:
            raise NotFoundException("No open deletion request")
        return await self._cancel(request.id)

    async def _cancel(self, request_id: uuid.UUID) -> DeletionRequestSnapshot:
        before = await self._requests.get_by_id(request_id)
        from_status = before.status if before else None
        request = await self._requests.cancel(request_id)
        if request is None:
            raise await self._conflict(request_id, "cancel")
        await self._transitioned(
            request_id=request.id,
            from_status=from_status,
            to_status=request.status,
            actor_type=DeletionActor.USER.value,
        )
        await self._lift_restriction(request)
        logger.info("account_deletion.cancelled", extra={"deletion_request_id": str(request.id)})
        return await self._snapshot(request)

    # ------------------------------------------------------------------
    # Super Admin (via admin-service; SUPER_ADMIN enforced there)
    # ------------------------------------------------------------------
    async def get(self, request_id: uuid.UUID) -> DeletionRequestSnapshot:
        request = await self._requests.get_by_id(request_id)
        if request is None:
            raise NotFoundException("Deletion request not found")
        return await self._snapshot(request, with_events=True)

    async def list_page(
        self, *, page: int, page_size: int, status: str | None, user_id: uuid.UUID | None = None
    ) -> tuple[list[DeletionRequestSnapshot], int]:
        if status is not None and status not in {s.value for s in DeletionRequestStatus}:
            raise ValidationException("Unknown status filter", errors=[{"field": "status", "message": "invalid"}])
        items, total = await self._requests.list_page(
            offset=(page - 1) * page_size, limit=page_size, status=status, user_id=user_id
        )
        db_now = await self._requests.db_now()
        return [DeletionRequestSnapshot(request=item, db_now=db_now) for item in items], total

    async def get_open_for_user(self, user_id: uuid.UUID) -> DeletionRequestSnapshot | None:
        request = await self._requests.get_open_for_user(user_id)
        return await self._snapshot(request) if request is not None else None

    async def approve(self, *, request_id: uuid.UUID, admin_id: str) -> DeletionRequestSnapshot:
        request = await self._requests.approve(request_id, admin_id=admin_id)
        if request is None:
            raise await self._conflict(request_id, "approve")
        await self._transitioned(
            request_id=request.id,
            from_status=DeletionRequestStatus.PENDING.value,
            to_status=request.status,
            actor_type=DeletionActor.ADMIN.value,
            actor_id=admin_id,
        )
        logger.info("account_deletion.approved", extra={"deletion_request_id": str(request.id), "by": "admin"})
        return await self._snapshot(request, with_events=True)

    async def reject(
        self, *, request_id: uuid.UUID, admin_id: str, reason_code: str, note: str | None
    ) -> DeletionRequestSnapshot:
        if reason_code not in {r.value for r in DeletionRejectionReason}:
            raise ValidationException(
                "Rejection requires one of the predefined legal or security reasons",
                errors=[{"field": "reason_code", "message": "invalid"}],
            )
        request = await self._requests.reject(
            request_id, admin_id=admin_id, reason_code=reason_code, note=_clean_reason(note)
        )
        if request is None:
            raise await self._conflict(request_id, "reject")
        await self._transitioned(
            request_id=request.id,
            from_status=DeletionRequestStatus.PENDING.value,
            to_status=request.status,
            actor_type=DeletionActor.ADMIN.value,
            actor_id=admin_id,
            reason_code=reason_code,
        )
        await self._lift_restriction(request)
        logger.info("account_deletion.rejected", extra={"deletion_request_id": str(request.id)})
        return await self._snapshot(request, with_events=True)

    # ------------------------------------------------------------------
    # System (called by the V1.1.2 deletion worker)
    # ------------------------------------------------------------------
    async def auto_approve_due(self, *, limit: int = 100) -> list[AccountDeletionRequest]:
        approved = await self._requests.auto_approve_due(limit=limit)
        for request in approved:
            await self._transitioned(
                request_id=request.id,
                from_status=DeletionRequestStatus.PENDING.value,
                to_status=request.status,
                actor_type=DeletionActor.SYSTEM.value,
            )
            logger.info("account_deletion.approved", extra={"deletion_request_id": str(request.id), "by": "system"})
        return approved

    async def mark_deleting(self, *, request_id: uuid.UUID) -> AccountDeletionRequest:
        request = await self._requests.mark_deleting(request_id)
        if request is None:
            raise await self._conflict(request_id, "start deletion of")
        await self._transitioned(
            request_id=request.id,
            from_status=DeletionRequestStatus.APPROVED.value,
            to_status=request.status,
            actor_type=DeletionActor.SYSTEM.value,
        )
        logger.info("account_deletion.deleting", extra={"deletion_request_id": str(request.id)})
        return request

    async def start_due(self, *, limit: int = 100) -> list[AccountDeletionRequest]:
        started = await self._requests.start_due(limit=limit)
        for request in started:
            await self._transitioned(
                request_id=request.id,
                from_status=DeletionRequestStatus.APPROVED.value,
                to_status=request.status,
                actor_type=DeletionActor.SYSTEM.value,
            )
            logger.info("account_deletion.deleting", extra={"deletion_request_id": str(request.id)})
        return started

    async def complete(self, *, request_id: uuid.UUID) -> AccountDeletionRequest:
        """DELETING → COMPLETED. The caller (deletion worker) is responsible
        for only calling this once every required cleanup step succeeded;
        this transition itself refuses anything not in DELETING."""
        request = await self._requests.complete(request_id)
        if request is None:
            raise await self._conflict(request_id, "complete")
        await self._transitioned(
            request_id=request.id,
            from_status=DeletionRequestStatus.DELETING.value,
            to_status=request.status,
            actor_type=DeletionActor.SYSTEM.value,
        )
        logger.info("account_deletion.completed", extra={"deletion_request_id": str(request.id)})
        return request

    async def stats(self, *, start_grace_seconds: int) -> dict:
        return {
            **await self._requests.stats(start_grace_seconds=start_grace_seconds),
            **await self._requests.notification_stats(),
            "server_time": await self._requests.db_now(),
        }

    async def set_progress(self, *, request_id: uuid.UUID, categories: list[dict]) -> None:
        """V1.1.4: store the worker's per-category summary (codes/states are
        validated against `deletion_copy`; anything else is rejected)."""
        from app.services.deletion_copy import CATEGORY_CODES, PROGRESS_STATES

        clean = []
        for item in categories:
            code, state = item.get("code"), item.get("state")
            if code not in CATEGORY_CODES or state not in PROGRESS_STATES:
                raise ValidationException("Unknown progress category or state", errors=[{"field": "categories",
                                                                                          "message": "invalid"}])
            clean.append({"code": code, "state": state})
        if not await self._requests.set_progress(request_id, categories=clean):
            raise await self._conflict(request_id, "record progress for")

    @staticmethod
    def is_open(status: str) -> bool:
        return status in OPEN_DELETION_STATUSES
