"""gmb_post_series

GMB-10G: recurring post scheduling. Purely additive:

  * `gmb.gmb_post_series` — the recurrence definition + content template;
  * `gmb.gmb_post_series_occurrences` — one row per slot, identity
    (series_id, occurrence_date) enforced by a unique index;
  * `gmb.gmb_post_generation_attempts.series_occurrence_id` — nullable link from
    a draft to its occurrence (FK ON DELETE SET NULL) with a partial unique index
    allowing at most one SUCCEEDED draft per occurrence.

`gmb_post_schedules` is not touched. Existing posts keep NULL for the new column
and remain fully readable. Downgrade drops exactly what upgrade added. All
foreign keys stay inside the `gmb` schema.

Revision ID: e8a3c6d1f924
Revises: d5f2a8c1e703
Create Date: 2026-09-27 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e8a3c6d1f924'
down_revision: Union[str, None] = 'd5f2a8c1e703'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_S, _O, _A = 'gmb_post_series', 'gmb_post_series_occurrences', 'gmb_post_generation_attempts'


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        _S,
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_by_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('paused_reason', sa.String(length=32), nullable=True),
        sa.Column('version', sa.Integer(), server_default='1', nullable=False),
        sa.Column('pattern_version', sa.Integer(), server_default='1', nullable=False),
        sa.Column('frequency_unit', sa.String(length=8), nullable=False),
        sa.Column('interval_count', sa.Integer(), nullable=False),
        sa.Column('weekdays', postgresql.ARRAY(sa.SmallInteger()), nullable=True),
        sa.Column('local_time', sa.String(length=5), nullable=False),
        sa.Column('time_zone', sa.String(length=64), nullable=False),
        sa.Column('start_date', sa.Date(), nullable=False),
        sa.Column('end_date', sa.Date(), nullable=True),
        sa.Column('max_occurrences', sa.Integer(), nullable=True),
        sa.Column('topic_mode', sa.String(length=8), nullable=False),
        sa.Column('topic', sa.Text(), nullable=True),
        sa.Column('details', sa.Text(), nullable=True),
        sa.Column('cta_text', sa.String(length=255), nullable=True),
        sa.Column('cta_action_type', sa.String(length=32), nullable=True),
        sa.Column('cta_url', sa.String(length=2048), nullable=True),
        sa.Column('materialized_through_date', sa.Date(), nullable=True),
        _ts('next_materialize_at'),
        sa.Column('consecutive_failures', sa.Integer(), server_default='0', nullable=False),
        sa.Column('consecutive_unapproved', sa.Integer(), server_default='0', nullable=False),
        _ts('paused_at'),
        _ts('cancelled_at'),
        _ts('completed_at'),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('ix_gmb_post_series_location_status', _S, ['gmb_location_id', 'status'], schema='gmb')
    op.create_index('ix_gmb_post_series_status_next_materialize', _S, ['status', 'next_materialize_at'], schema='gmb')

    op.create_table(
        _O,
        sa.Column('series_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('occurrence_date', sa.Date(), nullable=False),
        sa.Column('scheduled_local', sa.String(length=16), nullable=False),
        sa.Column('scheduled_for', sa.DateTime(timezone=True), nullable=False),
        sa.Column('time_zone', sa.String(length=64), nullable=False),
        sa.Column('dst_adjusted', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('pattern_version', sa.Integer(), server_default='1', nullable=False),
        sa.Column('post_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('schedule_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('generation_attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('generation_lock_token', postgresql.UUID(as_uuid=True), nullable=True),
        _ts('generation_claimed_at'),
        _ts('next_generation_at'),
        sa.Column('failure_reason', sa.String(length=48), nullable=True),
        sa.Column('failure_message', sa.String(length=1000), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['series_id'], ['gmb.gmb_post_series.id']),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.ForeignKeyConstraint(['post_id'], ['gmb.gmb_post_generation_attempts.id']),
        sa.ForeignKeyConstraint(['schedule_id'], ['gmb.gmb_post_schedules.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_post_series_occurrences_series_date', _O, ['series_id', 'occurrence_date'], unique=True, schema='gmb')
    op.create_index('ix_gmb_post_series_occurrences_status_scheduled_for', _O, ['status', 'scheduled_for'], schema='gmb')
    op.create_index(
        'ix_gmb_post_series_occurrences_series_date_desc', _O, ['series_id', sa.text('occurrence_date DESC')], schema='gmb'
    )
    op.create_index('ix_gmb_post_series_occurrences_post_id', _O, ['post_id'], schema='gmb')
    op.create_index('ix_gmb_post_series_occurrences_schedule_id', _O, ['schedule_id'], schema='gmb')

    op.add_column(_A, sa.Column('series_occurrence_id', postgresql.UUID(as_uuid=True), nullable=True), schema='gmb')
    op.create_foreign_key(
        'fk_gmb_attempts_series_occurrence', _A, _O, ['series_occurrence_id'], ['id'],
        source_schema='gmb', referent_schema='gmb', ondelete='SET NULL',
    )
    op.create_index(
        'uq_gmb_post_attempts_series_occurrence_succeeded', _A, ['series_occurrence_id'], unique=True, schema='gmb',
        postgresql_where=sa.text("status = 'SUCCEEDED'"),
    )


def downgrade() -> None:
    op.drop_index('uq_gmb_post_attempts_series_occurrence_succeeded', table_name=_A, schema='gmb')
    op.drop_constraint('fk_gmb_attempts_series_occurrence', _A, schema='gmb', type_='foreignkey')
    op.drop_column(_A, 'series_occurrence_id', schema='gmb')
    for name in (
        'ix_gmb_post_series_occurrences_schedule_id', 'ix_gmb_post_series_occurrences_post_id',
        'ix_gmb_post_series_occurrences_series_date_desc', 'ix_gmb_post_series_occurrences_status_scheduled_for',
        'uq_gmb_post_series_occurrences_series_date',
    ):
        op.drop_index(name, table_name=_O, schema='gmb')
    op.drop_table(_O, schema='gmb')
    op.drop_index('ix_gmb_post_series_status_next_materialize', table_name=_S, schema='gmb')
    op.drop_index('ix_gmb_post_series_location_status', table_name=_S, schema='gmb')
    op.drop_table(_S, schema='gmb')
