"""add waiting status and interaction_expires_at

Revision ID: 7d2b8e4f1a93
Revises: 1f6a3c8d9e52
Create Date: 2026-07-31 00:00:00.000001

Adds `WAITING` to `instagram.workflow_execution_status_enum` (the
WAIT_FOR_MESSAGE step's paused state, distinct from IN_PROGRESS/PENDING —
see `WorkflowExecutionStatus`'s docstring) and `interaction_expires_at` to
`workflow_execution_steps` (the absolute deadline `workflow_worker`'s
timeout sweep checks). Safe to combine in one migration: the new column
isn't of the new enum type and nothing here uses the new enum value in the
same transaction it's added in.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7d2b8e4f1a93'
down_revision: Union[str, None] = '1f6a3c8d9e52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE instagram.workflow_execution_status_enum ADD VALUE IF NOT EXISTS 'WAITING'")
    op.add_column(
        'workflow_execution_steps',
        sa.Column('interaction_expires_at', sa.DateTime(timezone=True), nullable=True),
        schema='instagram',
    )


def downgrade() -> None:
    op.drop_column('workflow_execution_steps', 'interaction_expires_at', schema='instagram')
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented for step_type_enum additions.
