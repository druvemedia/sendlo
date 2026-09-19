"""gmb_reply_publishing

Revision ID: bda7a32f6b90
Revises: 17df236edde5
Create Date: 2026-09-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'bda7a32f6b90'
down_revision: Union[str, None] = '17df236edde5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('publish_attempted_at', sa.DateTime(timezone=True), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('publish_error', sa.String(length=1000), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_reply_generation_attempts', 'publish_error', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'published_at', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'publish_attempted_at', schema='gmb')
