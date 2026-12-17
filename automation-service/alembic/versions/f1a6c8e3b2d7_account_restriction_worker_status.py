"""account_restriction_worker_status (audit AD-03: workers prove their own enforcement)

Additive only: one new table; no existing table or row touched. Code from before this revision ignores it.

Revision ID: f1a6c8e3b2d7
Revises: e2b8d4a1c3f6
Create Date: 2026-12-16 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f1a6c8e3b2d7'
down_revision: Union[str, None] = 'e2b8d4a1c3f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'account_restriction_worker_status',
        sa.Column('worker', sa.String(length=100), nullable=False),
        sa.Column('instance_id', sa.String(length=200), nullable=False),
        sa.Column('enforcement_enabled', sa.Boolean(), nullable=False),
        sa.Column('ready', sa.Boolean(), nullable=False),
        sa.Column('enforcement_version', sa.Integer(), nullable=False),
        sa.Column('service_version', sa.String(length=50), nullable=False),
        sa.Column('max_staleness_seconds', sa.Float(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('worker', 'instance_id'),
        schema='automation',
    )


def downgrade() -> None:
    op.drop_table('account_restriction_worker_status', schema='automation')
