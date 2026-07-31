"""add hide_comment step type

Revision ID: d9e4a2c81f56
Revises: a7c3e9f15b24
Create Date: 2026-07-31 00:00:00.000000

Adds `HIDE_COMMENT` to `instagram.step_type_enum` — mirrors
automation-service's b3d7f1a9c246 exactly.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd9e4a2c81f56'
down_revision: Union[str, None] = 'a7c3e9f15b24'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE instagram.step_type_enum ADD VALUE IF NOT EXISTS 'HIDE_COMMENT'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — see
    # automation-service's b3d7f1a9c246 for the same accepted limitation.
    pass
