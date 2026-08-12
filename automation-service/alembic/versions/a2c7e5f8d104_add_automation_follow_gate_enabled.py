"""add automation follow_gate_enabled

Revision ID: a2c7e5f8d104
Revises: f4b8d2a6c913
Create Date: 2026-08-12 00:00:01.000000

Adds `automations.follow_gate_enabled` (Follow to Get Link) — a derived,
read-only flag `WorkflowService.publish_workflow` sets from whether the
published step set contains an active FOLLOW_GATE step, same
"plain boolean column, not a JSON blob" precedent as `dry_run`
(77d3803362ba).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a2c7e5f8d104'
down_revision: Union[str, None] = 'f4b8d2a6c913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'automations',
        sa.Column('follow_gate_enabled', sa.Boolean(), server_default='false', nullable=False),
        schema='automation',
    )


def downgrade() -> None:
    op.drop_column('automations', 'follow_gate_enabled', schema='automation')
