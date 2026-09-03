"""conversation last_read_at

Revision ID: f1a4d7c2b9e3
Revises: e6c3a9f1b7d4
Create Date: 2026-08-28 00:00:00.000000

Adds `whatsapp.conversations.last_read_at` (Phase 1D — realtime inbox
backend foundation). Tracks when the owning agent last viewed a
conversation; distinct from `conversation_messages.read_at` (Meta's
delivery receipt for an OUTBOUND message — an unrelated concept, see that
column's own comment). Nullable/additive, no enum involved, no backfill
needed — a conversation with no value has simply never been marked read.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f1a4d7c2b9e3'
down_revision: Union[str, None] = 'e6c3a9f1b7d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'conversations', sa.Column('last_read_at', sa.DateTime(timezone=True), nullable=True), schema='whatsapp'
    )


def downgrade() -> None:
    op.drop_column('conversations', 'last_read_at', schema='whatsapp')
