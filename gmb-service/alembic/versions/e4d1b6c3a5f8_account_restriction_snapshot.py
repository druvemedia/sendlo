"""account_restriction_snapshot (Sendlo V1.1 §5.7.8 enforcement fallback)

Additive only: one new single-row table; no existing table or row touched.

Revision ID: e4d1b6c3a5f8
Revises: d8b3f1a6c2e4
Create Date: 2026-11-06 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e4d1b6c3a5f8'
down_revision: Union[str, None] = 'd8b3f1a6c2e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'account_restriction_snapshot',
        sa.Column('id', sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column('user_ids', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('source_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('synced_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_table('account_restriction_snapshot', schema='gmb')
