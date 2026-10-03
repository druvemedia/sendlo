"""GMB-12H-2: explicit, per-location consent for the SYSTEM to approve (and so
publish, through the existing schedule) recurring-series Local Posts.

Deliberately a separate table from `gmb_reply_automation_consents` — reply and
post automation are authorized independently and revoking one never affects the
other. Same shape and rules as that table: append-only (a row is never deleted
or reused; revoking sets `revoked_at`/`revoked_by_user_id`, a later grant creates
a NEW row), and at most ONE unrevoked row per location, backstopped by the
partial unique index below.

A consent authorizes automation only while it is unrevoked AND its
`consent_text_version` is the CURRENT post consent text version
(`POST_CONSENT_TEXT_VERSION`): changing the consent wording therefore stops
automation until the owner acknowledges the new text. Only
`PostAutomationService` writes to this table.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbPostAutomationConsent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_post_automation_consents"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False, index=True
    )
    # auth-service's user id — no cross-schema FK (same as the reply consent).
    granted_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    consent_text_version: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_gmb_post_automation_consents_active_per_location",
            "gmb_location_id",
            unique=True,
            postgresql_where=revoked_at.is_(None),
        ),
    )

    def is_active(self, *, current_version: str) -> bool:
        return self.revoked_at is None and self.consent_text_version == current_version
