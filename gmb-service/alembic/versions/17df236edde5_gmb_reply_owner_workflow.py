"""gmb_reply_owner_workflow

Revision ID: 17df236edde5
Revises: cdcfe7af3be6
Create Date: 2026-09-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '17df236edde5'
down_revision: Union[str, None] = 'cdcfe7af3be6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('workflow_status', sa.String(length=32), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('edited_text', sa.Text(), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('edited_at', sa.DateTime(timezone=True), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('approved_text', sa.Text(), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_reply_generation_attempts', 'approved_at', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'approved_text', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'edited_at', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'edited_text', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'workflow_status', schema='gmb')
