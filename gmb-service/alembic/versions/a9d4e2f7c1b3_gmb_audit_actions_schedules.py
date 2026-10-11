"""gmb_audit_actions_schedules

GMB-AUDIT-5: Action Center + recurring audits. Purely additive:

  * new table `gmb.gmb_audit_schedules` (one non-cancelled schedule per location, partial unique index);
  * new table `gmb.gmb_audit_actions` (one live action per user/location/check, partial unique index);
  * three NULLABLE columns on `gmb.gmb_audits`: `schedule_id` (FK -> schedules, ON DELETE SET NULL),
    `scheduled_for`, `followup_at`; a partial UNIQUE index on (schedule_id, scheduled_for) (one audit per
    schedule slot) and a partial index for the worker's follow-up scan.

Existing rows are not rewritten. Existing terminal audits keep `followup_at` NULL, so after deploy the audit
worker processes them (oldest first, bounded batches) and seeds the Action Center from audits still inside
their 30-day result window. Existing API responses do not change.

Downgrade drops exactly what upgrade added (all actions and schedules are lost; audits are untouched apart
from the three dropped columns).

Revision ID: a9d4e2f7c1b3
Revises: e1a4c7b9d2f0
Create Date: 2026-10-11 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a9d4e2f7c1b3'
down_revision: Union[str, None] = 'e1a4c7b9d2f0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_S = 'gmb_audit_schedules'
_A = 'gmb_audit_actions'
_AUDITS = 'gmb_audits'
_TERMINAL = "followup_at IS NULL AND status IN ('COMPLETED','PARTIAL','FAILED')"


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        _S,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('paused_reason', sa.String(length=32), nullable=True),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('interval_weeks', sa.SmallInteger(), nullable=False),
        sa.Column('weekday', sa.SmallInteger(), nullable=False),
        sa.Column('local_time', sa.String(length=5), nullable=False),
        sa.Column('time_zone', sa.String(length=64), nullable=False),
        sa.Column('anchor_date', sa.Date(), nullable=False),
        _ts('next_run_at'),
        _ts('last_run_at'),
        sa.Column('last_audit_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('last_run_status', sa.String(length=16), nullable=True),
        sa.Column('last_run_reason', sa.String(length=64), nullable=True),
        sa.Column('consecutive_failures', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('runs_queued', sa.Integer(), server_default=sa.text('0'), nullable=False),
        _ts('paused_at'),
        _ts('cancelled_at'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['last_audit_id'], ['gmb.gmb_audits.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_audit_schedules_location_live', _S, ['gmb_location_id'], unique=True, schema='gmb',
                    postgresql_where=sa.text("status <> 'CANCELLED'"))
    op.create_index('ix_gmb_audit_schedules_due', _S, ['status', 'next_run_at'], schema='gmb')
    op.create_index('ix_gmb_audit_schedules_user', _S, ['user_id'], schema='gmb')

    op.add_column(_AUDITS, sa.Column('schedule_id', postgresql.UUID(as_uuid=True), nullable=True), schema='gmb')
    op.add_column(_AUDITS, _ts('scheduled_for'), schema='gmb')
    op.add_column(_AUDITS, _ts('followup_at'), schema='gmb')
    op.create_foreign_key('fk_gmb_audits_schedule_id', _AUDITS, _S, ['schedule_id'], ['id'],
                          source_schema='gmb', referent_schema='gmb', ondelete='SET NULL')
    op.create_index('uq_gmb_audits_schedule_slot', _AUDITS, ['schedule_id', 'scheduled_for'], unique=True,
                    schema='gmb', postgresql_where=sa.text('schedule_id IS NOT NULL'))
    op.create_index('ix_gmb_audits_followup_pending', _AUDITS, ['completed_at'], schema='gmb',
                    postgresql_where=sa.text(_TERMINAL))

    op.create_table(
        _A,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('check_id', sa.String(length=32), nullable=False),
        sa.Column('rule_version', sa.String(length=16), nullable=False),
        sa.Column('severity', sa.String(length=16), nullable=False),
        sa.Column('impact_area', sa.String(length=24), nullable=False),
        sa.Column('area', sa.String(length=32), nullable=False),
        sa.Column('title', sa.String(length=300), nullable=False),
        sa.Column('recommendation', sa.String(length=2000), nullable=False),
        sa.Column('sendlo_action', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('last_outcome', sa.String(length=16), nullable=False),
        sa.Column('first_audit_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('first_finding_id', sa.String(length=16), nullable=False),
        _ts('first_detected_at', nullable=False),
        sa.Column('last_audit_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('last_finding_id', sa.String(length=16), nullable=False),
        _ts('last_detected_at', nullable=False),
        _ts('last_checked_at', nullable=False),
        sa.Column('times_detected', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='OPEN', nullable=False),
        _ts('status_changed_at'),
        _ts('completed_at'),
        _ts('dismissed_at'),
        sa.Column('dismiss_reason', sa.String(length=24), nullable=True),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('verification', sa.String(length=16), server_default='PENDING', nullable=False),
        _ts('verified_at'),
        sa.Column('verified_by_audit_id', postgresql.UUID(as_uuid=True), nullable=True),
        _ts('expires_at', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['first_audit_id'], ['gmb.gmb_audits.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['last_audit_id'], ['gmb.gmb_audits.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['verified_by_audit_id'], ['gmb.gmb_audits.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_audit_actions_live_check', _A, ['user_id', 'gmb_location_id', 'check_id'], unique=True,
                    schema='gmb', postgresql_where=sa.text("verification <> 'VERIFIED_FIXED'"))
    op.create_index('ix_gmb_audit_actions_owner_location_status', _A, ['user_id', 'gmb_location_id', 'status'],
                    schema='gmb')
    op.create_index('ix_gmb_audit_actions_expires_at', _A, ['expires_at'], schema='gmb')
    op.create_index('ix_gmb_audit_actions_location', _A, ['gmb_location_id'], schema='gmb')


def downgrade() -> None:
    op.drop_index('ix_gmb_audit_actions_location', table_name=_A, schema='gmb')
    op.drop_index('ix_gmb_audit_actions_expires_at', table_name=_A, schema='gmb')
    op.drop_index('ix_gmb_audit_actions_owner_location_status', table_name=_A, schema='gmb')
    op.drop_index('uq_gmb_audit_actions_live_check', table_name=_A, schema='gmb')
    op.drop_table(_A, schema='gmb')

    op.drop_index('ix_gmb_audits_followup_pending', table_name=_AUDITS, schema='gmb')
    op.drop_index('uq_gmb_audits_schedule_slot', table_name=_AUDITS, schema='gmb')
    op.drop_constraint('fk_gmb_audits_schedule_id', _AUDITS, schema='gmb', type_='foreignkey')
    op.drop_column(_AUDITS, 'followup_at', schema='gmb')
    op.drop_column(_AUDITS, 'scheduled_for', schema='gmb')
    op.drop_column(_AUDITS, 'schedule_id', schema='gmb')

    op.drop_index('ix_gmb_audit_schedules_user', table_name=_S, schema='gmb')
    op.drop_index('ix_gmb_audit_schedules_due', table_name=_S, schema='gmb')
    op.drop_index('uq_gmb_audit_schedules_location_live', table_name=_S, schema='gmb')
    op.drop_table(_S, schema='gmb')
