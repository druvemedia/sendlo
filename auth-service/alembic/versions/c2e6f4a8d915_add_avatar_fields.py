"""add avatar fields

Revision ID: c2e6f4a8d915
Revises: a109936f51d6
Create Date: 2026-08-10 00:00:00.000000

Adds `avatar_url`/`avatar_source` to `auth.users` — Profile Management
(Google picture + custom upload). Both nullable, no backfill: every
existing row is valid immediately (renders as "no picture" until the user
next logs in via Google or uploads one).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c2e6f4a8d915'
down_revision: Union[str, None] = 'a109936f51d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    avatar_source_enum = sa.Enum('GOOGLE', 'UPLOADED', name='avatar_source_enum', schema='auth')
    avatar_source_enum.create(op.get_bind(), checkfirst=True)
    op.add_column('users', sa.Column('avatar_url', sa.String(length=2048), nullable=True), schema='auth')
    op.add_column(
        'users',
        sa.Column('avatar_source', avatar_source_enum, nullable=True),
        schema='auth',
    )


def downgrade() -> None:
    op.drop_column('users', 'avatar_source', schema='auth')
    op.drop_column('users', 'avatar_url', schema='auth')
    sa.Enum(name='avatar_source_enum', schema='auth').drop(op.get_bind(), checkfirst=True)
