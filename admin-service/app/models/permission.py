"""The `admin.permissions` table: fine-grained permission codes (e.g.
`plans.write`, `subscriptions.read`) checked by
`app/services/rbac_service.py` before any admin-service route performs a
sensitive read or a mutation.
"""

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Permission(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "permissions"

    code: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
