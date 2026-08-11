"""The `admin.admin_audit_log` table: immutable record of every admin-service
action (admin auth events, admin/role management, and every call made
against another service's admin-scoped endpoints — plan pricing changes
first, more as later phases add mutations). Written synchronously, in the
same request, never batched — same reasoning as payment-service's own
`payment.audit_log`, which this deliberately mirrors in shape rather than
being read from (admin-service does not query payment-service's audit log;
each service keeps its own).

`admin_user_id` is nullable only for the one-time bootstrap action, which
by definition happens before any `AdminUser` row exists to attribute it to.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import UUIDPrimaryKeyMixin


class AdminAuditLog(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "admin_audit_log"

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
