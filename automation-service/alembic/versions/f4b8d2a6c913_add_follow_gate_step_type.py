"""add follow_gate step type

Revision ID: f4b8d2a6c913
Revises: c4f9a2e6b183
Create Date: 2026-08-12 00:00:00.000000

Adds `FOLLOW_GATE` to `automation.step_type_enum` (Follow to Get Link) —
mirrors WAIT_FOR_MESSAGE's own addition (c4f9a2e6b183) exactly. A data
migration, not a schema one, same as every prior step-type addition.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'f4b8d2a6c913'
down_revision: Union[str, None] = 'c4f9a2e6b183'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE automation.step_type_enum ADD VALUE IF NOT EXISTS 'FOLLOW_GATE'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented in f2b8d4e6a1c9/77d3803362ba.
    pass
