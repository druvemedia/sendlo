"""add conversation_open to workflow_executions

Revision ID: b6f1d9a3c7e2
Revises: 9a4e7c2b8f61
Create Date: 2026-07-31 00:00:00.000003

Adds `conversation_open` to `workflow_executions` — set once a real inbound
message has resumed a WAIT_FOR_MESSAGE step, so `SendDMExecutor` knows to
switch from Private Reply (comment-id keyed, one-shot per comment) to the
regular Send API for any further SEND_DM step. Discovered via a live
end-to-end test: Meta rejected a second Private Reply against the same
comment_id.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b6f1d9a3c7e2'
down_revision: Union[str, None] = '9a4e7c2b8f61'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'workflow_executions',
        sa.Column('conversation_open', sa.Boolean(), nullable=False, server_default='false'),
        schema='instagram',
    )


def downgrade() -> None:
    op.drop_column('workflow_executions', 'conversation_open', schema='instagram')
