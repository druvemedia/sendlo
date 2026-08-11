"""password_reset_required

Revision ID: b2f6a1c8e4d7
Revises: a7c4e9d2f1b3
Create Date: 2026-08-12 00:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b2f6a1c8e4d7'
down_revision: Union[str, None] = 'a7c4e9d2f1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'admin_users',
        sa.Column('password_reset_required', sa.Boolean(), nullable=False, server_default='false'),
        schema='admin',
    )


def downgrade() -> None:
    op.drop_column('admin_users', 'password_reset_required', schema='admin')
