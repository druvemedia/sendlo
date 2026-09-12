"""The `review.campaigns` table: a named review-collection surface under a
location, addressed publicly by an opaque token.

The customer URL is `${public_base_url}/r/{public_token}` — the token is a
`secrets.token_urlsafe` value, never a database id, so campaign ids are not
guessable or enumerable from the public surface.
"""

import uuid

from sqlalchemy import Boolean, Enum, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import CampaignType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Campaign(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One public review-collection campaign under a `Location`."""

    __tablename__ = "campaigns"

    location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("locations.id", ondelete="CASCADE"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    campaign_type: Mapped[CampaignType] = mapped_column(
        Enum(
            CampaignType,
            name="campaign_type_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=CampaignType.OTHER,
        server_default=CampaignType.OTHER.value,
    )

    # Opaque, URL-safe, unique. The only identifier the public surface ever
    # sees for a campaign.
    public_token: Mapped[str] = mapped_column(String(64), nullable=False)

    # Overrides `Location.google_review_url` when set. Effective URL =
    # campaign override or the location default (see `CampaignService`).
    google_review_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    # Free-form campaign config (e.g. QR styling hints, copy overrides).
    # GAP-7 investigation (docs/BACKEND_REVIEW_COLLECTOR_GAP6_GAP7_CHECKPOINT.md):
    # confirmed genuinely opaque — no key here is read/interpreted anywhere
    # in the backend (QR rendering takes only the URL; nothing else
    # consults this column). A validated shape is deliberately NOT
    # introduced without a product decision on what belongs in it; the only
    # guard is a serialized-size cap (`CampaignService._check_settings_size`).
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint("public_token", name="uq_review_campaigns_public_token"),
        Index("ix_review_campaigns_location_id", "location_id"),
    )
