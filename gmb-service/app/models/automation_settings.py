"""The `gmb.gmb_automation_settings` table: per-location AI review-reply
automation configuration. Product default is 3-5 star AUTO / 1-2 star FLAG
— enforced by `GmbAutomationSettingsService`, not by these column defaults
alone (the min/max-rating defaults below encode it, but nothing here stops
a location from being *disabled* entirely).

--- GMB-9D: `reply_mode` ---
Additive, alongside the original `status` (kept unchanged for backward
compatibility — nothing existing reads `reply_mode`). See
`GmbReplyMode`'s own docstring for the three values and why this is a
plain string, not a native Postgres enum.

Backfill (in the GMB-9D migration): every row that existed before this
column was added is backfilled from its OWN `status` — `AUTOMATION_
DISABLED -> DISABLED`, `AUTOMATION_ENABLED -> APPROVAL_REQUIRED`. NEVER
`AUTO_4_5`: a location must never end up authorized for automatic
publishing merely because it historically had the old kill switch turned
on — explicit consent (`GmbReplyAutomationConsent`) is the only path to
`AUTO_4_5`, see `GmbReplyConsentService`.
"""

import uuid

from sqlalchemy import Enum, ForeignKey, SmallInteger, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import AutomationStatus, GmbPostAutomationMode, GmbReplyMode
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbAutomationSettings(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One location's automation configuration."""

    __tablename__ = "gmb_automation_settings"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"),
        nullable=False,
        unique=True,
    )

    status: Mapped[AutomationStatus] = mapped_column(
        Enum(
            AutomationStatus,
            name="automation_status_enum",
            # Without an explicit schema, SQLAlchemy creates native Postgres
            # enum types in `public` regardless of the table's own schema —
            # must match Base.metadata.schema (see instagram-service's
            # `account_type_enum` for the same reasoning).
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        default=AutomationStatus.AUTOMATION_ENABLED,
        server_default=AutomationStatus.AUTOMATION_ENABLED.value,
        nullable=False,
    )
    # Product default: 3-5 stars AUTO-publish, 1-2 stars flagged for owner
    # review — never all five ratings by default (see the approved
    # architecture, §E).
    auto_reply_min_rating: Mapped[int] = mapped_column(SmallInteger, default=3, server_default="3")
    auto_reply_max_rating: Mapped[int] = mapped_column(SmallInteger, default=5, server_default="5")

    # --- GMB-9D: see module docstring ---
    reply_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=GmbReplyMode.APPROVAL_REQUIRED.value,
        server_default=GmbReplyMode.APPROVAL_REQUIRED.value,
    )
    # --- GMB-12H-2: recurring-series post auto-approval (see `GmbPostAutomationMode`).
    # Independent of `reply_mode`; reply automation never reads it.
    post_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=GmbPostAutomationMode.APPROVAL_REQUIRED.value,
        server_default=GmbPostAutomationMode.APPROVAL_REQUIRED.value,
    )
