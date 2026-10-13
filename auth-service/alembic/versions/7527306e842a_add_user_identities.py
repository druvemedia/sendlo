"""add user_identities

Revision ID: 7527306e842a
Revises: c2e6f4a8d915
Create Date: 2026-10-13 00:00:00.000000

Additive only: a new `auth.user_identities` table for external
identity-provider links (Sign in with Apple). No existing table or column
is touched — `users.google_id` and every existing row are unchanged, so
password and Google sign-in behave exactly as before this revision.

Downgrade drops the table. That is only lossless while no identity rows
exist (APPLE_SIGN_IN_ENABLED has never been on in that environment). Once
Apple-only accounts exist, downgrading deletes their only credential (they
can no longer sign in) and discards the stored Apple refresh tokens needed
to revoke Apple access on account deletion — revoke those tokens first.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '7527306e842a'
down_revision: Union[str, None] = 'c2e6f4a8d915'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'user_identities',
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('provider', sa.String(length=20), nullable=False),
        sa.Column('provider_subject', sa.String(length=255), nullable=False),
        sa.Column('provider_client_id', sa.String(length=255), nullable=False),
        sa.Column('email_at_link', sa.String(length=255), nullable=True),
        sa.Column('is_private_email', sa.Boolean(), nullable=True),
        sa.Column('provider_refresh_token', sa.Text(), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['auth.users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'provider_subject', name='uq_user_identities_provider_subject'),
        sa.UniqueConstraint('user_id', 'provider', name='uq_user_identities_user_provider'),
        schema='auth',
    )
    op.create_index(
        op.f('ix_auth_user_identities_user_id'), 'user_identities', ['user_id'], unique=False, schema='auth'
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_auth_user_identities_user_id'), table_name='user_identities', schema='auth')
    op.drop_table('user_identities', schema='auth')
