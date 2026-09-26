"""gmb_post_schedules

GMB-10F: one-time post scheduling. Purely additive:

  * new table `gmb.gmb_post_schedules` (see `GmbPostSchedule`'s module
    docstring) with three indexes and the partial-unique index
    `uq_gmb_post_schedules_active_per_post` (at most one SCHEDULED/PUBLISHING
    schedule per post);
  * new nullable `gmb.gmb_business_context.time_zone` (owner's default IANA
    timezone for the location).

Nothing existing is altered or dropped; existing rows keep NULL for the new
column and stay fully readable. Downgrade drops exactly what upgrade added.

Revision ID: d5f2a8c1e703
Revises: c6e1b8d40a35
Create Date: 2026-09-26 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd5f2a8c1e703'
down_revision: Union[str, None] = 'c6e1b8d40a35'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_post_schedules'


def upgrade() -> None:
    op.add_column('gmb_business_context', sa.Column('time_zone', sa.String(length=64), nullable=True), schema='gmb')

    op.create_table(
        _T,
        sa.Column('post_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_by_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('scheduled_for', sa.DateTime(timezone=True), nullable=False),
        sa.Column('time_zone', sa.String(length=64), nullable=False),
        sa.Column('scheduled_for_local', sa.String(length=16), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('version', sa.Integer(), server_default='1', nullable=False),
        sa.Column('cancelled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failure_reason', sa.String(length=48), nullable=True),
        sa.Column('failure_message', sa.String(length=1000), nullable=True),
        sa.Column('attempt_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('expects_image', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('image_object_key', sa.String(length=255), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['post_id'], ['gmb.gmb_post_generation_attempts.id']),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index(
        'uq_gmb_post_schedules_active_per_post',
        _T,
        ['post_id'],
        unique=True,
        schema='gmb',
        postgresql_where=sa.text("status IN ('SCHEDULED', 'PUBLISHING')"),
    )
    op.create_index('ix_gmb_post_schedules_status_scheduled_for', _T, ['status', 'scheduled_for'], schema='gmb')
    op.create_index('ix_gmb_post_schedules_location_status', _T, ['gmb_location_id', 'status'], schema='gmb')
    op.create_index('ix_gmb_post_schedules_post_created', _T, ['post_id', 'created_at'], schema='gmb')


def downgrade() -> None:
    op.drop_index('ix_gmb_post_schedules_post_created', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_post_schedules_location_status', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_post_schedules_status_scheduled_for', table_name=_T, schema='gmb')
    op.drop_index('uq_gmb_post_schedules_active_per_post', table_name=_T, schema='gmb')
    op.drop_table(_T, schema='gmb')
    op.drop_column('gmb_business_context', 'time_zone', schema='gmb')
