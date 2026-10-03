"""gmb_post_google_lifecycle

GMB-12H-1: purely additive support for updating / unpublishing an
already-published Local Post on Google:

  * `gmb_post_generation_attempts.google_updated_at` — last confirmed
    in-place Google update (PATCH) of the post, or NULL.
  * `gmb_post_generation_attempts.google_deleted_at` — when the post was
    confirmed deleted from Google (or Google reported it already gone), or NULL.
  * new append-only table `gmb_post_google_actions` — the audit trail of
    GOOGLE_UPDATE / GOOGLE_DELETE requests and their outcomes.

The new workflow value `UNPUBLISHED` needs no DDL: `workflow_status` is a
plain VARCHAR(32), not a Postgres enum. Nothing existing is altered or
dropped and there is no backfill. The downgrade drops exactly these objects
(the audit history would be lost on downgrade).

Revision ID: b7e4c1a9d352
Revises: e6b2d8f4a1c3
Create Date: 2026-10-03 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'b7e4c1a9d352'
down_revision: Union[str, None] = 'e6b2d8f4a1c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_POSTS = 'gmb_post_generation_attempts'
_ACTIONS = 'gmb_post_google_actions'


def upgrade() -> None:
    op.add_column(_POSTS, sa.Column('google_updated_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
    op.add_column(_POSTS, sa.Column('google_deleted_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
    op.create_table(
        _ACTIONS,
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('post_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('google_post_resource_id', sa.String(length=255), nullable=True),
        sa.Column('google_resource_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('action', sa.String(length=32), nullable=False),
        sa.Column('outcome', sa.String(length=32), nullable=False),
        sa.Column('reason', sa.String(length=64), nullable=True),
        sa.Column('safe_error', sa.String(length=500), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['post_id'], ['gmb.gmb_post_generation_attempts.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index(op.f('ix_gmb_gmb_post_google_actions_post_id'), _ACTIONS, ['post_id'], unique=False, schema='gmb')


def downgrade() -> None:
    op.drop_index(op.f('ix_gmb_gmb_post_google_actions_post_id'), table_name=_ACTIONS, schema='gmb')
    op.drop_table(_ACTIONS, schema='gmb')
    op.drop_column(_POSTS, 'google_deleted_at', schema='gmb')
    op.drop_column(_POSTS, 'google_updated_at', schema='gmb')
