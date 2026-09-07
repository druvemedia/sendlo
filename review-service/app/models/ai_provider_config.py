"""AI-1: `review.ai_provider_configs` — the global, admin-managed provider
fallback chain.

One row per provider. `priority` is the ONLY ordering mechanism (there is
deliberately no `is_default` column): the enabled row with the lowest
`priority` is the default; the rest, in ascending `priority`, are the
fallback chain. API keys are NEVER stored here — they are environment
secrets (`REVIEW_OPENAI_API_KEY` / `REVIEW_GEMINI_API_KEY` /
`REVIEW_XAI_API_KEY`).

Managed only via the admin-service-proxied `/api/v1/internal/review/ai/providers`
routes. Read once per generation request by `ProviderRouter`.
"""

from enum import StrEnum

from sqlalchemy import Boolean, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class AIProvider(StrEnum):
    """Stable provider identifiers. Stored as a plain string (not a native
    PG enum) so adding/retiring a provider needs no enum migration — the
    admin API validates against this set."""

    OPENAI = "OPENAI"
    GEMINI = "GEMINI"
    XAI = "XAI"


class AIProviderConfig(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One provider in the global fallback chain."""

    __tablename__ = "ai_provider_configs"

    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Lower = tried first. The lowest-priority ENABLED row is the default.
    priority: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("provider", name="uq_review_ai_provider_configs_provider"),
        UniqueConstraint("priority", name="uq_review_ai_provider_configs_priority"),
    )
