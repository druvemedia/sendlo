"""The `gmb.gmb_post_schedules` table (GMB-10F): ONE-TIME scheduled publication
of an APPROVED Google Business Profile Local Post.

A schedule is a user INTENTION; a `GmbPostGenerationAttempt` is a generated
content ARTIFACT. They are deliberately separate entities: a schedule has its
own lifecycle (it can be cancelled, superseded, missed or fail and be created
again for the same post), its own timezone, its own claim and outcome, none of
which belong on the post row (whose `workflow_status` already carries the
publish-outcome semantics `PUBLISH_FAILED` / `PUBLISH_UNKNOWN`).

SENDLO owns the schedule. Nothing is sent to Google before the due time and
`LocalPost.scheduledTime` is never used: Google's scheduling window, edit and
cancel behaviour is undocumented, a `SCHEDULED` create response would be
mis-recorded as `PUBLISHED`, and a Google-held post's resource id would expire
(Business Profile Content retention) before it could be cancelled. At the due
time the worker claims the row atomically and delegates to the existing
`GmbPostPublishingService.publish()` (10E media publication included).

`scheduled_for` (UTC `timestamptz`) is the ONLY authoritative execution time.
`time_zone` (IANA name) and `scheduled_for_local` ("YYYY-MM-DDTHH:MM") are an
owner-intent / display snapshot copied at schedule time, so a later change of
the location's default timezone never moves an existing schedule. The local
string is never used for execution.

`status`/`version`: every state change is a conditional UPDATE
(`WHERE status = ... [AND version = ...]`) that bumps `version`, so exactly one
of any set of racing writers (worker claim, cancel, reschedule, edit,
publish-now) wins. `claim_token` (set by the winning claim, never returned by
any API) additionally protects every later scheduler-side mutation of a
`PUBLISHING` row.

`expects_image` / `image_object_key` snapshot what the owner approved: if the
post had a SUCCEEDED thumbnail when scheduled, publication must include exactly
that image or the schedule fails (`IMAGE_UNAVAILABLE`) — it never silently
publishes text-only and never regenerates.

`failure_reason` is a short machine code for every non-success terminal state
(including CANCELLED reasons `OWNER_CANCELLED` / `SUPERSEDED` / `POST_EDITED`);
`failure_message` is a sanitized human sentence. Neither ever carries a raw
provider response, token or storage detail.

At most one ACTIVE (SCHEDULED/PUBLISHING) schedule per post —
`uq_gmb_post_schedules_active_per_post`, a partial unique index, is the
database-level backstop (same convention as
`uq_gmb_reply_automation_consents_active_per_location`).
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbPostSchedule(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One one-time schedule for one post attempt."""

    __tablename__ = "gmb_post_schedules"

    post_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_post_generation_attempts.id"),
        nullable=False,
    )
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False
    )
    # auth-service user id — no cross-schema FK (same convention as `GmbAccount.user_id`).
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)

    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    scheduled_for_local: Mapped[str] = mapped_column(String(16), nullable=False)

    # Plain string — see `GmbPostScheduleStatus`.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    failure_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    failure_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    expects_image: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    image_object_key: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        Index(
            "uq_gmb_post_schedules_active_per_post",
            "post_id",
            unique=True,
            postgresql_where=text("status IN ('SCHEDULED', 'PUBLISHING')"),
        ),
        Index("ix_gmb_post_schedules_status_scheduled_for", "status", "scheduled_for"),
        Index("ix_gmb_post_schedules_location_status", "gmb_location_id", "status"),
        Index("ix_gmb_post_schedules_post_created", "post_id", "created_at"),
    )
