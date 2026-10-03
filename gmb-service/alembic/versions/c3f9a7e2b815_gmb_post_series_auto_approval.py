"""gmb_post_series_auto_approval

GMB-12H-2: purely additive support for consented auto-approval of
recurring-series Local Posts.

  * new append-only table `gmb_post_automation_consents` (at most one unrevoked
    row per location — partial unique index, same style as the reply consent);
  * `gmb_automation_settings.post_mode` VARCHAR(32) NOT NULL DEFAULT
    'APPROVAL_REQUIRED' — every existing location stays manual;
  * `gmb_post_series.approval_mode` VARCHAR(16) NOT NULL DEFAULT 'MANUAL' —
    every existing series stays manual;
  * nullable `approved_by`, `automation_consent_id` (FK), `automation_check_version`,
    `automation_hold_reason` on `gmb_post_generation_attempts`.

No backfill, nothing existing is altered or dropped, reply consent data is not
touched. The downgrade drops exactly these objects (post consent history and
automation provenance would be lost on downgrade).

Revision ID: c3f9a7e2b815
Revises: b7e4c1a9d352
Create Date: 2026-10-03 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c3f9a7e2b815'
down_revision: Union[str, None] = 'b7e4c1a9d352'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CONSENTS = 'gmb_post_automation_consents'
_POSTS = 'gmb_post_generation_attempts'
_FK = 'fk_gmb_post_attempts_automation_consent'


def upgrade() -> None:
    op.create_table(
        _CONSENTS,
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('granted_by_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('consent_text_version', sa.String(length=64), nullable=False),
        sa.Column('granted_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_by_user_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index(
        op.f('ix_gmb_gmb_post_automation_consents_gmb_location_id'), _CONSENTS, ['gmb_location_id'],
        unique=False, schema='gmb',
    )
    op.create_index(
        'uq_gmb_post_automation_consents_active_per_location', _CONSENTS, ['gmb_location_id'],
        unique=True, schema='gmb', postgresql_where=sa.text('revoked_at IS NULL'),
    )
    op.add_column(
        'gmb_automation_settings',
        sa.Column('post_mode', sa.String(length=32), nullable=False, server_default='APPROVAL_REQUIRED'),
        schema='gmb',
    )
    op.add_column(
        'gmb_post_series',
        sa.Column('approval_mode', sa.String(length=16), nullable=False, server_default='MANUAL'),
        schema='gmb',
    )
    op.add_column(_POSTS, sa.Column('approved_by', sa.String(length=32), nullable=True), schema='gmb')
    op.add_column(_POSTS, sa.Column('automation_consent_id', postgresql.UUID(as_uuid=True), nullable=True), schema='gmb')
    op.add_column(_POSTS, sa.Column('automation_check_version', sa.String(length=32), nullable=True), schema='gmb')
    op.add_column(_POSTS, sa.Column('automation_hold_reason', sa.String(length=64), nullable=True), schema='gmb')
    op.create_foreign_key(
        _FK, _POSTS, _CONSENTS, ['automation_consent_id'], ['id'], source_schema='gmb', referent_schema='gmb'
    )


def downgrade() -> None:
    op.drop_constraint(_FK, _POSTS, schema='gmb', type_='foreignkey')
    op.drop_column(_POSTS, 'automation_hold_reason', schema='gmb')
    op.drop_column(_POSTS, 'automation_check_version', schema='gmb')
    op.drop_column(_POSTS, 'automation_consent_id', schema='gmb')
    op.drop_column(_POSTS, 'approved_by', schema='gmb')
    op.drop_column('gmb_post_series', 'approval_mode', schema='gmb')
    op.drop_column('gmb_automation_settings', 'post_mode', schema='gmb')
    op.drop_index('uq_gmb_post_automation_consents_active_per_location', table_name=_CONSENTS, schema='gmb')
    op.drop_index(op.f('ix_gmb_gmb_post_automation_consents_gmb_location_id'), table_name=_CONSENTS, schema='gmb')
    op.drop_table(_CONSENTS, schema='gmb')
