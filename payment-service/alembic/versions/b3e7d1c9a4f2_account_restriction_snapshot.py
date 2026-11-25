"""account_restriction_snapshot (H1, 2026-11-25)

Additive only: one new single-row table, the same `account_restriction_snapshot`
every account-restriction-gated service keeps. payment-service becomes a gated
service so a restricted or just-deleted account can't start a new order,
mandate or renewal. No existing table or row touched.

Revision ID: b3e7d1c9a4f2
Revises: a4c8e1f9d372
Create Date: 2026-11-25 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b3e7d1c9a4f2"
down_revision: Union[str, None] = "a4c8e1f9d372"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "account_restriction_snapshot",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("user_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="payment",
    )


def downgrade() -> None:
    op.drop_table("account_restriction_snapshot", schema="payment")
