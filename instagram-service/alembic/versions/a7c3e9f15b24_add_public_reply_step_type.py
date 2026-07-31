"""add public_reply step type

Revision ID: a7c3e9f15b24
Revises: d4e8f61a5c93
Create Date: 2026-07-31 00:00:00.000000

Adds `PUBLIC_REPLY` to `instagram.step_type_enum` — mirrors
automation-service's f2b8d4e6a1c9 exactly; both services' `step_type_enum`
must recognize the same `sendlo_shared.enums.StepType` values.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a7c3e9f15b24'
down_revision: Union[str, None] = 'd4e8f61a5c93'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE instagram.step_type_enum ADD VALUE IF NOT EXISTS 'PUBLIC_REPLY'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — see
    # automation-service's f2b8d4e6a1c9 for the same accepted limitation.
    pass
