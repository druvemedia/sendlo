"""notification-service's declarative base, scoped to its own Postgres schema."""

from app.core.config import get_settings
from sendlo_shared.models import build_base

Base = build_base(get_settings().postgres_schema)
