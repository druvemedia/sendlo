"""add follow_gate step type

Revision ID: e8f2a4c6b910
Revises: b2c3d4e5f6a7
Create Date: 2026-08-12 00:00:00.000000

Adds `FOLLOW_GATE` to `instagram.step_type_enum` (Follow to Get Link) —
mirrors automation-service's own `FOLLOW_GATE`-adding migration exactly,
same as every prior step-type addition (1f6a3c8d9e52, a7c3e9f15b24,
d9e4a2c81f56).
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e8f2a4c6b910'
down_revision: Union[str, None] = 'b2c3d4e5f6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE instagram.step_type_enum ADD VALUE IF NOT EXISTS 'FOLLOW_GATE'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — see
    # automation-service's b3d7f1a9c246 for the same accepted limitation.
    pass
