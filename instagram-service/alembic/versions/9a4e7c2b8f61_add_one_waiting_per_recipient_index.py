"""add one waiting execution per recipient index

Revision ID: 9a4e7c2b8f61
Revises: 7d2b8e4f1a93
Create Date: 2026-07-31 00:00:00.000002

Enforces at most one WAITING `WorkflowExecution` per
`(instagram_account_id, recipient_id)` — two concurrent waits for the same
fan would make an inbound reply structurally ambiguous (which execution
does it belong to?). `WorkflowEngine._start_waiting` already checks this
at the application level for a clean, typed failure; this partial unique
index is the hard backstop against a race between two workers (not
reachable with today's single-worker poll loop, but not something to leave
undefended).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '9a4e7c2b8f61'
down_revision: Union[str, None] = '7d2b8e4f1a93'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        'ux_workflow_executions_one_waiting_per_recipient',
        'workflow_executions',
        ['instagram_account_id', 'recipient_id'],
        unique=True,
        schema='instagram',
        postgresql_where=sa.text("status = 'WAITING'"),
    )


def downgrade() -> None:
    op.drop_index(
        'ux_workflow_executions_one_waiting_per_recipient',
        table_name='workflow_executions',
        schema='instagram',
    )
