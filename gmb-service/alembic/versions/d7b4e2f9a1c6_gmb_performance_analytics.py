"""gmb performance analytics: raw daily values, monthly keywords, sync state, Google's review totals (Task 16)

Additive only: three new tables, and three nullable columns on gmb_locations (no table rewrite, no backfill). The old
code ignores all of it.

Order: run this before the new code, which reads the columns. The new worker does nothing until GMB_ANALYTICS_ENABLED
is on.

Downgrade drops the tables and columns. Nothing is lost that Google can't return again.

Revision ID: d7b4e2f9a1c6
Revises: b8d3f6a1c5e9
Create Date: 2026-12-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd7b4e2f9a1c6'
down_revision: Union[str, None] = 'b8d3f6a1c5e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TS = sa.DateTime(timezone=True)


def _location() -> sa.Column:
    return sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True),
                     sa.ForeignKey('gmb.gmb_locations.id', ondelete='CASCADE'), nullable=False)


def upgrade() -> None:
    op.create_table(
        'gmb_performance_daily',
        _location(),
        sa.Column('metric', sa.String(64), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('value', sa.BigInteger(), nullable=True),
        sa.Column('fetched_at', _TS, nullable=False),
        sa.Column('expires_at', _TS, nullable=False),
        sa.PrimaryKeyConstraint('gmb_location_id', 'metric', 'date'),
        schema='gmb',
    )
    op.create_index('ix_gmb_performance_daily_expires_at', 'gmb_performance_daily', ['expires_at'], schema='gmb')

    op.create_table(
        'gmb_performance_keywords',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        _location(),
        sa.Column('month', sa.Date(), nullable=False),
        sa.Column('keyword', sa.String(512), nullable=False),
        sa.Column('value', sa.BigInteger(), nullable=True),
        sa.Column('threshold', sa.BigInteger(), nullable=True),
        sa.Column('fetched_at', _TS, nullable=False),
        sa.Column('expires_at', _TS, nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('gmb_location_id', 'month', 'keyword',
                            name='uq_gmb_performance_keywords_location_month_term'),
        schema='gmb',
    )
    op.create_index('ix_gmb_performance_keywords_expires_at', 'gmb_performance_keywords', ['expires_at'], schema='gmb')

    op.create_table(
        'gmb_performance_sync',
        _location(),
        sa.Column('status', sa.String(32), server_default='PENDING', nullable=False),
        sa.Column('reason', sa.String(64), nullable=True),
        sa.Column('data_through', sa.Date(), nullable=True),
        sa.Column('last_attempt_at', _TS, nullable=True),
        sa.Column('last_success_at', _TS, nullable=True),
        sa.Column('keywords_synced_at', _TS, nullable=True),
        sa.Column('failures', sa.Integer(), server_default='0', nullable=False),
        sa.Column('next_run_at', _TS, nullable=True),
        sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('claimed_until', _TS, nullable=True),
        sa.Column('created_at', _TS, server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', _TS, server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('gmb_location_id'),
        schema='gmb',
    )
    op.create_index('ix_gmb_performance_sync_next_run_at', 'gmb_performance_sync', ['next_run_at'], schema='gmb')

    op.add_column('gmb_locations', sa.Column('google_review_total', sa.Integer(), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('google_review_average', sa.Float(), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('google_review_totals_at', _TS, nullable=True), schema='gmb')


def downgrade() -> None:
    op.drop_column('gmb_locations', 'google_review_totals_at', schema='gmb')
    op.drop_column('gmb_locations', 'google_review_average', schema='gmb')
    op.drop_column('gmb_locations', 'google_review_total', schema='gmb')
    op.drop_table('gmb_performance_sync', schema='gmb')
    op.drop_table('gmb_performance_keywords', schema='gmb')
    op.drop_table('gmb_performance_daily', schema='gmb')
