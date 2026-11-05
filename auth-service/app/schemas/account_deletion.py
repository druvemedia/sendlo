"""Schemas for Sendlo V1.1 account deletion (final audit §5.1).

Two response shapes, deliberately different:
- `DeletionRequestView` — what the creator / public page sees. No user id,
  no admin identity, no free-text notes.
- `AdminDeletionRequestView` — admin panel (internal routes only), adds
  the user id, decision metadata, overdue flags and the event log.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.services.account_deletion_service import DeletionRequestSnapshot
from app.services.deletion_copy import render_progress


class InAppDeletionRequest(BaseModel):
    password: str | None = Field(default=None, max_length=256)
    otp_code: str | None = Field(default=None, max_length=12)
    reason: str | None = Field(default=None, max_length=2000)


class PublicDeletionOtpRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=255)


class PublicDeletionVerifyRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=255)
    code: str = Field(min_length=4, max_length=12)


class PublicDeletionCreateRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)


class AdminRejectDeletionRequest(BaseModel):
    reason_code: str = Field(min_length=1, max_length=50)
    note: str | None = Field(default=None, max_length=2000)


class DeletionRequestView(BaseModel):
    id: uuid.UUID
    status: str
    channel: str
    requested_at: datetime
    cancel_until: datetime
    deadline_at: datetime
    approved_at: datetime | None
    rejected_at: datetime | None
    rejection_reason_code: str | None
    cancelled_at: datetime | None
    deletion_started_at: datetime | None
    completed_at: datetime | None
    can_cancel: bool
    # The database clock at read time — the only clock deadlines are judged
    # by, so a client can render countdowns without trusting its own clock.
    server_time: datetime
    # V1.1.4 (additive): per-category state — scheduled / pending /
    # in_progress / deleted / retained / blocked — with display labels and
    # notes from `deletion_copy`. Empty for CANCELLED/REJECTED requests.
    progress: list[dict] = []

    @classmethod
    def from_snapshot(cls, snapshot: DeletionRequestSnapshot) -> "DeletionRequestView":
        r = snapshot.request
        return cls(
            id=r.id,
            status=r.status,
            channel=r.channel,
            requested_at=r.requested_at,
            cancel_until=r.cancel_until,
            deadline_at=r.deadline_at,
            approved_at=r.approved_at,
            rejected_at=r.rejected_at,
            rejection_reason_code=r.rejection_reason_code,
            cancelled_at=r.cancelled_at,
            deletion_started_at=r.deletion_started_at,
            completed_at=r.completed_at,
            can_cancel=snapshot.can_cancel,
            server_time=snapshot.db_now,
            progress=render_progress(r),
        )


class DeletionEventView(BaseModel):
    from_status: str | None
    to_status: str
    actor_type: str
    actor_id: str | None
    reason_code: str | None
    created_at: datetime


class AdminDeletionRequestView(DeletionRequestView):
    user_id: uuid.UUID | None
    decided_by_admin_id: str | None
    decided_by_system: bool
    rejection_note: str | None
    user_reason: str | None
    is_review_overdue: bool
    is_start_overdue: bool
    events: list[DeletionEventView] | None = None

    @classmethod
    def from_snapshot(cls, snapshot: DeletionRequestSnapshot) -> "AdminDeletionRequestView":
        base = DeletionRequestView.from_snapshot(snapshot).model_dump()
        r = snapshot.request
        events = (
            [
                DeletionEventView(
                    from_status=e.from_status,
                    to_status=e.to_status,
                    actor_type=e.actor_type,
                    actor_id=e.actor_id,
                    reason_code=e.reason_code,
                    created_at=e.created_at,
                )
                for e in snapshot.events
            ]
            if snapshot.events is not None
            else None
        )
        return cls(
            **base,
            user_id=r.user_id,
            decided_by_admin_id=r.decided_by_admin_id,
            decided_by_system=r.decided_by_system,
            rejection_note=r.rejection_note,
            user_reason=r.user_reason,
            is_review_overdue=snapshot.is_review_overdue,
            is_start_overdue=snapshot.is_start_overdue,
            events=events,
        )
