"""init

Revision ID: a0e1c9f3b2d4
Revises:
Create Date: 2026-08-11 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a0e1c9f3b2d4'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Portable if run against a bare Postgres (e.g. managed RDS) that never
    # ran infra/postgres/init-schemas.sql.
    op.execute("CREATE SCHEMA IF NOT EXISTS analytics")

    op.create_table(
        'raw_events',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('event_id', sa.String(length=64), nullable=False),
        sa.Column('event_name', sa.String(length=120), nullable=False),
        sa.Column('event_version', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ingested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('actor_type', sa.String(length=20), nullable=False, server_default='SYSTEM'),
        sa.Column('actor_id', sa.String(length=255), nullable=True),
        sa.Column('workspace_id', sa.String(length=255), nullable=True),
        sa.Column('product', sa.String(length=50), nullable=False, server_default='sendlo'),
        sa.Column('product_area', sa.String(length=50), nullable=False),
        sa.Column('channel', sa.String(length=50), nullable=True),
        sa.Column('channel_account_id', sa.String(length=255), nullable=True),
        sa.Column('source', sa.String(length=50), nullable=False),
        sa.Column('entity_type', sa.String(length=50), nullable=True),
        sa.Column('entity_id', sa.String(length=255), nullable=True),
        sa.Column('properties', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.Column('event_metadata', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('event_id', name='uq_raw_events_event_id'),
        schema='analytics',
    )
    op.create_index('ix_raw_events_event_name', 'raw_events', ['event_name'], schema='analytics')
    op.create_index('ix_raw_events_workspace_id', 'raw_events', ['workspace_id'], schema='analytics')
    op.create_index('ix_raw_events_occurred_at', 'raw_events', ['occurred_at'], schema='analytics')
    op.create_index(
        'ix_raw_events_workspace_id_occurred_at', 'raw_events', ['workspace_id', 'occurred_at'], schema='analytics'
    )
    op.create_index(
        'ix_raw_events_event_name_occurred_at', 'raw_events', ['event_name', 'occurred_at'], schema='analytics'
    )
    op.create_index(
        'ix_raw_events_product_area_occurred_at', 'raw_events', ['product_area', 'occurred_at'], schema='analytics'
    )

    op.create_table(
        'daily_workspace_metrics',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('workspace_id', sa.String(length=255), nullable=False),
        sa.Column('metric_date', sa.Date(), nullable=False),
        sa.Column('metric_name', sa.String(length=100), nullable=False),
        sa.Column('channel', sa.String(length=50), nullable=False, server_default=''),
        sa.Column('channel_account_id', sa.String(length=255), nullable=False, server_default=''),
        sa.Column('value', sa.Numeric(precision=20, scale=4), nullable=False, server_default='0'),
        sa.Column('dimensions', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'workspace_id', 'metric_date', 'metric_name', 'channel', 'channel_account_id',
            name='uq_daily_workspace_metrics_identity',
        ),
        schema='analytics',
    )
    op.create_index('ix_daily_workspace_metrics_workspace_id', 'daily_workspace_metrics', ['workspace_id'], schema='analytics')
    op.create_index('ix_daily_workspace_metrics_metric_date', 'daily_workspace_metrics', ['metric_date'], schema='analytics')

    op.create_table(
        'daily_platform_metrics',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('metric_date', sa.Date(), nullable=False),
        sa.Column('metric_name', sa.String(length=100), nullable=False),
        sa.Column('channel', sa.String(length=50), nullable=False, server_default=''),
        sa.Column('value', sa.Numeric(precision=20, scale=4), nullable=False, server_default='0'),
        sa.Column('dimensions', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('metric_date', 'metric_name', 'channel', name='uq_daily_platform_metrics_identity'),
        schema='analytics',
    )
    op.create_index('ix_daily_platform_metrics_metric_date', 'daily_platform_metrics', ['metric_date'], schema='analytics')

    op.create_table(
        'daily_active_entities',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('activity_date', sa.Date(), nullable=False),
        sa.Column('workspace_id', sa.String(length=255), nullable=False),
        sa.Column('activity_type', sa.String(length=50), nullable=False),
        sa.Column('channel', sa.String(length=50), nullable=False, server_default=''),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'activity_date', 'workspace_id', 'activity_type', 'channel',
            name='uq_daily_active_entities_identity',
        ),
        schema='analytics',
    )
    op.create_index('ix_daily_active_entities_activity_date', 'daily_active_entities', ['activity_date'], schema='analytics')
    op.create_index('ix_daily_active_entities_workspace_id', 'daily_active_entities', ['workspace_id'], schema='analytics')


def downgrade() -> None:
    op.drop_table('daily_active_entities', schema='analytics')
    op.drop_table('daily_platform_metrics', schema='analytics')
    op.drop_table('daily_workspace_metrics', schema='analytics')
    op.drop_table('raw_events', schema='analytics')
