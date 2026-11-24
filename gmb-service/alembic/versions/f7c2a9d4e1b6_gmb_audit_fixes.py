"""gmb_audit_fixes + gmb_audit_fix_events (GMB-AUTOFIX-P2: business-description fixes)

Additive only: two new tables and their indexes. No existing table, column or row is touched. The downgrade
drops exactly what the upgrade creates, in reverse order.

Revision ID: f7c2a9d4e1b6
Revises: e4d1b6c3a5f8
Create Date: 2026-11-23 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'f7c2a9d4e1b6'
down_revision: Union[str, None] = 'e4d1b6c3a5f8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_F = 'gmb_audit_fixes'
_E = 'gmb_audit_fix_events'
_ACTIVE = ("status IN ('GENERATING', 'PROPOSED', 'APPROVED', 'EXECUTING', 'ACCEPTED_PENDING_GOOGLE', "
           "'UNKNOWN', 'STALE')")


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        _F,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('action_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('source_audit_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('check_id', sa.String(length=32), nullable=False),
        sa.Column('fix_kind', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('proposal_source', sa.String(length=8), nullable=False),
        sa.Column('owner_edited', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        _ts('ai_requested_at'),
        sa.Column('ai_provider', sa.String(length=64), nullable=True),
        sa.Column('ai_model', sa.String(length=128), nullable=True),
        sa.Column('prompt_version', sa.String(length=32), nullable=True),
        sa.Column('prompt_tokens', sa.Integer(), nullable=True),
        sa.Column('completion_tokens', sa.Integer(), nullable=True),
        sa.Column('validation_codes', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('update_mask', sa.String(length=64), nullable=False),
        sa.Column('before_value', sa.Text(), nullable=True),
        sa.Column('before_hash', sa.String(length=64), nullable=True),
        sa.Column('proposed_value', sa.Text(), nullable=True),
        sa.Column('approved_value', sa.Text(), nullable=True),
        sa.Column('approved_value_hash', sa.String(length=64), nullable=True),
        sa.Column('approved_by', postgresql.UUID(as_uuid=True), nullable=True),
        _ts('approved_at'),
        sa.Column('consent_text_version', sa.String(length=32), nullable=True),
        sa.Column('idempotency_key', sa.String(length=64), nullable=True),
        sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True),
        _ts('claimed_at'),
        sa.Column('attempt_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        _ts('next_attempt_at'),
        _ts('google_request_started_at'),
        sa.Column('failure_code', sa.String(length=48), nullable=True),
        sa.Column('failure_retryable', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('google_result_code', sa.String(length=48), nullable=True),
        _ts('applied_at'),
        _ts('readback_checked_at'),
        _ts('pending_recheck_until'),
        _ts('reaudit_queued_at'),
        _ts('proposal_expires_at'),
        _ts('content_expires_at', nullable=False),
        _ts('content_cleared_at'),
        _ts('metadata_expires_at', nullable=False),
        _ts('completed_at'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['action_id'], ['gmb.gmb_audit_actions.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['source_audit_id'], ['gmb.gmb_audits.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_audit_fixes_active_action', _F, ['action_id'], unique=True, schema='gmb',
                    postgresql_where=sa.text(_ACTIVE))
    op.create_index('uq_gmb_audit_fixes_executing_location', _F, ['gmb_location_id'], unique=True, schema='gmb',
                    postgresql_where=sa.text("status = 'EXECUTING'"))
    op.create_index('uq_gmb_audit_fixes_idempotency', _F, ['user_id', 'idempotency_key'], unique=True, schema='gmb',
                    postgresql_where=sa.text('idempotency_key IS NOT NULL'))
    op.create_index('ix_gmb_audit_fixes_worker', _F, ['status', 'next_attempt_at'], schema='gmb')
    op.create_index('ix_gmb_audit_fixes_quota', _F, ['gmb_location_id', 'ai_requested_at'], schema='gmb')
    op.create_index('ix_gmb_audit_fixes_owner_location', _F, ['user_id', 'gmb_location_id', 'created_at'],
                    schema='gmb')
    op.create_index('ix_gmb_audit_fixes_content_expires_at', _F, ['content_expires_at'], schema='gmb')
    op.create_index('ix_gmb_audit_fixes_metadata_expires_at', _F, ['metadata_expires_at'], schema='gmb')

    op.create_table(
        _E,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('fix_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('from_status', sa.String(length=24), nullable=True),
        sa.Column('to_status', sa.String(length=24), nullable=False),
        sa.Column('actor', sa.String(length=8), nullable=False),
        sa.Column('code', sa.String(length=48), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['fix_id'], ['gmb.gmb_audit_fixes.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('ix_gmb_audit_fix_events_fix', _E, ['fix_id', 'created_at'], schema='gmb')


def downgrade() -> None:
    op.drop_index('ix_gmb_audit_fix_events_fix', table_name=_E, schema='gmb')
    op.drop_table(_E, schema='gmb')
    for name in ('ix_gmb_audit_fixes_metadata_expires_at', 'ix_gmb_audit_fixes_content_expires_at',
                 'ix_gmb_audit_fixes_owner_location', 'ix_gmb_audit_fixes_quota', 'ix_gmb_audit_fixes_worker',
                 'uq_gmb_audit_fixes_idempotency', 'uq_gmb_audit_fixes_executing_location',
                 'uq_gmb_audit_fixes_active_action'):
        op.drop_index(name, table_name=_F, schema='gmb')
    op.drop_table(_F, schema='gmb')
