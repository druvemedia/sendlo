"""The `admin.admin_roles` table: named RBAC roles (SUPER_ADMIN, ADMIN,
SUPPORT, ANALYST, FINANCE, OPERATIONS — seeded by the init migration, see
`alembic/versions/`). `SUPER_ADMIN` is also special-cased in
`app/services/rbac_service.py`: it implicitly has every permission rather
than relying solely on `role_permissions` rows, so a bug in that seed data
can never lock every admin out.
"""

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class AdminRole(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "admin_roles"

    name: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
