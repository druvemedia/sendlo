"""gmb_audits

GMB-AUDIT-1: purely additive — one new table, `gmb.gmb_audits`, holding one
Google Business Profile audit run per row (it is also the audit worker's queue
row). See `app/models/gmb_audit.py` for the two-tier retention boundary
(Google-derived evidence vs Sendlo-generated results).

  * FK to `gmb.gmb_locations.id` ON DELETE CASCADE (audits belong to their
    location);
  * partial unique index: at most one running audit per location;
  * indexes for the worker scan and both retention sweeps.

No existing table or row is touched; no backfill. Downgrade drops exactly what
upgrade added (all audit history is lost on downgrade).

Revision ID: e1a4c7b9d2f0
Revises: c3f9a7e2b815
Create Date: 2026-10-10 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e1a4c7b9d2f0'
down_revision: Union[str, None] = 'c3f9a7e2b815'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_audits'
_ACTIVE = "status IN ('QUEUED','COLLECTING','ANALYZING','AI_ANALYZING')"


def upgrade() -> None:
    op.create_table(
        _T,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('audit_type', sa.String(length=16), server_default='GMB', nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('engine_version', sa.String(length=16), nullable=False),
        sa.Column('catalog_version', sa.String(length=16), nullable=False),
        sa.Column('attempt_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failure_reason', sa.String(length=64), nullable=True),
        sa.Column('overall_score', sa.Integer(), nullable=True),
        sa.Column('overall_band', sa.String(length=24), nullable=True),
        sa.Column('risk_gate', sa.String(length=16), nullable=True),
        sa.Column('coverage', sa.Float(), nullable=True),
        sa.Column('confidence', sa.Float(), nullable=True),
        sa.Column('domain_scores', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('source_status', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('findings', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('ai_status', sa.String(length=24), nullable=True),
        sa.Column('ai_fallback_reason', sa.String(length=64), nullable=True),
        sa.Column('ai_provider', sa.String(length=64), nullable=True),
        sa.Column('ai_model', sa.String(length=128), nullable=True),
        sa.Column('result_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('evidence', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('ai_analysis', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('evidence_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('evidence_cleared_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('ix_gmb_gmb_audits_user_id', _T, ['user_id'], schema='gmb')
    op.create_index('ix_gmb_gmb_audits_gmb_location_id', _T, ['gmb_location_id'], schema='gmb')
    op.create_index('ix_gmb_audits_status_created', _T, ['status', 'created_at'], schema='gmb')
    op.create_index('ix_gmb_audits_evidence_expires_at', _T, ['evidence_expires_at'], schema='gmb')
    op.create_index('ix_gmb_audits_result_expires_at', _T, ['result_expires_at'], schema='gmb')
    op.create_index(
        'uq_gmb_audits_active_per_location', _T, ['gmb_location_id'],
        unique=True, schema='gmb', postgresql_where=sa.text(_ACTIVE),
    )


def downgrade() -> None:
    op.drop_index('uq_gmb_audits_active_per_location', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_audits_result_expires_at', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_audits_evidence_expires_at', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_audits_status_created', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_gmb_audits_gmb_location_id', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_gmb_audits_user_id', table_name=_T, schema='gmb')
    op.drop_table(_T, schema='gmb')
