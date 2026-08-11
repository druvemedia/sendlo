"""admin_sessions

Revision ID: a7c4e9d2f1b3
Revises: f3a8c2d1e6b9
Create Date: 2026-08-12 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a7c4e9d2f1b3'
down_revision: Union[str, None] = 'f3a8c2d1e6b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'admin_sessions',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('admin_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('refresh_token_hash', sa.String(length=64), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('refresh_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['admin_user_id'], ['admin.admin_users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('refresh_token_hash', name='uq_admin_sessions_refresh_token_hash'),
        schema='admin',
    )
    op.create_index(
        'ix_admin_sessions_admin_user_id', 'admin_sessions', ['admin_user_id'], schema='admin'
    )
    op.create_index(
        'ix_admin_sessions_admin_user_id_revoked_at', 'admin_sessions', ['admin_user_id', 'revoked_at'],
        schema='admin',
    )


def downgrade() -> None:
    op.drop_table('admin_sessions', schema='admin')
