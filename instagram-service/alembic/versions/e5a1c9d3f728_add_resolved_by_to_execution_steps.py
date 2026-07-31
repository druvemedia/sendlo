"""add resolved_by to workflow_execution_steps

Revision ID: e5a1c9d3f728
Revises: d4a8e2c6f913
Create Date: 2026-07-31 00:00:00.000005

Adds `resolved_by` (JSONB) to `workflow_execution_steps` — a snapshot of
the `InteractionSignal` that resolved a WAIT_FOR_MESSAGE step (message text,
or postback title/payload), so a later step or the execution log can answer
"what did they actually tap/type" without re-deriving it from raw event JSON.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'e5a1c9d3f728'
down_revision: Union[str, None] = 'd4a8e2c6f913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'workflow_execution_steps',
        sa.Column('resolved_by', postgresql.JSONB(), nullable=True),
        schema='instagram',
    )


def downgrade() -> None:
    op.drop_column('workflow_execution_steps', 'resolved_by', schema='instagram')
