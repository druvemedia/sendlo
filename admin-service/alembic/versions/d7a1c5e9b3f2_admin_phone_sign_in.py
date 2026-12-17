"""admin phone sign-in (OTP-only authentication)

Additive only: two nullable columns and a unique index. `password_hash` and
`password_reset_required` are no longer used but deliberately stay; dropping
them needs its own reviewed migration
(docs/auth/OTP_ONLY_AUTH_MIGRATION.md §4).

Revision ID: d7a1c5e9b3f2
Revises: c9e2f4a7d815
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d7a1c5e9b3f2"
down_revision: Union[str, None] = "c9e2f4a7d815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("admin_users", sa.Column("phone", sa.String(20), nullable=True), schema="admin")
    op.add_column(
        "admin_users", sa.Column("phone_verified_at", sa.DateTime(timezone=True), nullable=True), schema="admin"
    )
    op.create_index("ix_admin_admin_users_phone", "admin_users", ["phone"], unique=True, schema="admin")


def downgrade() -> None:
    op.drop_index("ix_admin_admin_users_phone", table_name="admin_users", schema="admin")
    op.drop_column("admin_users", "phone_verified_at", schema="admin")
    op.drop_column("admin_users", "phone", schema="admin")
