"""add skipped status

Revision ID: d4a8e2c6f913
Revises: b6f1d9a3c7e2
Create Date: 2026-07-31 00:00:00.000004

Adds `SKIPPED` to `instagram.workflow_execution_status_enum` — a
deliberate non-execution (business-policy decision), distinct from
`FAILED`. Discovered via live testing: a second concurrent
WAIT_FOR_MESSAGE trigger for the same recipient was previously
indistinguishable from a real failure.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd4a8e2c6f913'
down_revision: Union[str, None] = 'b6f1d9a3c7e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE instagram.workflow_execution_status_enum ADD VALUE IF NOT EXISTS 'SKIPPED'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented for step_type_enum additions.
    pass
