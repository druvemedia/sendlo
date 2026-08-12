"""init

Revision ID: a1f4c8e2b6d3
Revises:
Create Date: 2026-08-12 00:00:00.000000

Usage & Limits Tracking, Phase 4 (scaffold): `usage.usage_periods` and
`usage.usage_ledger` — see those models' own docstrings for what each
owns. Purely additive against the rest of the platform; no existing
service's schema is touched.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a1f4c8e2b6d3'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Portable if run against a bare Postgres that never ran
    # infra/postgres/init-schemas.sql.
    op.execute("CREATE SCHEMA IF NOT EXISTS usage")

    op.create_table(
        'usage_periods',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('subscription_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('period_start', sa.DateTime(timezone=True), nullable=False),
        sa.Column('period_end', sa.DateTime(timezone=True), nullable=False),
        sa.Column('is_current', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        schema='usage',
    )
    op.create_index('ix_usage_periods_user_id', 'usage_periods', ['user_id'], schema='usage')
    op.create_index(
        'ix_usage_periods_user_period_start', 'usage_periods', ['user_id', 'period_start'], schema='usage'
    )
    op.create_index(
        'ux_usage_periods_user_current', 'usage_periods', ['user_id'], unique=True,
        postgresql_where=sa.text('is_current = true'), schema='usage',
    )

    op.create_table(
        'usage_ledger',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('event_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('usage_period_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('metric', sa.String(length=64), nullable=False),
        sa.Column('channel', sa.String(length=50), server_default='', nullable=False),
        sa.Column('channel_account_id', sa.String(length=255), server_default='', nullable=False),
        sa.Column('quantity', sa.Integer(), server_default='1', nullable=False),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('source_event_name', sa.String(length=120), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('event_id', 'metric', name='uq_usage_ledger_event_id_metric'),
        sa.ForeignKeyConstraint(
            ['usage_period_id'], ['usage.usage_periods.id'], name='fk_usage_ledger_usage_period_id'
        ),
        schema='usage',
    )
    op.create_index('ix_usage_ledger_user_id', 'usage_ledger', ['user_id'], schema='usage')
    op.create_index('ix_usage_ledger_user_period', 'usage_ledger', ['user_id', 'usage_period_id'], schema='usage')
    op.create_index('ix_usage_ledger_occurred_at', 'usage_ledger', ['occurred_at'], schema='usage')


def downgrade() -> None:
    op.drop_table('usage_ledger', schema='usage')
    op.drop_table('usage_periods', schema='usage')
