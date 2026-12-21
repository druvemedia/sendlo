"""users.email becomes nullable (unified sign-in, 2026-12-21)

Revision ID: a6d3f9b2c8e4
Revises: f4b8d2c6a1e9
Create Date: 2026-12-21 00:00:00.000000

An account created from a verified mobile number adds its email after signing
in (docs/auth/UNIFIED_AUTH.md). Only relaxes a constraint: no row changes, and
auth-service from before this change never writes a null. `ix_users_email_lower`
stays unique; Postgres allows any number of nulls in it.

Downgrade fails while accounts without an email exist. That is deliberate:
inventing addresses or deleting those accounts is not a migration's decision.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'a6d3f9b2c8e4'
down_revision: Union[str, None] = 'f4b8d2c6a1e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('users', 'email', existing_type=sa.String(length=255), nullable=True, schema='auth')


def downgrade() -> None:
    op.alter_column('users', 'email', existing_type=sa.String(length=255), nullable=False, schema='auth')
