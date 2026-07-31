"""add wait_for_message step type

Revision ID: 1f6a3c8d9e52
Revises: d9e4a2c81f56
Create Date: 2026-07-31 00:00:00.000000

Adds `WAIT_FOR_MESSAGE` to `instagram.step_type_enum` — mirrors
automation-service's c4f9a2e6b183 exactly.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '1f6a3c8d9e52'
down_revision: Union[str, None] = 'd9e4a2c81f56'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE instagram.step_type_enum ADD VALUE IF NOT EXISTS 'WAIT_FOR_MESSAGE'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — see
    # automation-service's b3d7f1a9c246 for the same accepted limitation.
    pass
