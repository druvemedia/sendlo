"""GMB-12H-1: append-only audit trail of owner actions against an
already-created Google Local Post — "update on Google" (`PATCH`) and
"unpublish from Google" (`DELETE`).

Each action writes a `REQUESTED` row (committed BEFORE Google is called)
and then one `SUCCEEDED` or `FAILED` row once the outcome is known. Rows are
never updated or deleted, with one exception: `google_post_resource_id` is
Business Profile API Content (same "no identifier exemption" policy as
`GmbPostGenerationAttempt.google_post_resource_id`), so it carries the
post's own content expiry and the post-retention worker clears it when that
passes. The rest of the row (who / which post / what / outcome / when) is
Sendlo-owned and kept.

`safe_error` holds a short, classified message only — never a token, URL
query string, signed URL or raw Google response body.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbPostGoogleActionRecord(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_post_google_actions"

    # auth-service's user id — no cross-schema FK (same convention as
    # `GmbReplyAutomationConsent.granted_by_user_id`).
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    post_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_post_generation_attempts.id"),
        nullable=False,
        index=True,
    )
    google_post_resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    google_resource_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # `GmbPostGoogleAction` / `GmbPostGoogleActionOutcome` values (plain strings).
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    # A stable machine-readable reason for FAILED (e.g. GOOGLE_REJECTED) or
    # a note for SUCCEEDED (e.g. GOOGLE_ALREADY_DELETED); NULL otherwise.
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    safe_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
