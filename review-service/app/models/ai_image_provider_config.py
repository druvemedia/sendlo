"""GMB-10D.3: `review.ai_image_provider_configs` — the global, admin-managed
IMAGE-generation provider chain.

A deliberately SEPARATE table from `ai_provider_configs` (the text chain):
that table is one-row-per-provider with a globally unique priority and is read
whole by Review's own text router, so an image model on the same row (or a
second row for the same provider) would be handed to a text adapter. Keeping
image configuration in its own table leaves every text reader, the text PUT
and its tests exactly as they were.

Same shape and rules as the text table: one row per provider, `priority` is the
only ordering (lowest ENABLED row is tried first), and API keys are NEVER
stored here — they are environment secrets of the service that runs generation
(GMB's `GMB_OPENAI_API_KEY` / `GMB_GEMINI_API_KEY`). `model` is validated
against the static catalog in `sendlo_ai.image_catalog` on every write, so a
stored row always names a model the image adapters can call.

Managed only via the admin-service-proxied
`/api/v1/internal/review/ai/image-providers` routes; read by GMB through the
`/effective` peer route. Review itself does not generate images — it is the
platform's central AI-configuration authority (see AI_COMMON_ARCHITECTURE_AUDIT).
"""

from sqlalchemy import Boolean, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class AIImageProviderConfig(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One image-capable provider in the global image fallback chain."""

    __tablename__ = "ai_image_provider_configs"

    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Lower = tried first. The lowest-priority ENABLED row is the default.
    priority: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("provider", name="uq_review_ai_image_provider_configs_provider"),
        UniqueConstraint("priority", name="uq_review_ai_image_provider_configs_priority"),
    )
